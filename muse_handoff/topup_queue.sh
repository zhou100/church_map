#!/usr/bin/env bash
# Publish the next bulk-queue packages while fewer than TARGET rows are open.
#
#   muse_handoff/topup_queue.sh              # fill the window up to ~130,000 open rows
#   muse_handoff/topup_queue.sh --dry-run    # show what it would publish, change nothing
#   MUSE_OPEN_ROWS_TARGET=150000 muse_handoff/topup_queue.sh
#
# The 2026-12-12 remaining queue is published in full because Muse measures
# 3,700 rows/hour (about 89k/day). The default window is now 130,000 open rows
# (~1.5 days at that rate), so the queue stays ahead of Muse; lower it only if
# Drive or Muse reports a hard limit. Run this from the daily returns check after
# `drive_sync.py pull`; it publishes in queue order and stops as soon as the open
# window is full. Packages already in status.csv are skipped, so it is safe to
# run twice.
set -euo pipefail
# launchd's default I/O policy blocks materializing Google Drive dataless
# files (EDEADLK); re-exec through the policy helper before reading the queue.
if [[ ${CHURCHMAP_DATALESS_IO_POLICY:-0} != 1 && $(uname -s) == Darwin ]]; then
    _io_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
    _io_helper="$_io_dir/muse_handoff/mac/apply_io_policy.py"
    _io_python="$(command -v python3 2>/dev/null || true)"
    _self="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
    if [[ -r $_io_helper && -n $_io_python ]]; then
        exec "$_io_python" "$_io_helper" --exec /bin/bash "$_self" "$@"
    fi
fi
cd "$(dirname "$0")/.."

if [[ -n ${MUSE_QUEUE_PLAN:-} ]]; then
    PLAN="$MUSE_QUEUE_PLAN"
else
    PLAN=""
    PLAN_MTIME=-1
    for candidate in muse_handoff/outbox/bulk-queue-*/queue_plan.csv; do
        [[ -f $candidate ]] || continue
        mtime="$(stat -f %m "$candidate" 2>/dev/null || stat -c %Y "$candidate" 2>/dev/null || printf '0')"
        [[ $mtime =~ ^[0-9]+$ ]] || mtime=0
        if ((mtime > PLAN_MTIME)) || { ((mtime == PLAN_MTIME)) && [[ -z $PLAN || $candidate > $PLAN ]]; }; then
            PLAN="$candidate"
            PLAN_MTIME=$mtime
        fi
    done
    PLAN="${PLAN:-muse_handoff/outbox/bulk-queue-2026-12-12-remaining/queue_plan.csv}"
fi
TARGET="${MUSE_OPEN_ROWS_TARGET:-130000}"
DRY=0
case "${1:-}" in
    --dry-run|-n) DRY=1 ;;
    "") ;;
    *) echo "usage: $0 [--dry-run]" >&2; exit 2 ;;
esac

[[ -f "$PLAN" ]] || { echo "topup: queue plan not found: $PLAN" >&2; exit 2; }

python3 - "$PLAN" "$TARGET" "$DRY" <<'PY'
import csv
import os
import pathlib
import subprocess
import sys
from collections import Counter

from muse_handoff.dataless_io import allow_dataless_materialization

allow_dataless_materialization()

plan_path = pathlib.Path(sys.argv[1])
target = int(sys.argv[2])
dry = sys.argv[3] == "1"
outbox = pathlib.Path("muse_handoff/outbox")
registry_dir = os.environ.get("CHURCHMAP_REGISTRY_DIR")
drive_dir = os.environ.get("CHURCHMAP_DRIVE")
drive_outbox = pathlib.Path(drive_dir) / "outbox" if drive_dir else None


def status_file():
    candidates = []
    if registry_dir:
        candidates.append(pathlib.Path(registry_dir) / "status.csv")
    candidates.append(outbox / "status.csv")
    if drive_dir:
        candidates.append(pathlib.Path(drive_dir) / "status.csv")
    for path in candidates:
        if path.exists():
            return path
    return candidates[0]


def read_csv(path):
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


status = {r["wp_id"]: r for r in read_csv(status_file())}


def rows_of(wp):
    """Rows a package asks Muse to check (a discovery package has none)."""
    for name in ("verify_input.csv", "recheck_input.csv", "service_fix_input.csv",
                 "worship_location_input.csv", "leads.csv"):
        for root in (outbox, drive_outbox):
            if root is None:
                continue
            path = root / wp / name
            if path.exists():
                return len(read_csv(path))
    return 0


def same_package(wp):
    """True when the Drive outbox already holds the same files as this local package."""
    if drive_outbox is None:
        return False
    src, dst = outbox / wp, drive_outbox / wp
    if not src.is_dir() or not dst.is_dir():
        return False
    files = sorted(p.name for p in src.iterdir() if p.is_file())
    if files != sorted(p.name for p in dst.iterdir() if p.is_file()):
        return False
    return all((src / name).read_bytes() == (dst / name).read_bytes() for name in files)


def open_rows():
    return sum(rows_of(wp) for wp, row in status.items()
               if row["state"] in ("queued", "started", "needs_fix"))


open_now = open_rows()
open_packages = sum(row["state"] in ("queued", "started", "needs_fix")
                    for row in status.values())
print(f"topup: {open_now} rows open in {open_packages} packages; target {target}")
print(f"topup: plan {plan_path}")
if open_now >= target:
    print("topup: window is full; nothing to publish")
    raise SystemExit(0)

published, published_rows, set_aside = Counter(), 0, []
plan_entries = read_csv(plan_path)
attempted = set()
for entry in plan_entries:
    if open_now >= target:
        break
    wp = (entry.get("wp_id") or "").strip()
    if not wp or wp in status:  # already published (or gone): never re-publish
        continue
    attempted.add(wp)
    rows = rows_of(wp) or int(entry.get("rows") or 0)
    if dry:
        print(f"topup: would publish {wp} ({rows} rows)")
    else:
        if drive_outbox is not None and (drive_outbox / wp).exists():
            kind = "same package" if same_package(wp) else "different package"
            print(f"topup: set aside {wp}: Drive outbox already exists ({kind}); left untouched", file=sys.stderr)
            set_aside.append(wp)
            continue
        rc = subprocess.run([sys.executable, "muse_handoff/drive_sync.py", "publish", wp]).returncode
        if rc != 0:
            print(f"topup: set aside {wp}: publish failed (rc={rc}); continuing with the next package", file=sys.stderr)
            set_aside.append(wp)
            continue
        print(f"topup: published {wp} ({rows} rows)")
    published[entry.get("kind") or "?"] += 1
    published_rows += rows
    open_now += rows
    open_packages += 1

verb = "would publish" if dry else "published"
print(f"topup: {verb} {sum(published.values())} package(s), {published_rows} row(s) "
      f"{dict(published)}; open rows ~{open_now} in {open_packages} packages; "
      f"set aside {len(set_aside)} package(s)" + (f" ({', '.join(set_aside)})" if set_aside else ""))
if open_now < target:
    remaining = [e for e in plan_entries
                 if (e.get("wp_id") or "").strip()
                 and (e.get("wp_id") or "").strip() not in status
                 and (e.get("wp_id") or "").strip() not in attempted]
    if not remaining:
        already = sum(1 for e in plan_entries if (e.get("wp_id") or "").strip() in status)
        print(f"topup: plan used up: {plan_path} has no unpublished packages left "
              f"({already} of {len(plan_entries)} entries already in status, "
              f"{len(attempted)} attempted); open rows {open_now} < target {target}")
PY
