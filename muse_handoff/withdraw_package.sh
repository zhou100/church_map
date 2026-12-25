#!/usr/bin/env bash
# Withdraw queued Muse packages without deleting outbox folders or status rows.
# Takes the shared intake lock unless the caller already holds it.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
. "$REPO/muse_handoff/private_env.sh"
. "$REPO/muse_handoff/intake_lock.sh"
if [[ ${CHURCHMAP_LOCK_HELD:-0} != 1 ]]; then
    if ! intake_lock_acquire "$CHURCHMAP_DRIVE/.churchmap-intake.lock"; then
        echo "withdraw: another writer holds the intake lock" >&2
        exit 2
    fi
    trap intake_lock_release EXIT INT TERM
fi
export CHURCHMAP_LOCK_HELD=1
PY="${CHURCHMAP_PYTHON:-}"
if [[ -z $PY ]]; then
    if [[ -x "$REPO/analytics/.venv/bin/python" ]]; then
        PY="$REPO/analytics/.venv/bin/python"
    else
        PY="python3"
    fi
fi
"$PY" "$REPO/muse_handoff/drive_sync.py" withdraw "$@"
