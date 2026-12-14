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

PLAN="${MUSE_QUEUE_PLAN:-muse_handoff/outbox/bulk-queue-2026-12-12-remaining/queue_plan.csv}"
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


def read_csv(path):
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


status = {r["wp_id"]: r for r in read_csv(outbox / "status.csv")}


def rows_of(wp):
    """Rows a package asks Muse to check (a discovery package has none)."""
    for name in ("verify_input.csv", "recheck_input.csv", "service_fix_input.csv",
                 "worship_location_input.csv", "leads.csv"):
        path = outbox / wp / name
        if path.exists():
            return len(read_csv(path))
    return 0


def open_rows():
    return sum(rows_of(wp) for wp, row in status.items()
               if row["state"] in ("queued", "started", "needs_fix"))


open_now = open_rows()
open_packages = sum(row["state"] in ("queued", "started", "needs_fix")
                    for row in status.values())
print(f"topup: {open_now} rows open in {open_packages} packages; target {target}")
if open_now >= target:
    print("topup: window is full; nothing to publish")
    raise SystemExit(0)

published, published_rows = Counter(), 0
for entry in read_csv(plan_path):
    if open_now >= target:
        break
    wp = (entry.get("wp_id") or "").strip()
    if not wp or wp in status:  # already published (or gone): never re-publish
        continue
    rows = rows_of(wp) or int(entry.get("rows") or 0)
    if dry:
        print(f"topup: would publish {wp} ({rows} rows)")
    else:
        rc = subprocess.run([sys.executable, "muse_handoff/drive_sync.py", "publish", wp]).returncode
        if rc != 0:
            print(f"topup: publish {wp} failed (rc={rc}); stopping to keep queue order", file=sys.stderr)
            break
        print(f"topup: published {wp} ({rows} rows)")
    published[entry.get("kind") or "?"] += 1
    published_rows += rows
    open_now += rows

verb = "would publish" if dry else "published"
print(f"topup: {verb} {sum(published.values())} package(s), {published_rows} row(s) "
      f"{dict(published)}; open rows ~{open_now}")
PY
