#!/usr/bin/env bash
# Hourly Drive pull, started by Windows Task Scheduler (task "ChurchMapMusePull"):
#
#   conhost.exe --headless wsl.exe -d Ubuntu -u root -- bash <repo>/muse_handoff/drive_pull_hourly.sh
#
# As root it only mounts Google Drive for desktop (G:) if WSL lost the mount, then
# re-runs itself as the repo owner. Output goes to muse_handoff/returns/drive_pull.log.
# It also takes the shared .churchmap-intake.lock so it cannot overlap the Mac's
# rclone cycle; the file is released by overwrite, never deleted.
set -uo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
OWNER="$(stat -c %U "$REPO")"

if [[ $(id -u) == 0 ]]; then
    if ! mountpoint -q /mnt/g; then
        mkdir -p /mnt/g
        mount -t drvfs G: /mnt/g -o "uid=$(id -u "$OWNER"),gid=$(id -g "$OWNER")" || true
    fi
    exec runuser -u "$OWNER" -- bash "$0"
fi

cd "$REPO" || exit 1
exec >>muse_handoff/returns/drive_pull.log 2>&1
exec 9>muse_handoff/returns/.drive_pull.lock
flock -n 9 || { echo "$(date -u +%FT%TZ) previous pull still running"; exit 0; }
echo "== $(date -u +%FT%TZ)"

DRIVE="${CHURCHMAP_DRIVE:-/mnt/g/My Drive/churchmap-handoff}"
[[ -d $DRIVE ]] || { echo "Drive folder not available: $DRIVE"; exit 0; }

# The Mac intake takes the same file through rclone. Read it from the mounted
# folder before touching the queue, so the desktop and the Mac do not overlap.
# A file with no state= line is the old lock format and counts as free. The
# marker is overwritten with state=released on exit; nothing is deleted.
LOCK_FILE="$DRIVE/.churchmap-intake.lock"
LOCK_HOST="$(hostname 2>/dev/null || printf 'unknown')"
LOCK_TTL="${CHURCHMAP_INTAKE_LOCK_TTL:-10800}"
[[ $LOCK_TTL =~ ^[0-9]+$ ]] || LOCK_TTL=10800
LOCK_STARTED="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
lock_now="$(date -u +%s)"
lock_state=""
lock_epoch=""
lock_host=""
if [[ -f $LOCK_FILE ]]; then
    lock_state="$(sed -n 's/^state=//p' "$LOCK_FILE" | head -n 1)"
    lock_epoch="$(sed -n 's/^epoch=//p' "$LOCK_FILE" | head -n 1)"
    lock_host="$(sed -n 's/^host=//p' "$LOCK_FILE" | head -n 1)"
fi
lock_fresh=0
if [[ $lock_state == held && $lock_epoch =~ ^[0-9]+$ && $lock_host != "$LOCK_HOST" ]]; then
    age=$((lock_now - lock_epoch))
    ((age < 0)) && age=0
    ((age < LOCK_TTL)) && lock_fresh=1
fi
if ((lock_fresh == 1)); then
    echo "remote intake lock held by ${lock_host:-unknown}; skipping this pull"
    exit 0
fi

printf 'version=1\nstate=held\nhost=%s\nstarted_at=%s\nepoch=%s\npid=%s\n' \
    "$LOCK_HOST" "$LOCK_STARTED" "$lock_now" "$$" >"$LOCK_FILE" || {
    echo "could not write the remote intake lock: $LOCK_FILE"
    exit 0
}

release_drive_lock() {
    [[ -f $LOCK_FILE ]] || return 0
    local state host epoch
    state="$(sed -n 's/^state=//p' "$LOCK_FILE" | head -n 1)"
    host="$(sed -n 's/^host=//p' "$LOCK_FILE" | head -n 1)"
    epoch="$(sed -n 's/^epoch=//p' "$LOCK_FILE" | head -n 1)"
    [[ $state == held && $host == "$LOCK_HOST" ]] || return 0
    printf 'version=1\nstate=released\nhost=%s\nstarted_at=%s\nepoch=%s\npid=%s\n' \
        "$LOCK_HOST" "$LOCK_STARTED" "$epoch" "$$" >"$LOCK_FILE" 2>/dev/null || true
}
trap release_drive_lock EXIT

# 9>&-: the server outlives this script and must not inherit the lock's descriptor,
# or it holds the lock and every later pull reports "previous pull still running".
pg_isready -h localhost -p 5433 -q || /usr/lib/postgresql/14/bin/pg_ctl -D analytics/.pgdata \
    -o "-p 5433 -k $REPO/analytics/.pgdata -c listen_addresses=localhost" -l analytics/.pgdata/server.log start 9>&-
for _ in $(seq 60); do pg_isready -h localhost -p 5433 -q && break; sleep 1; done

# The wrapper adds the private-store env (CHURCHMAP_PRIVATE_DIR etc.) and the
# cross-machine intake lock, so the desktop never runs intake alongside the Mac.
bash muse_handoff/intake_incremental.sh
echo "exit=$?"
