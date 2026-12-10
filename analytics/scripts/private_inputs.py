"""Private analytics inputs in R2: rebuild the seeds from R2 alone.

The seeds that dbt needs from research (muse_results, muse_candidates,
quality_reviews, source_checks, geocodes) are built by ``build_seeds.py`` from
gitignored trees: Muse returns with ``received.csv``, recheck history, outbox
manifests and geocode history/ledger. Those trees live in R2 as an immutable
state snapshot (``scripts/muse_state_store.py``, prefix
``analytics_private/v1/``). The 2026-05 SQLite snapshot exceeds that store's
per-file bound, so it is kept content-addressed under
``analytics_private/v1/sqlite/blobs/<sha256>``.

    # Owner, once per input refresh (reads the working tree, writes R2 only):
    python -m scripts.muse_state_store save --root <holyhub> --run-id <id> --revision <sha> --receipt <file>
    python -m analytics.scripts.private_inputs save-sqlite --sqlite <holyhub.db> --receipt <file>

    # Clean checkout (CI or a new machine): restore, verify, rebuild seeds
    python -m analytics.scripts.private_inputs restore-seeds --run-id <id> \
        --manifest-sha256 <sha> --private-dir <new dir>
    python -m analytics.scripts.private_inputs restore-sqlite --sha256 <sha> --destination <new file>

Public output is counts and status only. Hashes go to the private receipt.
"""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys

from scripts.muse_state_store import (ROOTS, SHA, MAX_MANIFEST, SafeParser, Store, digest,
                                      inventory, manifest_key, restore)

ROOT = Path(__file__).resolve().parents[2]
SQLITE_PREFIX = "analytics_private/v1/sqlite"
MAX_SQLITE = 256 * 1024 * 1024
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
    raw = store.get(manifest_key(run_id), MAX_MANIFEST)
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
    seeds = sub.add_parser("restore-seeds")
    seeds.add_argument("--run-id", required=True)
    seeds.add_argument("--manifest-sha256", required=True)
    seeds.add_argument("--private-dir", type=Path, required=True)
    seeds.add_argument("--checkout", type=Path, default=ROOT)
    args = parser.parse_args(argv)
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
            else:
                args.private_dir.mkdir(mode=0o700, parents=False, exist_ok=False)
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
