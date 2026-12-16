#!/usr/bin/env bash
# One cross-machine intake lock. Source it, then:
#
#   intake_lock_acquire "$CHURCHMAP_DRIVE/.churchmap-intake.lock" || exit 0
#   trap intake_lock_release EXIT
#
# The file lives in the shared Drive handoff folder so the desktop G: pull, the
# Mac cycle and a direct intake_incremental.sh run serialize on one path. It uses
# the version=1/state=held/host/epoch format rclone_drive.sh already reads, and is
# written with a temp file + rename so a reader never sees a half-written state.
# The owner refreshes a `heartbeat` timestamp as it makes progress; staleness is
# measured from that heartbeat (or epoch for older lock files), so a long cycle
# that keeps advancing keeps the lock while a stuck cycle's lock can be reclaimed.
#
# Decisions about the lock are made under a short-lived sibling mutex directory
# ($file.mutex): the first contender creates it, and only the process whose
# noclobber (O_CREAT|O_EXCL) owner-file write succeeds holds it, so two
# processes that both see the lock free or stale serialize even when a
# coreutils mkdir build reports success for a lost create race. Each
# acquisition carries a unique token in the lock body; release only overwrites
# the file when the token still matches, so an owner whose stale lock was
# reclaimed cannot mark the new owner's lock released.
INTAKE_LOCK_FILE=""
INTAKE_LOCK_OWNED=0
INTAKE_LOCK_TOKEN=""
INTAKE_LOCK_TTL="${CHURCHMAP_INTAKE_LOCK_TTL:-10800}"
INTAKE_LOCK_WAIT_STEPS="${CHURCHMAP_INTAKE_LOCK_WAIT_STEPS:-100}"
INTAKE_LOCK_MUTEX_STALE="${CHURCHMAP_INTAKE_LOCK_MUTEX_STALE:-60}"
[[ $INTAKE_LOCK_TTL =~ ^[0-9]+$ ]] || INTAKE_LOCK_TTL=10800
[[ $INTAKE_LOCK_WAIT_STEPS =~ ^[0-9]+$ ]] || INTAKE_LOCK_WAIT_STEPS=100
[[ $INTAKE_LOCK_MUTEX_STALE =~ ^[0-9]+$ ]] || INTAKE_LOCK_MUTEX_STALE=60
_INTAKE_LOCK_AGE=""

_intake_lock_host() {
    hostname 2>/dev/null || printf 'unknown'
}

_intake_lock_field() {
    local field=$1 file=$2
    sed -n "s/^${field}=//p" "$file" 2>/dev/null | head -n 1
}

_intake_lock_token() {
    local host=$1 now=$2
    printf '%s-%s-%s-%s%s' "$host" "$$" "$now" "${RANDOM:-0}" "${RANDOM:-0}"
}

_intake_lock_fresh_held() {
    local file=$1 now=$2 state epoch heartbeat age
    _INTAKE_LOCK_AGE=""
    [[ -f $file ]] || return 1
    state="$(_intake_lock_field state "$file")"
    [[ $state == held ]] || return 1
    epoch="$(_intake_lock_field epoch "$file")"
    [[ $epoch =~ ^[0-9]+$ ]] || return 1
    heartbeat="$(_intake_lock_field heartbeat "$file")"
    [[ $heartbeat =~ ^[0-9]+$ ]] || heartbeat="$epoch"
    age=$((now - heartbeat))
    if ((age < 0)); then
        age=0
    fi
    ((age < INTAKE_LOCK_TTL)) || return 1
    _INTAKE_LOCK_AGE="$age"
    return 0
}

_intake_lock_mtime() {
    local path=$1
    if [[ ${OSTYPE:-} == darwin* ]]; then
        stat -f %m "$path" 2>/dev/null
    else
        stat -c %Y "$path" 2>/dev/null
    fi
}

_intake_lock_take_mutex() {
    local mutex=$1 attempt=0 now mtime
    while ((attempt < INTAKE_LOCK_WAIT_STEPS)); do
        if mkdir "$mutex" 2>/dev/null; then
            # mkdir(1) is not a reliable test-and-set on every coreutils build:
            # uutils mkdir can exit 0 for the loser of a concurrent create race
            # (its first stat sees ENOENT, the kernel returns EEXIST, and the
            # utility re-stats and reports success). Only one contender can
            # create the owner file: the shell's noclobber redirection uses
            # O_CREAT|O_EXCL, so the directory is held by exactly one process.
            if ( set -C; printf '%s\n' "$$" >"$mutex/owner" ) 2>/dev/null; then
                return 0
            fi
        fi
        now="$(date -u +%s)"
        mtime="$(_intake_lock_mtime "$mutex")"
        if [[ $mtime =~ ^[0-9]+$ ]] && ((now - mtime >= INTAKE_LOCK_MUTEX_STALE)); then
            rm -f "$mutex/owner" 2>/dev/null || true
            if rmdir "$mutex" 2>/dev/null; then
                continue
            fi
        fi
        attempt=$((attempt + 1))
        sleep 0.05 2>/dev/null || sleep 1
    done
    return 1
}

_intake_lock_release_mutex() {
    local mutex=$1
    rm -f "$mutex/owner" 2>/dev/null || true
    rmdir "$mutex" 2>/dev/null || true
}

