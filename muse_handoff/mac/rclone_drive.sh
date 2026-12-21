#!/usr/bin/env bash
# Headless Google Drive transport for the Mac Muse intake, through rclone.
#
# Google Drive for desktop needs a GUI sign-in, which a remotely administered
# Mac mini does not have. This wrapper keeps a local mirror of the shared
# churchmap-handoff folder and moves data with `rclone copy` only:
#
#   muse_handoff/mac/rclone_drive.sh pull          remote -> mirror
#   muse_handoff/mac/rclone_drive.sh push          mirror -> remote
#   muse_handoff/mac/rclone_drive.sh lock-status     free|released|stale|self|held
#   muse_handoff/mac/rclone_drive.sh lock-acquire    write this host's lock
#   muse_handoff/mac/rclone_drive.sh lock-heartbeat  refresh heartbeat if still owned
#   muse_handoff/mac/rclone_drive.sh lock-verify     exit 0 only if this host/token still holds it
#   muse_handoff/mac/rclone_drive.sh lock-release    mark the lock released
#
# pull copies returns/ and status.csv. push copies the mirror's outbox/,
# status.csv, README_FOR_MUSE.md, reference/ and feedback/ - everything
# drive_sync.py writes for Muse. It never runs rclone sync, delete, purge or
# move, so nothing on the remote is deleted and an older local file cannot
# replace a newer remote one (copy --update --checksum).
#
# The remote lock is $CHURCHMAP_RCLONE_REMOTE/.churchmap-intake.lock. It holds
# the host and a Unix timestamp, and is stale after three hours by default.
# Releasing overwrites it with state=released; it is never deleted. The desktop
# G: flow (muse_handoff/drive_pull_hourly.sh) checks the same file name.
#
# Configuration is read from the same files as intake_cycle.sh. No token belongs
# in this file, a commit or a log; rclone keeps it in ~/.config/rclone/rclone.conf
# (mode 0600), written by `rclone config create`.
#
#   CHURCHMAP_RCLONE_REMOTE           gdrive:churchmap-handoff (required here)
#   CHURCHMAP_RCLONE_PRIVATE_REMOTE   gdrive:churchmap-private (optional, pull only)
#   CHURCHMAP_DRIVE_MIRROR            local mirror, default below
#   CHURCHMAP_RCLONE_PRIVATE_MIRROR   private bundle mirror, default sibling
#   CHURCHMAP_INTAKE_LOCK_TTL         seconds before a lock is stale (10800)
#   CHURCHMAP_RCLONE_BIN              rclone binary, default `rclone`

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

REMOTE="${CHURCHMAP_RCLONE_REMOTE:-}"
PRIVATE_REMOTE="${CHURCHMAP_RCLONE_PRIVATE_REMOTE:-}"
MIRROR="${CHURCHMAP_DRIVE_MIRROR:-/Volumes/data/code/churchmap-drive/churchmap-handoff}"
PRIVATE_MIRROR="${CHURCHMAP_RCLONE_PRIVATE_MIRROR:-$(dirname "$MIRROR")/churchmap-private}"
RCLONE="${CHURCHMAP_RCLONE_BIN:-rclone}"
LOCK_TTL="${CHURCHMAP_INTAKE_LOCK_TTL:-10800}"
HOST="${CHURCHMAP_INTAKE_HOST:-$(hostname 2>/dev/null || printf 'unknown')}"
LOCK_TOKEN="${CHURCHMAP_REMOTE_LOCK_TOKEN:-}"
LOCK_NAME=".churchmap-intake.lock"
COPY_FLAGS=(--update --checksum)
LOCK_CONTENT=""

log() { printf 'rclone-drive: %s\n' "$*" >&2; }
die() {
    log "$*"
    exit 1
}

if [[ ! $LOCK_TTL =~ ^[0-9]+$ ]]; then
    die "CHURCHMAP_INTAKE_LOCK_TTL must be a whole number of seconds"
fi

