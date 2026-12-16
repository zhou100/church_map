"""Private analytics inputs in R2: rebuild the seeds from R2 alone.

The seeds that dbt needs from research (muse_results, muse_candidates,
quality_reviews, source_checks, geocodes) are built by ``build_seeds.py`` from
gitignored trees: Muse returns with ``received.csv``, recheck history, outbox
manifests and geocode history/ledger. Those trees live in R2 as an immutable
state snapshot (``scripts/muse_state_store.py``, prefix
``analytics_private/v1/``). The 2026-05 SQLite snapshot exceeds that store's
per-file bound, so it is kept content-addressed under
``analytics_private/v1/sqlite/blobs/<sha256>``.

    # Mac intake (uploads a new immutable snapshot + advances latest.json via CAS):
    python -m analytics.scripts.private_inputs publish-inputs --root <holyhub> --revision <sha> --receipt <file>
    python -m analytics.scripts.private_inputs save-sqlite --sqlite <holyhub.db> --receipt <file>

    # Clean checkout (CI or a new machine): restore newest complete snapshot or a pinned one
    python -m analytics.scripts.private_inputs restore-seeds --latest --private-dir <new dir>
    python -m analytics.scripts.private_inputs restore-seeds --run-id <id> \
        --manifest-sha256 <sha> --private-dir <new dir>
    python -m analytics.scripts.private_inputs restore-sqlite --sha256 <sha> --destination <new file>

Public output is counts and status only. Hashes go to the private receipt.
"""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys

from scripts import muse_state_store as state_store
from scripts.muse_state_store import (DEFAULT_WORKERS, EXCLUSIONS, MAX_FILE, MAX_FILES,
                                      MAX_MANIFEST, MAX_TOTAL, PREFIX, ROOTS, SHA,
                                      SafeParser, Store, digest, inventory, manifest_key,
                                      restore, safe_path, upload_blobs)

ROOT = Path(__file__).resolve().parents[2]
SQLITE_PREFIX = "analytics_private/v1/sqlite"
MAX_SQLITE = 256 * 1024 * 1024
LATEST_INPUTS_KEY = f"{PREFIX}/inputs/latest.json"
LATEST_INPUTS_SCHEMA = "inputs_latest_v1"
LATEST_INPUTS_KEYS = {"schema", "run_id", "manifest_sha256", "inventory_sha256",
                      "revision", "created_at", "files", "bytes"}
MAX_LATEST_INPUTS = 16 * 1024
REVISION = re.compile(r"[0-9a-f]{40}\Z")
PRIVATE_SEEDS = ("geocodes.csv", "muse_candidates.csv", "muse_results.csv",
                 "quality_reviews.csv", "source_checks.csv")


def write_private(path: Path, value) -> None:
    with path.open("x", encoding="utf-8") as out:
        os.chmod(path, 0o600)
        json.dump(value, out, sort_keys=True, indent=2)


def file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def save_sqlite(store: Store, path: Path) -> dict:
    data = Path(path).read_bytes()
    if not data or len(data) > MAX_SQLITE or not data.startswith(b"SQLite format 3\x00"):
        raise ValueError("invalid sqlite snapshot")
    sha = digest(data)
    store.put_once(f"{SQLITE_PREFIX}/blobs/{sha}", data)
    return {"bytes": len(data), "sha256": sha}


def restore_sqlite(store: Store, sha256: str, destination: Path) -> dict:
    if not SHA.fullmatch(sha256):
        raise ValueError("invalid hash")
    destination = Path(destination)
    if destination.exists() or destination.is_symlink():
        raise ValueError("destination must be new")
    data = store.get(f"{SQLITE_PREFIX}/blobs/{sha256}", MAX_SQLITE)
    if digest(data) != sha256:
        raise ValueError("blob integrity failure")
    with destination.open("xb") as out:
        os.chmod(destination, 0o600)
        out.write(data)
    return {"bytes": len(data)}


def install_state(restored: Path, checkout: Path) -> None:
    """Copy a restored state tree into a checkout that has none of it yet."""
    for scope in ROOTS:
        if not (restored / scope).is_dir():
            raise ValueError("incomplete state snapshot")
        if (checkout / scope).exists() or (checkout / scope).is_symlink():
            raise ValueError("checkout already has private state")
    for scope in ROOTS:
        shutil.copytree(restored / scope, checkout / scope)