intake_lock_acquire() {
    local file="${1:?intake_lock_acquire needs a lock path}" host now tmp mutex token
    local started_at rc held_host
    INTAKE_LOCK_FILE="$file"
    INTAKE_LOCK_OWNED=0
    INTAKE_LOCK_TOKEN=""
    mkdir -p "$(dirname "$file")" 2>/dev/null || true
    host="$(_intake_lock_host)"
    mutex="$file.mutex"
    now="$(date -u +%s)"
    if _intake_lock_fresh_held "$file" "$now"; then
        held_host="$(_intake_lock_field host "$file")"
        echo "intake: $file held by $held_host for ${_INTAKE_LOCK_AGE}s" >&2
        return 1
    fi
    if ! _intake_lock_take_mutex "$mutex"; then
        echo "intake: could not take the lock mutex $mutex" >&2
        return 1
    fi
    # Re-check under the mutex: another writer may have acquired or reclaimed
    # the lock while we waited for the mutex.
    now="$(date -u +%s)"
    if _intake_lock_fresh_held "$file" "$now"; then
        held_host="$(_intake_lock_field host "$file")"
        _intake_lock_release_mutex "$mutex"
        echo "intake: $file held by $held_host for ${_INTAKE_LOCK_AGE}s" >&2
        return 1
    fi
    token="$(_intake_lock_token "$host" "$now")"
    started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    tmp="$file.tmp.$$.$RANDOM"
    rc=0
    if ! printf 'version=1\nstate=held\nhost=%s\nstarted_at=%s\nepoch=%s\nheartbeat=%s\npid=%s\ntoken=%s\n' \
            "$host" "$started_at" "$now" "$now" "$$" "$token" >"$tmp" 2>/dev/null; then
        rc=1
    elif ! mv -f "$tmp" "$file" 2>/dev/null; then
        rc=1
    fi
    if ((rc != 0)); then
        rm -f "$tmp" 2>/dev/null || true
        _intake_lock_release_mutex "$mutex"
        return 1
    fi
    # Confirm the generation we wrote is the one readers see.
    if [[ "$(_intake_lock_field token "$file")" != "$token" ]]; then
        _intake_lock_release_mutex "$mutex"
        return 1
    fi
    _intake_lock_release_mutex "$mutex"
    INTAKE_LOCK_TOKEN="$token"
    INTAKE_LOCK_OWNED=1
    return 0
}

intake_lock_heartbeat() {
    ((INTAKE_LOCK_OWNED == 1)) || return 0
    local file="$INTAKE_LOCK_FILE" token="$INTAKE_LOCK_TOKEN" host now tmp mutex
    local state stored_token started_at epoch pid
    [[ -n $file && -n $token && -f $file ]] || return 0
    mutex="$file.mutex"
    if ! _intake_lock_take_mutex "$mutex"; then
        return 0
    fi
    state="$(_intake_lock_field state "$file")"
    stored_token="$(_intake_lock_field token "$file")"
    if [[ $state != held || $stored_token != "$token" ]]; then
        _intake_lock_release_mutex "$mutex"
        return 0
    fi
    host="$(_intake_lock_field host "$file")"
    started_at="$(_intake_lock_field started_at "$file")"
    epoch="$(_intake_lock_field epoch "$file")"
    pid="$(_intake_lock_field pid "$file")"
    now="$(date -u +%s)"
    tmp="$file.tmp.$$.$RANDOM"
    if printf 'version=1\nstate=held\nhost=%s\nstarted_at=%s\nepoch=%s\nheartbeat=%s\npid=%s\ntoken=%s\n' \
            "$host" "$started_at" "$epoch" "$now" "$pid" "$token" >"$tmp" 2>/dev/null; then
        mv -f "$tmp" "$file" 2>/dev/null || rm -f "$tmp" 2>/dev/null || true
    else
        rm -f "$tmp" 2>/dev/null || true
    fi
    _intake_lock_release_mutex "$mutex"
    return 0
}

intake_lock_release() {
    ((INTAKE_LOCK_OWNED == 1)) || return 0
    local file="$INTAKE_LOCK_FILE" token="$INTAKE_LOCK_TOKEN" host tmp mutex
    local state stored_token started_at now
    INTAKE_LOCK_OWNED=0
    INTAKE_LOCK_TOKEN=""
    [[ -n $file && -n $token && -f $file ]] || return 0
    mutex="$file.mutex"
    if ! _intake_lock_take_mutex "$mutex"; then
        echo "intake: could not take the lock mutex $mutex to release $file" >&2
        return 0
    fi
    state="$(_intake_lock_field state "$file")"
    stored_token="$(_intake_lock_field token "$file")"
    if [[ $state != held || $stored_token != "$token" ]]; then
        _intake_lock_release_mutex "$mutex"
        return 0
    fi
    host="$(_intake_lock_host)"
    started_at="$(_intake_lock_field started_at "$file")"
    [[ -n $started_at ]] || started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    now="$(date -u +%s)"
    tmp="$file.tmp.$$.$RANDOM"
    if printf 'version=1\nstate=released\nhost=%s\nstarted_at=%s\nepoch=%s\nheartbeat=%s\npid=%s\ntoken=%s\n' \
            "$host" "$started_at" "$now" "$now" "$$" "$token" >"$tmp" 2>/dev/null; then
        mv -f "$tmp" "$file" 2>/dev/null || rm -f "$tmp" 2>/dev/null || true
    else
        rm -f "$tmp" 2>/dev/null || true
    fi
    _intake_lock_release_mutex "$mutex"
    return 0
}
