"""Immutable private R2 snapshots for Muse/analytics files; no pipeline activation.

Only the three gitignored state trees are eligible. A snapshot is committed by
its manifest after all blobs exist. Restore selects an explicit run and manifest
hash, verifies every byte, and installs into a NEW directory. No latest pointer,
no remote deletes, no overwriting a working checkout, no raw_html/ access.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
import tempfile

from backend.scrapers_v2.r2 import R2Client

PREFIX = "analytics_private/v1"
ROOTS = ("muse_handoff/returns", "muse_handoff/outbox", "analytics/exports")
# Exact-path exclusions only: this public, re-downloadable source is not an
# intake/dbt input. Never exclude the IRS derived leads, package state or ledgers.
# Provenance matches analytics/scripts/irs_leads.py; no download occurs here.
EXCLUSIONS = {
    "analytics/exports/irs/eo_ca.csv": {
        "source_url": "https://www.irs.gov/pub/irs-soi/eo_ca.csv",
        "reason": "public re-downloadable IRS source; not consumed by pull or dbt",
    },
}
MAX_FILE = 32 * 1024 * 1024
# The weekly cloud inputs exclude caches/temporary copies; the remaining
# build-consumed research files still grow as Muse packages accumulate.
# 5 GiB leaves years of headroom at the measured post-filter rate.
MAX_TOTAL = 5 * 1024 * 1024 * 1024
MAX_MANIFEST = 32 * 1024 * 1024
# At the observed ~39 KiB average input file size, 5 GiB is ~135k files; keep
# the manifest (32 MiB) the binding safety limit rather than the file count.
MAX_FILES = 150000
DEFAULT_WORKERS = 16
SHA = re.compile(r"[0-9a-f]{64}\Z")


def check_file_size(size: int) -> None:
    if size > MAX_FILE:
        raise ValueError(
            f"invalid state file: file size limit exceeded ({size} > {MAX_FILE} bytes)"
        )


def check_inventory_limits(file_count: int, total_bytes: int) -> None:
    if file_count > MAX_FILES:
        raise ValueError(
            f"state limits exceeded: file count limit exceeded ({file_count} > {MAX_FILES} files)"
        )
    if total_bytes > MAX_TOTAL:
        raise ValueError(
            f"state limits exceeded: total size limit exceeded ({total_bytes} > {MAX_TOTAL} bytes)"
        )


def check_manifest_size(size: int) -> None:
    if size > MAX_MANIFEST:
        raise ValueError(
            f"manifest too large: manifest size limit exceeded ({size} > {MAX_MANIFEST} bytes)"
        )


def digest(data):
    return hashlib.sha256(data).hexdigest()


def manifest_key(run_id):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", run_id):
        raise ValueError("invalid run id")
    return f"{PREFIX}/runs/{run_id}/manifest.json"


def safe_path(name):
    if not isinstance(name, str):
        raise ValueError("invalid path")
    path = PurePosixPath(name)
    if (path.is_absolute() or ".." in path.parts or "\\" in name or
            str(path) != name or not any(name.startswith(root + "/") for root in ROOTS)):
        raise ValueError("invalid path")
    return path


class Store:
    def __init__(self, client, bucket):
        self.client, self.bucket = client, bucket

    def get(self, key, limit):
        response = self.client.get_object(Bucket=self.bucket, Key=key)
        body = response["Body"]
        try:
            data = body.read(limit + 1)
        finally:
            body.close()
        if len(data) > limit:
            raise ValueError(f"oversized object: size exceeds limit ({len(data)} > {limit} bytes)")
        return data

    def put_once(self, key, data):
        try:
            self.client.put_object(Bucket=self.bucket, Key=key, Body=data,
                                   ContentType="application/octet-stream",
                                   IfNoneMatch="*")
        except Exception as error:
            code = getattr(error, "response", {}).get("Error", {}).get("Code")
            if code not in {"PreconditionFailed", "412"}:
                raise
            # Reusing a key is only safe when the committed bytes are identical.
            if self.get(key, len(data)) != data:
                raise ValueError("immutable object conflict") from None


def inventory(root):
    root = Path(root).resolve()
    files, total = [], 0
    for scope in ROOTS:
        directory = root / scope
        if not directory.exists():
            continue
        if directory.is_symlink() or directory.parent.is_symlink() or not directory.is_dir():
            raise ValueError("unsafe state directory")
        for path in sorted(directory.rglob("*")):
            if path.is_symlink():
                raise ValueError("state symlink")
            if path.is_dir():
                continue
            name = path.relative_to(root).as_posix()
            safe_path(name)
            if not path.is_file():
                raise ValueError("invalid state file")
            if name in EXCLUSIONS:
                continue
            check_inventory_limits(len(files) + 1, total)
            check_file_size(path.stat().st_size)
            before = path.stat()
            data = path.read_bytes()
            after = path.stat()
            if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
                raise ValueError("state changed during capture")
            check_file_size(len(data))
            total += len(data)
            check_inventory_limits(len(files) + 1, total)
            files.append((name, data))
    if not files:
        raise ValueError("empty snapshot")
    return files


def upload_blobs(store, blobs, *, max_workers=DEFAULT_WORKERS):
    if not blobs:
        return
    if max_workers < 1:
        raise ValueError("invalid max_workers")
    items = list(blobs.items())
    if max_workers == 1 or len(items) == 1:
        for sha, data in items:
            store.put_once(f"{PREFIX}/blobs/{sha}", data)
        return
    with ThreadPoolExecutor(max_workers=min(max_workers, len(items))) as pool:
        futures = [pool.submit(store.put_once, f"{PREFIX}/blobs/{sha}", data)
                   for sha, data in items]
        try:
            for future in as_completed(futures):
                future.result()
        except BaseException:
            for future in futures:
                future.cancel()
            raise


def save(store, root, run_id, revision, *, max_workers=DEFAULT_WORKERS):
    key = manifest_key(run_id)
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("expected full code revision")
    files = inventory(root)  # Capture before uploads; caller must exclude concurrent writers.
    entries = [{"path": name, "size": len(data), "sha256": digest(data)} for name, data in files]
    manifest = json.dumps({"version": 1, "run_id": run_id, "revision": revision,
                           "roots": list(ROOTS), "files": entries,
                           "exclusion_policy": EXCLUSIONS}, sort_keys=True,
                          separators=(",", ":")).encode()
    check_manifest_size(len(manifest))
    unique_blobs = {}
    for (_, data), entry in zip(files, entries):
        unique_blobs.setdefault(entry["sha256"], data)
    upload_blobs(store, unique_blobs, max_workers=max_workers)
    store.put_once(key, manifest)  # Only completed snapshots get a manifest.
    return {"files": len(entries), "bytes": sum(e["size"] for e in entries),
            "manifest_sha256": digest(manifest)}


def restore(store, destination, run_id, expected_sha256, *, max_workers=DEFAULT_WORKERS):
    key = manifest_key(run_id)
    if not SHA.fullmatch(expected_sha256):
        raise ValueError("invalid manifest hash")
    if max_workers < 1:
        raise ValueError("invalid max_workers")
    destination = Path(destination)
    if destination.exists() or destination.is_symlink():
        raise ValueError("restore destination must be new")
    raw = store.get(key, MAX_MANIFEST)
    if digest(raw) != expected_sha256:
        raise ValueError("manifest hash mismatch")
    manifest = json.loads(raw)
    if (manifest.get("version") != 1 or manifest.get("run_id") != run_id or
            manifest.get("roots") != list(ROOTS) or
            not re.fullmatch(r"[0-9a-f]{40}", manifest.get("revision", ""))):
        raise ValueError("snapshot identity mismatch")
    entries = manifest["files"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("invalid inventory")
    if len(entries) > MAX_FILES:
        raise ValueError(
            f"invalid inventory: file count limit exceeded ({len(entries)} > {MAX_FILES} files)"
        )
    seen, total = set(), 0
    by_sha: dict[str, tuple[int, list[str]]] = {}
    for entry in entries:
        name = str(safe_path(entry["path"]))
        if name in seen or not SHA.fullmatch(entry["sha256"]):
            raise ValueError("duplicate path or invalid hash")
        seen.add(name)
        size = entry["size"]
        if type(size) is not int or size < 0:
            raise ValueError("invalid size")
        if size > MAX_FILE:
            raise ValueError(
                f"invalid size: file size limit exceeded ({size} > {MAX_FILE} bytes)"
            )
        total += size
        sha = entry["sha256"]
        existing = by_sha.get(sha)
        if existing is None:
            by_sha[sha] = (size, [name])
        else:
            if existing[0] != size:
                raise ValueError("blob integrity failure")
            existing[1].append(name)
    if total > MAX_TOTAL:
        raise ValueError(
            f"snapshot too large: total size limit exceeded ({total} > {MAX_TOTAL} bytes)"
        )
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".muse-restore-", dir=destination.parent))
    try:
        for parent in sorted({(staging / entry["path"]).parent for entry in entries}):
            parent.mkdir(parents=True, exist_ok=True)

        def _restore_blob(sha: str, size: int, rel_paths: list[str]) -> None:
            data = store.get(f"{PREFIX}/blobs/{sha}", size)
            if len(data) != size or digest(data) != sha:
                raise ValueError("blob integrity failure")
            for rel in rel_paths:
                path = staging / rel
                with path.open("xb") as out:
                    os.chmod(path, 0o600)
                    out.write(data)

        items = list(by_sha.items())
        if max_workers == 1 or len(items) == 1:
            for sha, (size, rel_paths) in items:
                _restore_blob(sha, size, rel_paths)
        else:
            with ThreadPoolExecutor(max_workers=min(max_workers, len(items))) as pool:
                futures = [pool.submit(_restore_blob, sha, size, rel_paths)
                           for sha, (size, rel_paths) in items]
                try:
                    for future in as_completed(futures):
                        future.result()
                except BaseException:
                    for future in futures:
                        future.cancel()
                    raise
        # Completed staging is the only tree exposed to downstream consumers.
        if destination.exists() or destination.is_symlink():
            raise ValueError("restore destination appeared")
        staging.rename(destination)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return {"files": len(entries), "bytes": total}


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        print('{"step":"state_arguments","status":"failed"}')
        raise SystemExit(2)


def main(argv=None):
    parser = SafeParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    upload = sub.add_parser("save")
    upload.add_argument("--root", type=Path, required=True)
    upload.add_argument("--revision", required=True)
    upload.add_argument("--receipt", type=Path, required=True)
    download = sub.add_parser("restore")
    download.add_argument("--destination", type=Path, required=True)
    download.add_argument("--manifest-sha256", required=True)
    for child in (upload, download):
        child.add_argument("--run-id", required=True)
    args = parser.parse_args(argv)
    # Allowlist public output. SDK exception strings/debug logs may include URLs
    # or keys; neither successful operations nor failures relay them to Actions.
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
            if os.environ.get("R2_PRIVATE_CONFIRMED") != "true":
                raise ValueError("private bucket settings not confirmed")
            r2 = R2Client()
            store = Store(r2._ensure(), r2.bucket)
            if args.command == "save":
                if args.receipt.exists() or args.receipt.is_symlink():
                    raise ValueError("receipt must be new")
                result = save(store, args.root, args.run_id, args.revision)
                with args.receipt.open("x", encoding="utf-8") as receipt:
                    os.chmod(args.receipt, 0o600)
                    json.dump({**result, "run_id": args.run_id, "revision": args.revision}, receipt)
            else:
                result = restore(store, args.destination, args.run_id, args.manifest_sha256)
    except Exception:
        print(json.dumps({"step": "state_" + args.command, "status": "failed"}))
        return 1
    finally:
        logging.disable(previous)
    # Hash is returned to the caller but never printed to the public log.
    print(json.dumps({"step": "state_" + args.command, "status": "ok",
                      "files": result["files"], "bytes": result["bytes"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