def verify_inventory(store: Store, checkout: Path, run_id: str, manifest_sha256: str) -> dict:
    """Recompute every installed file's SHA-256 and compare it to the manifest."""
    raw = store.get(manifest_key(run_id), state_store.MAX_MANIFEST)
    if digest(raw) != manifest_sha256:
        raise ValueError("manifest hash mismatch")
    expected = {e["path"]: e["sha256"] for e in json.loads(raw)["files"]}
    actual = {name: digest(data) for name, data in inventory(checkout)}
    if actual != expected:
        raise ValueError("inventory mismatch")
    return {"files": len(expected), "matched": len(actual)}


def seed_hashes(checkout: Path) -> dict:
    seeds = checkout / "analytics" / "dbt" / "seeds"
    result = {p.name: file_sha256(p) for p in sorted(seeds.glob("*.csv"))}
    if not set(PRIVATE_SEEDS) <= set(result):
        raise ValueError("seed missing")
    return result


def rebuild_seeds(checkout: Path, log_path: Path) -> dict:
    # build_seeds gets no R2 or database credentials.
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR",
                                       "SYSTEMROOT") if k in os.environ}
    with log_path.open("xb") as log:
        os.chmod(log_path, 0o600)
        proc = subprocess.run([sys.executable, "analytics/scripts/build_seeds.py"],
                              cwd=checkout, env=env, stdout=log, stderr=subprocess.STDOUT,
                              timeout=1800)
    if proc.returncode:
        raise RuntimeError("build_seeds failed")
    return seed_hashes(checkout)


