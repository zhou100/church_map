#!/usr/bin/env bash
# One incremental Muse intake pass: pull every new return, re-check its cited sources,
# rebuild the seeds and dbt, then exit. Run it every 2-4 hours (cron / launchd) instead
# of a once-a-day full intake; it only touches packages whose DONE.md is not handled yet.
#
#   muse_handoff/intake_incremental.sh                  # validate + re-check + rebuild
#   muse_handoff/intake_incremental.sh --no-geocode     # skip the Census step
#   muse_handoff/intake_incremental.sh --max-packages 40
#
# Every writer (the desktop hourly pull, the Mac intake_cycle.sh and this script)
# takes the same shared Drive lock before touching status.csv or the registries.
# When a caller already holds it, it exports CHURCHMAP_LOCK_HELD=1 and this script
# does not take a second lock.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
_self="$REPO/muse_handoff/intake_incremental.sh"
cd "$REPO"
# launchd's default I/O policy blocks materializing Google Drive dataless
# files (EDEADLK); re-exec through the policy helper so this process tree,
# including the bash lock reader below and drive_sync.py, is allowed to.
if [[ ${CHURCHMAP_DATALESS_IO_POLICY:-0} != 1 && $(uname -s) == Darwin ]]; then
    _io_helper="$REPO/muse_handoff/mac/apply_io_policy.py"
    _io_python="$(command -v python3 2>/dev/null || true)"
    if [[ -r $_io_helper && -n $_io_python ]]; then
        exec "$_io_python" "$_io_helper" --exec /bin/bash "$_self" "$@"
    fi
fi
# shellcheck source=SCRIPTDIR/private_env.sh
. "$REPO/muse_handoff/private_env.sh"
# shellcheck source=SCRIPTDIR/intake_lock.sh
. "$REPO/muse_handoff/intake_lock.sh"

if [[ ${CHURCHMAP_LOCK_HELD:-0} != 1 ]]; then
    if ! intake_lock_acquire "$CHURCHMAP_DRIVE/.churchmap-intake.lock"; then
        echo "intake: another writer holds the shared lock; skipping"
        exit 0
    fi
    trap intake_lock_release EXIT INT TERM
fi

# The local analytics Postgres. Desktop path only; the Mac runner supplies its own.
if command -v pg_isready >/dev/null 2>&1 && [ -d analytics/.pgdata ]; then
    pg_isready -h localhost -p 5433 -q || /usr/lib/postgresql/14/bin/pg_ctl -D analytics/.pgdata \
        -o "-p 5433 -k $REPO/analytics/.pgdata -c listen_addresses=localhost" \
        -l analytics/.pgdata/server.log start >/dev/null 2>&1 || true
    for _ in $(seq 60); do pg_isready -h localhost -p 5433 -q && break; sleep 1; done
fi

PY="$REPO/analytics/.venv/bin/python"
if [[ ! -x $PY ]]; then
    echo "intake: analytics venv python missing at $PY" >&2
    exit 1
fi
# Run the intake child with the analytics venv interpreter so launchd does not
# fall back to the system python3 (which lacks httpx for probe_websites.py and
# the call-first live check).
echo "intake: start $(date -u +%FT%TZ)"
"$PY" muse_handoff/drive_sync.py pull "$@"
echo "intake: done $(date -u +%FT%TZ)"