need_rclone() {
    [[ -n $REMOTE ]] || die "CHURCHMAP_RCLONE_REMOTE is not set (see OWNER_TODO.md)"
    [[ $REMOTE == *:* ]] \
        || die "CHURCHMAP_RCLONE_REMOTE must look like remote:path (for example gdrive:churchmap-handoff)"
    command -v "$RCLONE" >/dev/null 2>&1 \
        || die "rclone is not installed or not on PATH (brew install rclone)"
}

copy_dir() {
    # copy_dir SRC DST LABEL; copy adds and updates, never deletes.
    local src=$1 dst=$2 label=$3 rc
    "$RCLONE" copy "$src" "$dst" "${COPY_FLAGS[@]}"
    rc=$?
    if ((rc != 0)); then
        log "$label failed (rc=$rc)"
        return "$rc"
    fi
    log "$label ok"
}

pull_optional() {
    # A remote folder/file that does not exist yet is an empty queue, not a
    # failure (rclone uses 3 for a missing directory and 4 for a missing file).
    local src=$1 dst=$2 label=$3 rc
    "$RCLONE" copy "$src" "$dst" "${COPY_FLAGS[@]}"
    rc=$?
    case "$rc" in
        0) log "$label ok" ;;
        3 | 4) log "$label not present yet; continuing" ;;
        *) log "$label failed (rc=$rc)"; return "$rc" ;;
    esac
    return 0
}

do_pull() {
    mkdir -p "$MIRROR" || die "could not create mirror $MIRROR"
    log "pull: $REMOTE/returns -> $MIRROR/returns"
    pull_optional "$REMOTE/returns" "$MIRROR/returns" "pull returns" || return 1
    log "pull: $REMOTE/status.csv -> $MIRROR/"
    pull_optional "$REMOTE/status.csv" "$MIRROR/" "pull status" || return 1
    if [[ -n $PRIVATE_REMOTE ]]; then
        log "pull: $PRIVATE_REMOTE -> $PRIVATE_MIRROR (private bundle)"
        mkdir -p "$PRIVATE_MIRROR" || die "could not create $PRIVATE_MIRROR"
        pull_optional "$PRIVATE_REMOTE" "$PRIVATE_MIRROR" "pull private bundle" || return 1
    fi
    return 0
}

do_push() {
    [[ -d $MIRROR ]] || die "mirror $MIRROR does not exist; run pull first"
    if [[ -n $LOCK_TOKEN ]] && ! lock_verify; then
        log "push: remote lock is no longer held by $HOST; refusing to push"
        return 1
    fi
    local rc=0
    # Package files and reference material first; status.csv last. Muse reads
    # status.csv to decide what to open, so a package is never listed as queued
    # before its files are on the remote.
    if [[ -d $MIRROR/outbox ]]; then
        copy_dir "$MIRROR/outbox" "$REMOTE/outbox" "push outbox" || rc=1
    fi
    if [[ -f $MIRROR/README_FOR_MUSE.md ]]; then
        copy_dir "$MIRROR/README_FOR_MUSE.md" "$REMOTE" "push README_FOR_MUSE.md" || rc=1
    fi
    if [[ -d $MIRROR/reference ]]; then
        copy_dir "$MIRROR/reference" "$REMOTE/reference" "push reference" || rc=1
    fi
    if [[ -d $MIRROR/feedback ]]; then
        copy_dir "$MIRROR/feedback" "$REMOTE/feedback" "push feedback" || rc=1
    fi
    if ((rc == 0)) && [[ -f $MIRROR/status.csv ]]; then
        copy_dir "$MIRROR/status.csv" "$REMOTE" "push status.csv" || rc=1
    fi
    return "$rc"
}

# ---------------------------------------------------------------- remote lock

lock_list() {
    # 0 = file exists, 1 = absent, 2 = could not list the remote.
    local listing
    if ! listing="$("$RCLONE" lsf "$REMOTE" --files-only 2>/dev/null)"; then
        return 2
    fi
    if printf '%s\n' "$listing" | grep -Fxq "$LOCK_NAME"; then
        return 0
    fi
    return 1
}

lock_read() {
    local content rc
    content="$("$RCLONE" cat "$REMOTE/$LOCK_NAME" 2>/dev/null)"
    rc=$?
    if ((rc != 0)); then
        LOCK_CONTENT=""
        return 1
    fi
    LOCK_CONTENT="$content"
    [[ -n $LOCK_CONTENT ]]
}