def _read_stable_file(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError("invalid state file")
    state_store.check_file_size(path.stat().st_size)
    before = path.stat()
    data = path.read_bytes()
    after = path.stat()
    if (before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_ino, after.st_size, after.st_mtime_ns):
        raise ValueError("state changed during capture")
    state_store.check_file_size(len(data))
    return data


def collect_inputs_inventory(root: Path, registry_dir: Path | None = None) -> list[tuple[str, bytes]]:
    """Capture the three private state trees, including received.csv from registry_dir if used.

    Preserves muse_state_store.inventory's symlink, size, and concurrent-mutation
    guards. When ``registry_dir`` is provided (the Mac intake layout), only the
    exact ``muse_handoff/returns/received.csv`` entry may be read from
    ``registry_dir/received.csv`` (or followed if it is a direct symlink there);
    every other symlink anywhere in the trees is still rejected.
    """
    root = Path(root).resolve()
    registry_received = None
    if registry_dir is not None:
        candidate = Path(registry_dir) / "received.csv"
        if candidate.exists() or candidate.is_symlink():
            if candidate.is_symlink() or not candidate.is_file():
                raise ValueError("invalid registry received.csv")
            registry_received = candidate.resolve()

    files, total = [], 0
    saw_received = False
    for scope in ROOTS:
        directory = root / scope
        if not directory.exists():
            continue
        if directory.is_symlink() or directory.parent.is_symlink() or not directory.is_dir():
            raise ValueError("unsafe state directory")
        for path in sorted(directory.rglob("*")):
            name = path.relative_to(root).as_posix()
            if path.is_symlink():
                if (name == "muse_handoff/returns/received.csv"
                        and registry_received is not None
                        and path.resolve() == registry_received):
                    state_store.check_inventory_limits(len(files) + 1, total)
                    data = _read_stable_file(registry_received)
                    saw_received = True
                else:
                    raise ValueError("state symlink")
            elif path.is_dir():
                continue
            else:
                safe_path(name)
                if name in EXCLUSIONS:
                    continue
                state_store.check_inventory_limits(len(files) + 1, total)
                data = _read_stable_file(path)
                if name == "muse_handoff/returns/received.csv":
                    saw_received = True
            total += len(data)
            state_store.check_inventory_limits(len(files) + 1, total)
            files.append((name, data))

    if registry_received is not None and not saw_received:
        state_store.check_inventory_limits(len(files) + 1, total)
        data = _read_stable_file(registry_received)
        total += len(data)
        state_store.check_inventory_limits(len(files) + 1, total)
        files.append(("muse_handoff/returns/received.csv", data))

    if not files:
        raise ValueError("empty snapshot")
    files.sort(key=lambda item: item[0])
    return files


def inventory_digest(entries: list[dict]) -> str:
    canonical = [{"path": e["path"], "size": e["size"], "sha256": e["sha256"]} for e in entries]
    return digest(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode())


def validate_latest_inputs(record) -> dict:
    if not isinstance(record, dict) or set(record) != LATEST_INPUTS_KEYS:
        raise ValueError("invalid latest inputs pointer")
    if record["schema"] != LATEST_INPUTS_SCHEMA:
        raise ValueError("invalid latest inputs schema")
    manifest_key(record["run_id"])
    if not (isinstance(record["manifest_sha256"], str) and SHA.fullmatch(record["manifest_sha256"])):
        raise ValueError("invalid manifest hash")
    if not (isinstance(record["inventory_sha256"], str) and SHA.fullmatch(record["inventory_sha256"])):
        raise ValueError("invalid inventory hash")
    if not (isinstance(record["revision"], str) and REVISION.fullmatch(record["revision"])):
        raise ValueError("invalid revision")
    if not isinstance(record["created_at"], str):
        raise ValueError("invalid created_at")
    parsed = datetime.fromisoformat(record["created_at"])
    if parsed.tzinfo is None:
        raise ValueError("invalid created_at")
    if type(record["files"]) is not int or record["files"] <= 0:
        raise ValueError("invalid file count")
    if record["files"] > state_store.MAX_FILES:
        raise ValueError(
            f"invalid file count: file count limit exceeded ({record['files']} > {state_store.MAX_FILES} files)"
        )
    if type(record["bytes"]) is not int or record["bytes"] < 0:
        raise ValueError("invalid byte count")
    if record["bytes"] > state_store.MAX_TOTAL:
        raise ValueError(
            f"invalid byte count: total size limit exceeded ({record['bytes']} > {state_store.MAX_TOTAL} bytes)"
        )
    return record


def read_latest_inputs(store: Store) -> tuple[dict | None, str | None]:
    try:
        response = store.client.get_object(Bucket=store.bucket, Key=LATEST_INPUTS_KEY)
    except Exception as error:
        if getattr(error, "response", {}).get("Error", {}).get("Code") == "NoSuchKey":
            return None, None
        raise
    body = response["Body"]
    try:
        data = body.read(MAX_LATEST_INPUTS + 1)
    finally:
        body.close()
    if len(data) > MAX_LATEST_INPUTS or not response.get("ETag"):
        raise ValueError("invalid latest inputs object")
    return validate_latest_inputs(json.loads(data)), response["ETag"]


def _verify_pointer_against_manifest(store: Store, pointer: dict) -> dict:
    raw = store.get(manifest_key(pointer["run_id"]), state_store.MAX_MANIFEST)
    if digest(raw) != pointer["manifest_sha256"]:
        raise ValueError("manifest hash mismatch")
    manifest = json.loads(raw)
    if (manifest.get("version") != 1
            or manifest.get("run_id") != pointer["run_id"]
            or manifest.get("revision") != pointer["revision"]
            or manifest.get("roots") != list(ROOTS)):
        raise ValueError("manifest identity mismatch")
    entries = manifest.get("files")
    if (not isinstance(entries, list)
            or len(entries) != pointer["files"]
            or sum(e["size"] for e in entries) != pointer["bytes"]
            or inventory_digest(entries) != pointer["inventory_sha256"]):
        raise ValueError("manifest inventory mismatch")
    return manifest


def publish_inputs(store: Store, root: Path, revision: str, *, run_id: str | None = None,
                   registry_dir: Path | None = None, now: datetime | None = None,
                   min_age_hours: float | None = None,
                   max_workers: int = DEFAULT_WORKERS) -> dict:
    """Upload a complete private-inputs snapshot to R2 and advance latest.json via CAS.

    When ``min_age_hours`` is set and the current ``latest.json`` is newer than
    that threshold, returns ``skipped_recent`` without scanning disk or writing
    to R2. Otherwise skips upload when the current verified ``latest.json``
    already matches the local file inventory. When uploading, skips every blob
    already present in the current verified manifest, uploads only new blobs
    with a thread pool, commits the immutable manifest after all blobs succeed,
    and advances ``latest.json`` last via IfMatch/IfNoneMatch.
    """
    if not isinstance(revision, str) or not REVISION.fullmatch(revision):
        raise ValueError("expected full code revision")
    if min_age_hours is not None:
        if isinstance(min_age_hours, bool) or not math.isfinite(min_age_hours) or min_age_hours < 0:
            raise ValueError("invalid min_age_hours")

    ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    current, etag = read_latest_inputs(store)
    if current is not None and min_age_hours is not None:
        last_created = datetime.fromisoformat(current["created_at"]).astimezone(timezone.utc)
        if ts < last_created:
            raise ValueError("snapshot timestamp not increasing")
        if ts - last_created < timedelta(hours=min_age_hours):
            return {
                "action": "skipped_recent",
                "run_id": current["run_id"],
                "manifest_sha256": current["manifest_sha256"],
                "inventory_sha256": current["inventory_sha256"],
                "created_at": current["created_at"],
                "files": current["files"],
                "bytes": current["bytes"],
            }

    files = collect_inputs_inventory(root, registry_dir=registry_dir)
    entries = [{"path": name, "size": len(data), "sha256": digest(data)} for name, data in files]
    inv_sha = inventory_digest(entries)
    total_bytes = sum(e["size"] for e in entries)

    existing_blobs: set[str] = set()
    if current is not None:
        current_manifest = _verify_pointer_against_manifest(store, current)
        if current["inventory_sha256"] == inv_sha:
            return {
                "action": "unchanged",
                "run_id": current["run_id"],
                "manifest_sha256": current["manifest_sha256"],
                "inventory_sha256": inv_sha,
                "files": current["files"],
                "bytes": current["bytes"],
            }
        if ts <= datetime.fromisoformat(current["created_at"]).astimezone(timezone.utc):
            raise ValueError("snapshot timestamp not increasing")
        existing_blobs = {e["sha256"] for e in current_manifest["files"]}

    chosen_run_id = run_id or f"intake-{ts.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(4)}"
    key = manifest_key(chosen_run_id)
    manifest = json.dumps({
        "version": 1, "run_id": chosen_run_id, "revision": revision,
        "roots": list(ROOTS), "files": entries,
        "exclusion_policy": EXCLUSIONS,
    }, sort_keys=True, separators=(",", ":")).encode()
    state_store.check_manifest_size(len(manifest))

    blobs_to_upload: dict[str, bytes] = {}
    for (_, data), entry in zip(files, entries):
        sha = entry["sha256"]
        if sha not in existing_blobs and sha not in blobs_to_upload:
            blobs_to_upload[sha] = data
    upload_blobs(store, blobs_to_upload, max_workers=max_workers)
    store.put_once(key, manifest)

    manifest_sha = digest(manifest)
    if digest(store.get(key, state_store.MAX_MANIFEST)) != manifest_sha:
        raise ValueError("manifest verification failed")

    pointer = validate_latest_inputs({
        "schema": LATEST_INPUTS_SCHEMA,
        "run_id": chosen_run_id,
        "manifest_sha256": manifest_sha,
        "inventory_sha256": inv_sha,
        "revision": revision,
        "created_at": ts.isoformat(),
        "files": len(entries),
        "bytes": total_bytes,
    })
    pointer_bytes = json.dumps(pointer, sort_keys=True, separators=(",", ":")).encode()
    if len(pointer_bytes) > MAX_LATEST_INPUTS:
        raise ValueError("latest pointer too large")
    condition = {"IfMatch": etag} if etag is not None else {"IfNoneMatch": "*"}
    store.client.put_object(Bucket=store.bucket, Key=LATEST_INPUTS_KEY, Body=pointer_bytes,
                            ContentType="application/json", **condition)
    return {"action": "uploaded", **pointer}


def restore_latest_seeds(store: Store, checkout: Path, private_dir: Path) -> dict:
    """Resolve latest.json, verify its manifest hash and inventory, and rebuild seeds."""
    latest, _ = read_latest_inputs(store)
    if latest is None:
        raise ValueError("no latest inputs snapshot")
    _verify_pointer_against_manifest(store, latest)
    return restore_seeds(store, checkout, private_dir, latest["run_id"], latest["manifest_sha256"])


def restore_seeds(store: Store, checkout: Path, private_dir: Path, run_id: str,
                  manifest_sha256: str) -> dict:
    restored = private_dir / "restored"
    files = restore(store, restored, run_id, manifest_sha256)
    install_state(restored, checkout)
    shutil.rmtree(restored)
    check = verify_inventory(store, checkout, run_id, manifest_sha256)
    seeds = rebuild_seeds(checkout, private_dir / "build_seeds.log")
    write_private(private_dir / "inputs.json", {
        "state_run_id": run_id, "manifest_sha256": manifest_sha256,
        "files": check["files"], "matched": check["matched"], "bytes": files["bytes"],
        "seed_sha256": seeds})
    return {"files": check["files"], "matched": check["matched"], "seeds": len(seeds)}


def main(argv=None):
    parser = SafeParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    save = sub.add_parser("save-sqlite")
    save.add_argument("--sqlite", type=Path, required=True)
    save.add_argument("--receipt", type=Path, required=True)
    get = sub.add_parser("restore-sqlite")
    get.add_argument("--sha256", required=True)
    get.add_argument("--destination", type=Path, required=True)
    pub = sub.add_parser("publish-inputs")
    pub.add_argument("--root", type=Path, default=ROOT)
    pub.add_argument("--revision", required=True)
    pub.add_argument("--receipt", type=Path, required=True)
    pub.add_argument("--run-id")
    pub.add_argument("--registry-dir", type=Path)
    pub.add_argument("--min-age-hours", type=float, default=None)
    seeds = sub.add_parser("restore-seeds")
    seeds.add_argument("--latest", action="store_true")
    seeds.add_argument("--run-id")
    seeds.add_argument("--manifest-sha256")
    seeds.add_argument("--private-dir", type=Path, required=True)
    seeds.add_argument("--checkout", type=Path, default=ROOT)
    args = parser.parse_args(argv)
    if args.command == "restore-seeds":
        has_pin = bool(args.run_id or args.manifest_sha256)
        if args.latest == has_pin or (has_pin and not (args.run_id and args.manifest_sha256)):
            parser.error("use either --latest or both --run-id and --manifest-sha256")
    step = "private_inputs_" + args.command.replace("-", "_")
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
            if os.environ.get("R2_PRIVATE_CONFIRMED") != "true":
                raise ValueError("private bucket settings not confirmed")
            from backend.scrapers_v2.r2 import R2Client
            r2 = R2Client()
            store = Store(r2._ensure(), r2.bucket)
            if args.command == "save-sqlite":
                if args.receipt.exists() or args.receipt.is_symlink():
                    raise ValueError("receipt must be new")
                result = save_sqlite(store, args.sqlite)
                write_private(args.receipt, result)
                result = {"bytes": result["bytes"]}
            elif args.command == "restore-sqlite":
                result = restore_sqlite(store, args.sha256, args.destination)
            elif args.command == "publish-inputs":
                if args.receipt.exists() or args.receipt.is_symlink():
                    raise ValueError("receipt must be new")
                reg = args.registry_dir
                if reg is None and os.environ.get("CHURCHMAP_REGISTRY_DIR"):
                    reg = Path(os.environ["CHURCHMAP_REGISTRY_DIR"])
                full = publish_inputs(store, args.root.resolve(), args.revision,
                                      run_id=args.run_id, registry_dir=reg,
                                      min_age_hours=args.min_age_hours)
                write_private(args.receipt, full)
                result = {"action": full["action"], "files": full["files"], "bytes": full["bytes"]}
            else:
                args.private_dir.mkdir(mode=0o700, parents=False, exist_ok=False)
                if args.latest:
                    result = restore_latest_seeds(store, args.checkout.resolve(), args.private_dir)
                else:
                    result = restore_seeds(store, args.checkout.resolve(), args.private_dir,
                                           args.run_id, args.manifest_sha256)
    except Exception:
        print(json.dumps({"step": step, "status": "failed"}))
        return 1
    finally:
        logging.disable(previous)
    print(json.dumps({"step": step, "status": "ok", **result}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
