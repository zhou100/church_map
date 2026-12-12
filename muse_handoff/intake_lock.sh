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
INTAKE_LOCK_FILE=""
INTAKE_LOCK_OWNED=0
INTAKE_LOCK_TTL="${CHURCHMAP_INTAKE_LOCK_TTL:-10800}"

_intake_lock_host() {
    hostname 2>/dev/null || printf 'unknown'
}

intake_lock_acquire() {
    local file="${1:?intake_lock_acquire needs a lock path}" host now state epoch age tmp
    INTAKE_LOCK_FILE="$file"
    mkdir -p "$(dirname "$file")" 2>/dev/null || true
    host="$(_intake_lock_host)"
    now="$(date -u +%s)"
    if [[ -f $file ]]; then
        state="$(sed -n 's/^state=//p' "$file" 2>/dev/null | head -n 1)"
        epoch="$(sed -n 's/^epoch=//p' "$file" 2>/dev/null | head -n 1)"
        if [[ $state == held && $epoch =~ ^[0-9]+$ ]]; then
            age=$((now - epoch))
            ((age < 0)) && age=0
            if ((age < INTAKE_LOCK_TTL)); then
                echo "intake: $file held by $(sed -n 's/^host=//p' "$file" 2>/dev/null | head -n 1) for ${age}s" >&2
                return 1
            fi
        fi
    fi
    tmp="$file.tmp.$$"
    printf 'version=1\nstate=held\nhost=%s\nstarted_at=%s\nepoch=%s\npid=%s\n' \
        "$host" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$now" "$$" >"$tmp" 2>/dev/null \
        || { rm -f "$tmp" 2>/dev/null; return 1; }
    mv -f "$tmp" "$file" 2>/dev/null || { rm -f "$tmp" 2>/dev/null; return 1; }
    INTAKE_LOCK_OWNED=1
    return 0
}

intake_lock_release() {
    ((INTAKE_LOCK_OWNED == 1)) || return 0
    local file="$INTAKE_LOCK_FILE" host tmp
    [[ -n $file && -f $file ]] || return 0
    host="$(_intake_lock_host)"
    # Only the owner releases: a different host means the lock already moved on.
    if ! grep -q "^host=$host$" "$file" 2>/dev/null; then
        INTAKE_LOCK_OWNED=0
        return 0
    fi
    tmp="$file.tmp.$$"
    printf 'version=1\nstate=released\nhost=%s\nstarted_at=%s\nepoch=%s\npid=%s\n' \
        "$host" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$(date -u +%s)" "$$" >"$tmp" 2>/dev/null \
        || rm -f "$tmp" 2>/dev/null
    mv -f "$tmp" "$file" 2>/dev/null || rm -f "$tmp" 2>/dev/null
    INTAKE_LOCK_OWNED=0
}