lock_field() {
    printf '%s\n' "$LOCK_CONTENT" | sed -n "s/^$1=//p" | head -n 1
}

lock_status() {
    local listed state epoch heartbeat fresh host stored_token now age
    lock_list
    listed=$?
    case "$listed" in
        0) ;;
        1) printf 'free'; return 0 ;;
        *) printf 'unknown'; return 2 ;;
    esac
    if ! lock_read; then
        # Listed but unreadable (a half-synced or empty file): reclaim it rather
        # than wedge the queue on a marker that has no timestamp.
        printf 'free'
        return 0
    fi
    state="$(lock_field state)"
    case "$state" in
        released) printf 'released'; return 0 ;;
        held) ;;
        # An older or half-synced file has no state line; treat it as free and
        # let the writer replace it, exactly like the pre-rclone Drive lock.
        *) printf 'free'; return 0 ;;
    esac
    host="$(lock_field host)"
    stored_token="$(lock_field token)"
    if [[ -n $host && $host == "$HOST" ]]; then
        if [[ -z $LOCK_TOKEN || -z $stored_token || $stored_token == "$LOCK_TOKEN" ]]; then
            # The local lock already keeps one process per host; a fresh marker
            # from this host with matching (or legacy absent) token is ours or a
            # crashed earlier run on the same host.
            printf 'self'
            return 0
        fi
    fi
    epoch="$(lock_field epoch)"
    heartbeat="$(lock_field heartbeat)"
    if [[ $heartbeat =~ ^[0-9]+$ ]]; then
        fresh="$heartbeat"
    elif [[ $epoch =~ ^[0-9]+$ ]]; then
        fresh="$epoch"
    else
        printf 'stale'
        return 0
    fi
    now="$(date -u +%s)"
    age=$((now - fresh))
    ((age < 0)) && age=0
    if ((age >= LOCK_TTL)); then
        printf 'stale'
        return 0
    fi
    printf 'held'
    return 1
}

lock_body() {
    # lock_body STATE STARTED_AT EPOCH HEARTBEAT PID TOKEN
    printf 'version=1\nstate=%s\nhost=%s\nstarted_at=%s\nepoch=%s\nheartbeat=%s\npid=%s\ntoken=%s\n' \
        "$1" "$HOST" "$2" "$3" "$4" "$5" "$6"
}

_lock_owned_by_us() {
    local state host stored_token
    state="$(lock_field state)"
    host="$(lock_field host)"
    stored_token="$(lock_field token)"
    [[ $state == held && $host == "$HOST" ]] || return 1
    [[ -z $LOCK_TOKEN || $stored_token == "$LOCK_TOKEN" ]]
}

lock_acquire() {
    local status started_at epoch pid token stored_state stored_host stored_token
    if ! status="$(lock_status)"; then
        log "lock: remote lock is $status; not acquiring"
        [[ $status == unknown ]] && return 2
        return 1
    fi
    started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    epoch="$(date -u +%s)"
    pid=$$
    token="${LOCK_TOKEN:-${HOST}-${pid}-${epoch}-${RANDOM:-0}${RANDOM:-0}}"
    lock_body held "$started_at" "$epoch" "$epoch" "$pid" "$token" \
        | "$RCLONE" rcat "$REMOTE/$LOCK_NAME" || {
        log "lock: could not write $REMOTE/$LOCK_NAME"
        return 2
    }
    if ! lock_read; then
        log "lock: wrote the lock but could not read it back; not acquired"
        return 2
    fi
    stored_state="$(lock_field state)"
    stored_host="$(lock_field host)"
    stored_token="$(lock_field token)"
    if [[ $stored_state != held || $stored_host != "$HOST" || $stored_token != "$token" ]]; then
        log "lock: wrote the lock but read back state=$stored_state host=$stored_host; not acquired"
        return 2
    fi
    log "lock: acquired for $HOST until $((epoch + LOCK_TTL))"
    return 0
}

