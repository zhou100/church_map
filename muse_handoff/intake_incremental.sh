#!/usr/bin/env bash
# One incremental Muse intake pass: pull every new return, re-check its cited sources,
# rebuild the seeds and dbt, then exit. Run it every few hours (cron / launchd) instead
# of a once-a-day full intake; it only touches packages whose DONE.md is not handled yet.
#
#   muse_handoff/intake_incremental.sh                  # validate + re-check + rebuild
#   muse_handoff/intake_incremental.sh --no-geocode     # skip the Census step
#   muse_handoff/intake_incremental.sh --max-packages 40
#
# It takes a lock file in the private Drive folder, so the desktop and the Mac mini
# never run intake at the same time.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO"
# shellcheck source=private_env.sh
source "$REPO/muse_handoff/private_env.sh"

PRIVATE="${CHURCHMAP_PRIVATE_DIR:-$REPO/muse_handoff}"
# Same file intake_cycle.sh uses on the Mac, so a direct desktop run and the Mac
# cycle cannot overlap. The Mac cycle also holds the remote .churchmap-intake.lock.
LOCK="$PRIVATE/.intake.lock"
LOCK_STALE_S=$((3 * 3600))

# Best-effort cross-machine lock: O_EXCL create, with a stale-age override so a crashed
# run cannot block intake forever. Drive mirror latency means this is advisory.
if ! ( set -o noclobber; printf '%s %s %s\n' "$$" "$(hostname)" "$(date -u +%FT%TZ)" > "$LOCK" ) 2>/dev/null; then
    age=$(python3 - "$LOCK" <<'PY'
import os, sys, time
try:
    print(int(time.time() - os.path.getmtime(sys.argv[1])))
except OSError:
    print(0)
PY
)
    if [ "$age" -lt "$LOCK_STALE_S" ]; then
        echo "intake: lock held for ${age}s at $LOCK ($(cat "$LOCK" 2>/dev/null)); another intake is running"
        exit 0
    fi
    echo "intake: removing stale lock (age ${age}s)"
    rm -f "$LOCK"
    ( set -o noclobber; printf '%s %s %s\n' "$$" "$(hostname)" "$(date -u +%FT%TZ)" > "$LOCK" ) \
        || { echo "intake: could not take $LOCK"; exit 1; }
fi
trap 'rm -f "$LOCK"' EXIT INT TERM

# The local analytics Postgres. Desktop path only; the Mac runner supplies its own.
if command -v pg_isready >/dev/null 2>&1 && [ -d analytics/.pgdata ]; then
    pg_isready -h localhost -p 5433 -q || /usr/lib/postgresql/14/bin/pg_ctl -D analytics/.pgdata \
        -o "-p 5433 -k $REPO/analytics/.pgdata -c listen_addresses=localhost" \
        -l analytics/.pgdata/server.log start >/dev/null 2>&1 || true
    for _ in $(seq 60); do pg_isready -h localhost -p 5433 -q && break; sleep 1; done
fi

echo "intake: start $(date -u +%FT%TZ)"
python3 muse_handoff/drive_sync.py pull "$@"
echo "intake: done $(date -u +%FT%TZ)"
