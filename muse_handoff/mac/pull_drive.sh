#!/usr/bin/env bash
# macOS pull wrapper: no WSL mount step, no G: drive, no root.
#
# Google Drive for desktop has already mounted the folder; this only checks that
# CHURCHMAP_DRIVE points at it and then runs the current pull path. Use it for a
# manual pull; the scheduled path is muse_handoff/intake_cycle.sh.
#
#   muse_handoff/mac/pull_drive.sh [drive_sync.py pull arguments]

set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
for env_file in \
    "${CHURCHMAP_INTAKE_ENV:-$HOME/.config/churchmap/intake.env}" \
    "$REPO/env.local"; do
    if [[ -r $env_file ]]; then
        set -a
        # shellcheck disable=SC1090
        . "$env_file"
        set +a
    fi
done

DRIVE="${CHURCHMAP_DRIVE:-}"
if [[ -z $DRIVE ]]; then
    printf 'pull: CHURCHMAP_DRIVE is not set; see OWNER_TODO.md\n' >&2
    exit 0
fi
if [[ ! -d $DRIVE ]]; then
    printf 'pull: Drive folder is not present: %s\n' "$DRIVE" >&2
    exit 0
fi

PY="$REPO/analytics/.venv/bin/python"
[[ -x $PY ]] || PY="$(command -v python3 || true)"
[[ -n $PY ]] || { printf 'pull: no Python interpreter\n' >&2; exit 1; }
ANALYTICS_PY="$REPO/analytics/.venv/bin/python"
[[ -x $ANALYTICS_PY ]] || ANALYTICS_PY="$PY"

cd "$REPO" || exit 1
exec env CHURCHMAP_ANALYTICS_PYTHON="$ANALYTICS_PY" \
    "$PY" "$REPO/muse_handoff/drive_sync.py" pull "$@"