lock_verify() {
    local listed
    lock_list
    listed=$?
    case "$listed" in
        0) ;;
        1) log "lock: remote lock is absent"; return 1 ;;
        *) log "lock: could not list remote lock"; return 2 ;;
    esac
    if ! lock_read; then
        log "lock: could not read remote lock"
        return 2
    fi
    if ! _lock_owned_by_us; then
        log "lock: remote lock is no longer owned by $HOST (state=$(lock_field state) host=$(lock_field host))"
        return 1
    fi
    return 0
}

lock_heartbeat() {
    local listed started_at epoch pid stored_token now
    lock_list
    listed=$?
    case "$listed" in
        0) ;;
        1) log "lock: remote lock disappeared before heartbeat"; return 1 ;;
        *) log "lock: could not list remote lock for heartbeat"; return 2 ;;
    esac
    if ! lock_read; then
        log "lock: could not read remote lock for heartbeat"
        return 2
    fi
    if ! _lock_owned_by_us; then
        log "lock: remote lock is no longer held by $HOST; skipping heartbeat"
        return 1
    fi
    started_at="$(lock_field started_at)"
    [[ -n $started_at ]] || started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    epoch="$(lock_field epoch)"
    now="$(date -u +%s)"
    [[ $epoch =~ ^[0-9]+$ ]] || epoch="$now"
    pid="$(lock_field pid)"
    [[ -n $pid ]] || pid=$$
    stored_token="$(lock_field token)"
    lock_body held "$started_at" "$epoch" "$now" "$pid" "$stored_token" \
        | "$RCLONE" rcat "$REMOTE/$LOCK_NAME" || {
        log "lock: could not renew remote lock heartbeat"
        return 2
    }
    if ! lock_read || ! _lock_owned_by_us; then
        log "lock: remote lock ownership changed during heartbeat"
        return 1
    fi
    log "lock: renewed heartbeat for $HOST until $((now + LOCK_TTL))"
    return 0
}

lock_release() {
    local started_at epoch stored_token now
    if ! lock_read; then
        log "lock: no remote lock to release"
        return 0
    fi
    if ! _lock_owned_by_us; then
        log "lock: remote lock is not held by $HOST; leaving it alone"
        return 0
    fi
    started_at="$(lock_field started_at)"
    [[ -n $started_at ]] || started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    epoch="$(lock_field epoch)"
    now="$(date -u +%s)"
    [[ $epoch =~ ^[0-9]+$ ]] || epoch="$now"
    stored_token="$(lock_field token)"
    lock_body released "$started_at" "$epoch" "$now" "$$" "$stored_token" \
        | "$RCLONE" rcat "$REMOTE/$LOCK_NAME" || {
        log "lock: could not mark the remote lock released"
        return 1
    }
    log "lock: released"
    return 0
}

usage() {
    cat <<'EOF'
usage: rclone_drive.sh pull|push|lock-status|lock-acquire|lock-heartbeat|lock-verify|lock-release

Environment (normally in ~/.config/churchmap/intake.env):
  CHURCHMAP_RCLONE_REMOTE          gdrive:churchmap-handoff (required)
  CHURCHMAP_RCLONE_PRIVATE_REMOTE  gdrive:churchmap-private (optional)
  CHURCHMAP_DRIVE_MIRROR           local mirror (default /Volumes/data/code/churchmap-drive/churchmap-handoff)
  CHURCHMAP_INTAKE_LOCK_TTL        stale lock seconds (default 10800 = 3 hours)
  CHURCHMAP_RCLONE_BIN             rclone executable (default `rclone`)
EOF
}

case "${1:-}" in
    pull)
        need_rclone
        do_pull
        ;;
    push)
        need_rclone
        do_push
        ;;
    lock-status)
        need_rclone
        status="$(lock_status)"
        rc=$?
        printf '%s\n' "$status"
        exit "$rc"
        ;;
    lock-acquire)
        need_rclone
        lock_acquire
        ;;
    lock-heartbeat)
        need_rclone
        lock_heartbeat
        ;;
    lock-verify)
        need_rclone
        lock_verify
        ;;
    lock-release)
        need_rclone
        lock_release
        ;;
    -h | --help | help)
        usage
        ;;
    *)
        usage >&2
        exit 2
        ;;
esac
