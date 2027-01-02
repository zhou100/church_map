#!/usr/bin/env bash
# Unattended Muse returns intake for the always-on Mac mini.
#
# One cycle, safe to run every 2-4 hours and safe to overlap with a delayed run:
#   1. pull delivered packages from the shared Drive queue (with rclone, first
#      pull the remote handoff folder into the local mirror);
#   2. validate and ingest them (incremental command if the checkout has one,
#      otherwise drive_sync.py pull, which already validates/rechecks/rebuilds);
#   3. rebuild the analytics sidecar with dbt;
#   4. run the read-only publication gate (no writes);
#   5. publish only the routine gate sections A, B and E, and only when the
#      approved counts match the dry-run counts. C, D and every full-review row
#      stay for a human/bot review. This script never calls --revert, so it never
#      deletes a production row.
#   6. top up Muse's queue with muse_handoff/topup_queue.sh when open work is
#      under about one day (CHURCHMAP_TOPUP_BELOW, default 12 packages).
#   7. with rclone, push new packages, status and reference files back to Drive;
#   8. append a one-line counts summary to $CHURCHMAP_PRIVATE_DIR/intake_log.csv.
#      Generated seeds are gitignored (the manifest is also in the private Drive
#      store); the cycle does not commit or push to the checkout.
#
# Missing Drive folder, secrets, virtualenv or database are logged as a skip and
# the script exits 0. A step that ran and failed exits non-zero.
#
# Configuration: ~/.config/churchmap/intake.env (created by
# muse_handoff/mac/setup_mac_intake.sh), plus the owner's env.local and
# ~/.config/churchmap/publish.env. See OWNER_TODO.md. Never echo secret values.
#
# Headless Drive: when CHURCHMAP_RCLONE_REMOTE is set, CHURCHMAP_DRIVE becomes
# the local mirror, rclone runs pull before the cycle and push after publish and
# top-up, and the lock is the remote .churchmap-intake.lock (three-hour stale
# timeout). Without it, the original filesystem/Google Drive for desktop path
# is unchanged.

set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"

# launchd lets the Apple-signed git open this checkout under /Volumes/data;
# Homebrew's ad-hoc git blocks there, so prefer /usr/bin/git for the receipt.
GIT_BIN="${CHURCHMAP_GIT:-}"
if [[ -z $GIT_BIN ]]; then
    if [[ -x /usr/bin/git ]]; then
        GIT_BIN=/usr/bin/git
    else
        GIT_BIN="$(command -v git 2>/dev/null || printf git)"
    fi
fi

# launchd starts this job with dataless-file materialization disabled, so a
# Google Drive File Provider placeholder read fails with EDEADLK. Re-exec
# through the policy helper before any Drive read; the process policy is
# inherited by every child (bash readers, Python, dbt). Other platforms skip it.
if [[ ${CHURCHMAP_DATALESS_IO_POLICY:-0} != 1 && $(uname -s) == Darwin ]]; then
    _io_helper="$REPO/muse_handoff/mac/apply_io_policy.py"
    _io_python="$(command -v python3 2>/dev/null || true)"
    _self="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
    if [[ -r $_io_helper && -n $_io_python ]]; then
        exec "$_io_python" "$_io_helper" --exec /bin/bash "$_self" "$@"
    fi
fi

# Postgres refuses to start under launchd (multithreaded postmaster) without a
# valid locale; make the fallback pg_ctl start in this script inherit one too.
if [[ $(uname -s) == Darwin ]]; then
    export LC_ALL="${LC_ALL:-en_US.UTF-8}"
    export LANG="${LANG:-en_US.UTF-8}"
fi

# --- configuration ---------------------------------------------------------
# Sourcing is deliberately quiet: an unreadable file is an owner task, not an
# error, and no value is ever printed.
for env_file in \
    "${CHURCHMAP_INTAKE_ENV:-$HOME/.config/churchmap/intake.env}" \
    "$REPO/env.local" \
    "$HOME/.config/churchmap/publish.env"; do
    if [[ -r $env_file ]]; then
        set -a
        # shellcheck disable=SC1090
        . "$env_file"
        set +a
    fi
done

# Shared private-store paths and the one cross-machine lock helper. Sourcing this
# before PRIVATE means the Drive private root is used when it is configured.
# shellcheck source=SCRIPTDIR/private_env.sh
. "$REPO/muse_handoff/private_env.sh"
# shellcheck source=SCRIPTDIR/intake_lock.sh
. "$REPO/muse_handoff/intake_lock.sh"

PRIVATE="${CHURCHMAP_PRIVATE_DIR:-$HOME/churchmap-private}"
LOG="$PRIVATE/intake.log"
SUMMARY="$PRIVATE/intake_log.csv"
COUNTS="$REPO/muse_handoff/mac/intake_counts.py"
mkdir -p "$PRIVATE" 2>/dev/null || true
chmod 700 "$PRIVATE" 2>/dev/null || true
touch "$LOG" 2>/dev/null || true
chmod 600 "$LOG" 2>/dev/null || true

# --- optional headless Drive through rclone --------------------------------
# A remotely administered Mac has no GUI login, so Google Drive for desktop
# cannot sign in. With CHURCHMAP_RCLONE_REMOTE set, the intake reads and writes
# a local mirror and rclone moves only returns/status in and new work out.
RCLONE_REMOTE="${CHURCHMAP_RCLONE_REMOTE:-}"
MIRROR="${CHURCHMAP_DRIVE_MIRROR:-/Volumes/data/code/churchmap-drive/churchmap-handoff}"
RCLONE_DRIVE="$REPO/muse_handoff/mac/rclone_drive.sh"
REMOTE_LOCK_OWNED=0
REMOTE_LOCK_LOST=0
REMOTE_LOCK_LAST_RENEW=0
REMOTE_LOCK_RENEW_INTERVAL="${CHURCHMAP_REMOTE_LOCK_RENEW_INTERVAL:-}"
if [[ ! $REMOTE_LOCK_RENEW_INTERVAL =~ ^[1-9][0-9]*$ ]]; then
    REMOTE_LOCK_RENEW_INTERVAL=$(( INTAKE_LOCK_TTL / 3 ))
    ((REMOTE_LOCK_RENEW_INTERVAL < 1)) && REMOTE_LOCK_RENEW_INTERVAL=1
fi
if [[ -n $RCLONE_REMOTE ]]; then
    export CHURCHMAP_DRIVE="$MIRROR"
    export CHURCHMAP_DRIVE_MIRROR="$MIRROR"
    export CHURCHMAP_RCLONE_REMOTE="$RCLONE_REMOTE"
fi

_remote_lock_maybe_renew() {
    ((REMOTE_LOCK_OWNED == 1)) || return 0
    [[ -n $RCLONE_REMOTE && -x $RCLONE_DRIVE ]] || return 0
    local now rc=0
    now="$(date -u +%s)"
    ((now - REMOTE_LOCK_LAST_RENEW >= REMOTE_LOCK_RENEW_INTERVAL)) || return 0
    "$RCLONE_DRIVE" lock-heartbeat >>"$LOG" 2>&1 || rc=$?
    if ((rc == 0)); then
        REMOTE_LOCK_LAST_RENEW="$now"
    elif ((rc == 1)); then
        REMOTE_LOCK_OWNED=0
        REMOTE_LOCK_LOST=1
        printf '%s lock: remote lock lost during heartbeat renewal\n' \
            "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >>"$LOG" 2>/dev/null || true
    fi
    return 0
}

require_remote_lock() {
    [[ -n $RCLONE_REMOTE ]] || return 0
    local stage=$1 now rc=0
    if ((REMOTE_LOCK_LOST == 1 || REMOTE_LOCK_OWNED == 0)); then
        rc=1
    else
        now="$(date -u +%s)"
        if ((now - REMOTE_LOCK_LAST_RENEW >= REMOTE_LOCK_RENEW_INTERVAL)); then
            "$RCLONE_DRIVE" lock-heartbeat >>"$LOG" 2>&1 || rc=$?
            ((rc == 0)) && REMOTE_LOCK_LAST_RENEW="$now"
        else
            "$RCLONE_DRIVE" lock-verify >>"$LOG" 2>&1 || rc=$?
        fi
    fi
    if ((rc != 0)); then
        REMOTE_LOCK_OWNED=0
        REMOTE_LOCK_LOST=1
        log "lock: remote lock lost before $stage; aborting without advancing shared state"
        write_summary "lock-lost" "${pulled:-0}" "${ingested:-0}" "${open_work:-0}" \
            "${approved:-0}" "${written:-0}" "remote-lock-lost"
        exit 1
    fi
}

log() {
    local line
    line="$(date -u +%Y-%m-%dT%H:%M:%SZ) $*"
    printf '%s\n' "$line" >>"$LOG" 2>/dev/null || true
    printf '%s\n' "$line" >&2
    if [[ ${INTAKE_LOCK_OWNED:-0} == 1 ]] && declare -F intake_lock_heartbeat >/dev/null; then
        intake_lock_heartbeat || true
    fi
    _remote_lock_maybe_renew
}

# One durable line per pipeline step, written when the step starts. If a step
# ever hangs again, the last line in $PRIVATE/intake.log names it.
step() {
    log "step $1: ${2:-starting}"
}

# --- owner alert for a run of pull failures --------------------------------
# Three consecutive pull-failed rows in $SUMMARY open (or update) one issue in
# the public repo; the first later ok cycle closes it. The issue body carries
# only counts and the summary line, never private log contents.
PULL_FAILURE_ALERT_STREAK=3
PULL_FAILURE_ALERT_TITLE="${CHURCHMAP_PULL_ALERT_TITLE:-churchmap-intake: scheduled pull failing}"
PULL_FAILURE_ALERT_REPO="${CHURCHMAP_PULL_ALERT_REPO:-zhou100/church_map}"
PULL_FAILURE_ALERT_STATE="$PRIVATE/pull_failure.issue"

pull_failure_streak() {
    awk -F, 'NR > 1 { if ($2 == "pull-failed") n++; else n = 0 } END { print n + 0 }' \
        "$SUMMARY" 2>/dev/null || printf '0\n'
}

alert_run() {
    if declare -F churchmap_run_timeout >/dev/null 2>&1; then
        churchmap_run_timeout 20 "$@"
    else
        "$@"
    fi
}

update_pull_failure_alert() {
    local status=$1 streak issue_num gh_bin body last_row new_url
    streak="$(pull_failure_streak)"
    gh_bin="${CHURCHMAP_GH:-$(command -v gh 2>/dev/null || true)}"
    if (( streak >= PULL_FAILURE_ALERT_STREAK )); then
        if [[ -z $gh_bin || ! -x $gh_bin ]]; then
            log "alert: pull failed $streak cycles in a row; gh is unavailable, issue not created or updated"
            return 0
        fi
        last_row="$(tail -n 1 "$SUMMARY" 2>/dev/null || true)"
        body="$(printf '%s\n' \
            "The Mac launchd intake (com.churchmap.intake) has recorded **$streak consecutive pull-failed cycles**." \
            "" \
            "- Latest summary row: \`$last_row\`" \
            "- Check the Mac's \`churchmap-private/intake.log\` for the failing step and error lines." \
            "" \
            "Opened once and updated by \`muse_handoff/intake_cycle.sh\` while the streak lasts; closed automatically when a cycle records status \`ok\`.")"
        issue_num=""
        if [[ -f $PULL_FAILURE_ALERT_STATE ]]; then
            issue_num="$(cat "$PULL_FAILURE_ALERT_STATE" 2>/dev/null || true)"
        fi
        if [[ ! $issue_num =~ ^[0-9]+$ ]]; then
            issue_num="$(alert_run env GH_PROMPT_DISABLED=1 NO_COLOR=1 "$gh_bin" issue list \
                --repo "$PULL_FAILURE_ALERT_REPO" --state open \
                --search "in:title \"$PULL_FAILURE_ALERT_TITLE\"" \
                --json number --jq '.[0].number // empty' 2>>"$LOG" || true)"
        fi
        if [[ $issue_num =~ ^[0-9]+$ ]]; then
            if alert_run env GH_PROMPT_DISABLED=1 NO_COLOR=1 "$gh_bin" issue edit "$issue_num" \
                    --repo "$PULL_FAILURE_ALERT_REPO" --title "$PULL_FAILURE_ALERT_TITLE" \
                    --body "$body" >>"$LOG" 2>&1; then
                printf '%s\n' "$issue_num" >"$PULL_FAILURE_ALERT_STATE"
                chmod 600 "$PULL_FAILURE_ALERT_STATE" 2>/dev/null || true
                log "alert: pull failed $streak cycles in a row; updated $PULL_FAILURE_ALERT_REPO#$issue_num"
            else
                log "alert: pull failed $streak cycles in a row; could not update $PULL_FAILURE_ALERT_REPO#$issue_num"
            fi
        elif new_url="$(alert_run env GH_PROMPT_DISABLED=1 NO_COLOR=1 "$gh_bin" issue create \
                --repo "$PULL_FAILURE_ALERT_REPO" --title "$PULL_FAILURE_ALERT_TITLE" \
                --body "$body" 2>>"$LOG")"; then
            issue_num="${new_url##*/}"
            if [[ $issue_num =~ ^[0-9]+$ ]]; then
                printf '%s\n' "$issue_num" >"$PULL_FAILURE_ALERT_STATE"
                chmod 600 "$PULL_FAILURE_ALERT_STATE" 2>/dev/null || true
                log "alert: pull failed $streak cycles in a row; opened $new_url"
            else
                log "alert: pull failed $streak cycles in a row; issue create returned an unexpected URL"
            fi
        else
            log "alert: pull failed $streak cycles in a row; could not create an issue in $PULL_FAILURE_ALERT_REPO"
        fi
    elif [[ $status == ok && -f $PULL_FAILURE_ALERT_STATE ]]; then
        issue_num="$(cat "$PULL_FAILURE_ALERT_STATE" 2>/dev/null || true)"
        if [[ $issue_num =~ ^[0-9]+$ && -n $gh_bin && -x $gh_bin ]]; then
            if alert_run env GH_PROMPT_DISABLED=1 NO_COLOR=1 "$gh_bin" issue close "$issue_num" \
                    --repo "$PULL_FAILURE_ALERT_REPO" \
                    --comment "Recovered: the scheduled intake recorded status ok, so the pull-failure alert is closed." >>"$LOG" 2>&1; then
                rm -f "$PULL_FAILURE_ALERT_STATE"
                log "alert: scheduled intake recovered; closed $PULL_FAILURE_ALERT_REPO#$issue_num"
            else
                log "alert: scheduled intake recovered; could not close $PULL_FAILURE_ALERT_REPO#$issue_num"
            fi
        fi
    fi
}

# Keep in sync with scripts/muse_state_store.MAX_TOTAL (5 GiB); the weekly
# cloud inputs warn once an upload reaches 70% of that limit.
r2_upload_limit=5368709120
r2_warn_percent=70
# publish-inputs prints JSON with a space after each colon; keep the patterns in
# variables so macOS /bin/bash 3.2 treats them as regexes rather than literals.
r2_bytes_pattern='"bytes":[[:space:]]*([0-9]+)'
r2_files_pattern='"files":[[:space:]]*([0-9]+)'

log_r2_upload_size() {
    local out=$1 bytes files pct
    if [[ $out =~ $r2_bytes_pattern ]]; then
        bytes=${BASH_REMATCH[1]}
        if [[ $out =~ $r2_files_pattern ]]; then
            files=${BASH_REMATCH[1]}
        else
            files=unknown
        fi
        pct=$(( (100 * bytes) / r2_upload_limit ))
        if (( 100 * bytes >= r2_warn_percent * r2_upload_limit )); then
            log "r2_inputs: WARNING: upload size ${bytes} bytes (${files} files, ${pct}% of ${r2_upload_limit} byte limit) is at or above ${r2_warn_percent}% of the limit"
        else
            log "r2_inputs: upload size ${bytes} bytes (${files} files, ${pct}% of ${r2_upload_limit} byte limit)"
        fi
    else
        log "r2_inputs: WARNING: upload size unavailable (result did not report bytes)"
    fi
}

write_summary() {
    local status=$1 pulled=$2 ingested=$3 open=$4 approved=$5 written=$6 note=$7
    [[ -f $SUMMARY ]] || printf 'utc,status,pulled,ingested,open,approved,written,note\n' >"$SUMMARY"
    printf '%s,%s,%s,%s,%s,%s,%s,%s\n' \
        "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$status" "$pulled" "$ingested" \
        "$open" "$approved" "$written" "${note//,/;}" >>"$SUMMARY"
    update_pull_failure_alert "$status" || true
}

# One shared Drive lock for every writer (the desktop hourly pull, this cycle and
# intake_incremental.sh). The Mac may also hold the rclone remote lock below for
# transport; the wrapper is told the shared lock is already held.
LOCK_FILE="$CHURCHMAP_DRIVE/.churchmap-intake.lock"
if ! intake_lock_acquire "$LOCK_FILE"; then
    log "another intake cycle holds $LOCK_FILE; skipping"
    write_summary "locked" 0 0 0 0 0 "lock-held"
    exit 0
fi
export CHURCHMAP_LOCK_HELD=1
REMOTE_LOCK_OWNED=0

# shellcheck disable=SC2317,SC2329  # invoked by the EXIT trap
release_lock() {
    if ((REMOTE_LOCK_OWNED == 1)) && [[ -n $RCLONE_REMOTE && -x $RCLONE_DRIVE ]]; then
        "$RCLONE_DRIVE" lock-release >>"$LOG" 2>&1 || true
    fi
    intake_lock_release
}
trap release_lock EXIT

# --- remote lock, then pull (only when rclone is configured) ---------------
if [[ -n $RCLONE_REMOTE ]]; then
    if [[ ! -x $RCLONE_DRIVE ]]; then
        log "skip: $RCLONE_DRIVE is missing (update the checkout)"
        write_summary "skipped" 0 0 0 0 0 "rclone-wrapper-missing"
        exit 0
    fi
    if ! command -v "${CHURCHMAP_RCLONE_BIN:-rclone}" >/dev/null 2>&1; then
        log "skip: rclone is not installed (run: brew install rclone)"
        write_summary "skipped" 0 0 0 0 0 "rclone-missing"
        exit 0
    fi
    if ! mkdir -p "$MIRROR" 2>>"$LOG"; then
        log "skip: could not create the rclone mirror $MIRROR"
        write_summary "skipped" 0 0 0 0 0 "mirror-unwritable"
        exit 0
    fi
    export CHURCHMAP_REMOTE_LOCK_TOKEN="$INTAKE_LOCK_TOKEN"
    "$RCLONE_DRIVE" lock-acquire >>"$LOG" 2>&1
    lock_rc=$?
    if ((lock_rc == 1)); then
        log "another host holds the remote lock $RCLONE_REMOTE/.churchmap-intake.lock; skipping"
        write_summary "locked" 0 0 0 0 0 "remote-lock-held"
        exit 0
    elif ((lock_rc != 0)); then
        log "could not acquire the remote lock (rc=$lock_rc); see $LOG"
        write_summary "failed" 0 0 0 0 0 "rclone-lock-failed"
        exit 1
    fi
    REMOTE_LOCK_OWNED=1
    REMOTE_LOCK_LOST=0
    REMOTE_LOCK_LAST_RENEW="$(date -u +%s)"
    step pull "rclone $RCLONE_REMOTE -> $MIRROR"
    log "pull: rclone $RCLONE_REMOTE -> $MIRROR"
    if ! "$RCLONE_DRIVE" pull >>"$LOG" 2>&1; then
        log "pull: rclone pull failed; see $LOG"
        write_summary "pull-failed" 0 0 0 0 0 "rclone-pull-failed"
        exit 1
    fi
fi

# --- preflight -------------------------------------------------------------
step preflight "checking Drive, virtualenv and helpers"
DRIVE="${CHURCHMAP_DRIVE:-}"
if [[ -z $DRIVE ]]; then
    log "skip: CHURCHMAP_DRIVE is not set (see OWNER_TODO.md)"
    write_summary "skipped" 0 0 0 0 0 "drive-unset"
    exit 0
fi
if [[ ! -d $DRIVE ]]; then
    log "skip: Drive folder is not present: $DRIVE"
    write_summary "skipped" 0 0 0 0 0 "drive-missing"
    exit 0
fi

cd "$REPO" || exit 1
PY="$REPO/analytics/.venv/bin/python"
DBT="$REPO/analytics/.venv/bin/dbt"
if [[ ! -x $PY || ! -x $DBT ]]; then
    log "skip: analytics virtualenv is missing ($REPO/analytics/.venv)"
    write_summary "skipped" 0 0 0 0 0 "venv-missing"
    exit 0
fi
if [[ ! -f $COUNTS ]]; then
    log "error: $COUNTS is missing"
    write_summary "failed" 0 0 0 0 0 "counts-helper-missing"
    exit 1
fi

PGHOST="${ANALYTICS_PGHOST:-127.0.0.1}"
PGPORT="${ANALYTICS_PGPORT:-5433}"
PGDATA="${CHURCHMAP_PG_DIR:-$HOME/churchmap-pg}"
PG_START_TIMEOUT="${CHURCHMAP_PG_START_TIMEOUT:-30}"
if [[ ! $PG_START_TIMEOUT =~ ^[1-9][0-9]*$ ]]; then
    PG_START_TIMEOUT=30
fi
PG_BIN="${CHURCHMAP_PG_BIN:-}"
if [[ -z $PG_BIN ]]; then
    if prefix="$(brew --prefix postgresql@16 2>/dev/null)"; then
        PG_BIN="$prefix/bin"
    fi
fi

# Client connections (pg_isready, psycopg, dbt) prefer the cluster's Unix
# socket on macOS; the server itself still listens on loopback only.
PG_TARGET_LIB="$REPO/muse_handoff/mac/pg_target.sh"
if [[ ! -r $PG_TARGET_LIB ]]; then
    log "error: $PG_TARGET_LIB is missing (update the checkout)"
    write_summary "failed" 0 0 0 0 0 "pg-target-helper-missing"
    exit 1
fi
# shellcheck source=SCRIPTDIR/mac/pg_target.sh
. "$PG_TARGET_LIB"

PG_SOCKET=""
PG_TARGET_HOST="$PGHOST"

# Re-run after a start: a freshly started cluster creates the socket file that
# the macOS default detection looks for.
resolve_pg_socket() {
    PG_SOCKET=""
    PG_TARGET_HOST="$PGHOST"
    if PG_SOCKET="$(churchmap_pg_socket "$PGDATA" "$PGPORT")"; then
        PG_TARGET_HOST="$PG_SOCKET"
    fi
}

# pg_isready's own -t 3 plus a shell-level watchdog: a launchd hang becomes a
# logged skip instead of a multi-minute stall.
pg_ready() {
    [[ -n $PG_BIN && -x $PG_BIN/pg_isready ]] || return 1
    local rc
    churchmap_run_timeout 3 "$PG_BIN/pg_isready" -h "$PG_TARGET_HOST" \
        -p "$PGPORT" -t 3 -q 2>/dev/null
    rc=$?
    if ((rc == 124)); then
        log "pg: pg_isready on $PG_TARGET_HOST:$PGPORT timed out after 3s; treating it as not ready"
    fi
    return "$rc"
}

resolve_pg_socket
if [[ -n $PG_SOCKET ]]; then
    step pg "probing Unix socket $PG_SOCKET on port $PGPORT"
else
    step pg "probing TCP $PGHOST:$PGPORT"
fi

if ! pg_ready; then
    if [[ -n $PG_BIN && -x $PG_BIN/pg_ctl && -d $PGDATA ]]; then
        # The socket is only -k. listen_addresses stays loopback and never
        # receives the socket path.
        log "pg: starting local Postgres on 127.0.0.1:$PGPORT (socket dir $PGDATA)"
        start_rc=0
        churchmap_run_timeout "$PG_START_TIMEOUT" "$PG_BIN/pg_ctl" -D "$PGDATA" \
            -l "$PGDATA/server.log" \
            -o "-p $PGPORT -k $PGDATA -c listen_addresses=127.0.0.1" start >>"$LOG" 2>&1 || start_rc=$?
        if ((start_rc == 124)); then
            log "pg: pg_ctl start timed out after ${PG_START_TIMEOUT}s; local Postgres is not ready (will retry next cycle)"
        else
            deadline=$((SECONDS + 30))
            while ((SECONDS < deadline)); do
                # The socket file appears a moment after pg_ctl returns; re-resolve
                # each pass so the retries never keep probing TCP.
                resolve_pg_socket
                pg_ready && break
                sleep 1
            done
        fi
    fi
fi
if ! pg_ready; then
    log "skip: local Postgres is not ready on ${PG_SOCKET:-$PGHOST}:$PGPORT (run setup_mac_intake.sh)"
    write_summary "skipped" 0 0 0 0 0 "postgres-missing"
    exit 0
fi

if [[ -n $PG_SOCKET ]]; then
    # Every client child (including drive_sync's dbt and geocode) reads
    # ANALYTICS_PGHOST from profiles.yml; do not fall back to launchd TCP here.
    export ANALYTICS_PGHOST="$PG_SOCKET"
    if [[ -z ${ANALYTICS_DATABASE_URL:-} ]]; then
        ANALYTICS_DATABASE_URL="$(churchmap_pg_url "$PG_SOCKET" \
            "${ANALYTICS_PGUSER:-analytics}" "${ANALYTICS_PGDATABASE:-churchmap_analytics}" \
            "$PGPORT")"
        log "pg: using Unix socket $PG_SOCKET for pg_isready, psycopg and dbt"
    else
        log "pg: using Unix socket $PG_SOCKET for pg_isready and dbt (ANALYTICS_DATABASE_URL is set in the environment)"
    fi
else
    ANALYTICS_DATABASE_URL="${ANALYTICS_DATABASE_URL:-postgresql://${ANALYTICS_PGUSER:-analytics}@$PGHOST:$PGPORT/${ANALYTICS_PGDATABASE:-churchmap_analytics}}"
fi
export ANALYTICS_DATABASE_URL
if ! churchmap_run_timeout 15 "$PY" - "$ANALYTICS_DATABASE_URL" <<'PY' >>"$LOG" 2>&1
import sys
import psycopg

with psycopg.connect(sys.argv[1], connect_timeout=5) as con:
    if con.execute("select to_regclass('raw.churches')").fetchone()[0] is None:
        raise SystemExit(2)
PY
then
    log "skip: sidecar database is not initialised; run: $REPO/muse_handoff/mac/rebuild_sidecar.sh"
    write_summary "skipped" 0 0 0 0 0 "database-uninitialised"
    exit 0
fi

get_count() {
    printf '%s\n' "$1" | sed -n "s/^$2=//p"
}

STATUS_CSV="${CHURCHMAP_REGISTRY_DIR:-$REPO/muse_handoff/outbox}/status.csv"
before="$("$PY" "$COUNTS" status "$STATUS_CSV" 2>>"$LOG" || true)"
before_packages=$(get_count "$before" packages)
before_ingested=$(get_count "$before" ingested)

# --- 1-2. pull, validate, ingest ------------------------------------------
if [[ -z $RCLONE_REMOTE ]]; then
    step pull "local Drive $CHURCHMAP_DRIVE (no rclone)"
fi
step ingest "validating and ingesting delivered returns"
log "pull: starting"
pull_rc=0
if [[ -n ${CHURCHMAP_INTAKE_CMD:-} ]]; then
    log "pull: running CHURCHMAP_INTAKE_CMD"
    bash -c "$CHURCHMAP_INTAKE_CMD" >>"$LOG" 2>&1 || pull_rc=$?
elif [[ -x $REPO/muse_handoff/incremental_intake.sh ]]; then
    log "pull: running muse_handoff/incremental_intake.sh"
    "$REPO/muse_handoff/incremental_intake.sh" >>"$LOG" 2>&1 || pull_rc=$?
elif [[ -x $REPO/muse_handoff/intake_incremental.sh ]]; then
    log "pull: running muse_handoff/intake_incremental.sh"
    CHURCHMAP_LOCK_HELD=1 "$REPO/muse_handoff/intake_incremental.sh" >>"$LOG" 2>&1 || pull_rc=$?
elif [[ -f $REPO/muse_handoff/incremental_intake.py ]]; then
    log "pull: running muse_handoff/incremental_intake.py"
    "$PY" "$REPO/muse_handoff/incremental_intake.py" >>"$LOG" 2>&1 || pull_rc=$?
elif [[ -x $REPO/analytics/scripts/muse_intake_incremental.sh ]]; then
    log "pull: running analytics/scripts/muse_intake_incremental.sh"
    "$REPO/analytics/scripts/muse_intake_incremental.sh" >>"$LOG" 2>&1 || pull_rc=$?
else
    log "pull: drive_sync.py pull (validates, rechecks, rebuilds seeds and dbt)"
    CHURCHMAP_ANALYTICS_PYTHON="$PY" "$PY" "$REPO/muse_handoff/drive_sync.py" pull >>"$LOG" 2>&1 || pull_rc=$?
fi
if ((pull_rc != 0)); then
    log "pull failed (rc=$pull_rc); see $LOG"
    write_summary "pull-failed" 0 0 0 0 0 "pull-failed"
    exit 1
fi

after="$("$PY" "$COUNTS" status "$STATUS_CSV" 2>>"$LOG" || true)"
after_packages=$(get_count "$after" packages)
after_ingested=$(get_count "$after" ingested)
open_work=$(get_count "$after" open)
pulled=$((after_packages - before_packages))
ingested=$((after_ingested - before_ingested))
((pulled < 0)) && pulled=0
((ingested < 0)) && ingested=0
log "pull: packages +$pulled, ingested +$ingested, open work ${open_work:-0}"

# Generated seeds are gitignored and no longer committed; a just-pulled or
# fresh checkout may not have them yet, but dbt needs both to build. Even when
# they exist, run the seed input guard before dbt and publishing: a received
# package with no return file, or a processed package with no re-check file,
# must stop the cycle instead of silently rebuilding or publishing incomplete
# seeds. CHURCHMAP_ALLOW_MISSING_INPUTS=1 passes the explicit override flag.
run_build_seeds() {
    local check=$1
    if [[ $check == 1 ]]; then
        if [[ ${CHURCHMAP_ALLOW_MISSING_INPUTS:-0} == 1 ]]; then
            "$PY" "$REPO/analytics/scripts/build_seeds.py" --check-inputs --allow-missing-inputs
        else
            "$PY" "$REPO/analytics/scripts/build_seeds.py" --check-inputs
        fi
    elif [[ ${CHURCHMAP_ALLOW_MISSING_INPUTS:-0} == 1 ]]; then
        "$PY" "$REPO/analytics/scripts/build_seeds.py" --allow-missing-inputs
    else
        "$PY" "$REPO/analytics/scripts/build_seeds.py"
    fi
}
seed_rebuild_reason=""
if [[ ! -f "$REPO/analytics/dbt/seeds/muse_manifest.csv" \
        || ! -f "$REPO/analytics/dbt/seeds/dedup_candidates.csv" ]]; then
    seed_rebuild_reason="generated seeds missing"
elif ! "$PY" "$REPO/analytics/scripts/build_seeds.py" --check-seed-columns >>"$LOG" 2>&1; then
    seed_rebuild_reason="generated seed columns do not match build_seeds.py"
fi
if [[ -n $seed_rebuild_reason ]]; then
    log "dbt: $seed_rebuild_reason; running build_seeds.py"
    if ! run_build_seeds 0 >>"$LOG" 2>&1; then
        log "dbt: build_seeds.py failed; see $LOG"
        write_summary "dbt-failed" "$pulled" "$ingested" "${open_work:-0}" 0 0 "seeds-failed"
        exit 1
    fi
else
    log "dbt: checking seed inputs"
    if ! run_build_seeds 1 >>"$LOG" 2>&1; then
        log "dbt: seed input guard failed; see $LOG"
        write_summary "dbt-failed" "$pulled" "$ingested" "${open_work:-0}" 0 0 "seeds-failed"
        exit 1
    fi
fi

# --- 2b. call-first live page check (bounded, never blocks intake) ----------
# Runs when CALL_FIRST_ENABLED is on (or CHURCHMAP_CALL_FIRST_CHECK=1 to warm
# receipts before switching on). Reuses recheck_sources.Fetcher (robots.txt and
# per-host delays). Completed receipts are saved atomically without page text;
# a timeout or failure is logged and never stops intake.
if [[ ${CALL_FIRST_ENABLED:-false} == true || ${CALL_FIRST_ENABLED:-false} == 1 \
        || ${CHURCHMAP_CALL_FIRST_CHECK:-0} == 1 ]]; then
    step call_first_live "checking live pages for call-first candidates"
    cf_timeout="${CHURCHMAP_CALL_FIRST_TIMEOUT:-600}"
    if [[ ! $cf_timeout =~ ^[1-9][0-9]*$ ]]; then
        cf_timeout=600
    fi
    cf_inner_timeout=$((cf_timeout > 60 ? cf_timeout - 60 : cf_timeout))
    cf_rc=0
    cf_out="$(churchmap_run_timeout "$cf_timeout" "$PY" \
        "$REPO/analytics/scripts/check_call_first_live.py" \
        --timeout-seconds "$cf_inner_timeout" 2>>"$LOG")" || cf_rc=$?
    if ((cf_rc == 0)); then
        log "call_first_live: $cf_out"
        cf_updated="$(printf '%s' "$cf_out" | "$PY" -c 'import json,sys; print(json.load(sys.stdin).get("updated", 0))' 2>/dev/null || printf '0')"
        if [[ $cf_updated =~ ^[1-9][0-9]*$ ]]; then
            if ! run_build_seeds 0 >>"$LOG" 2>&1; then
                log "call_first_live: WARNING: seed rebuild after live check failed; continuing with prior seeds"
            fi
        fi
    elif ((cf_rc == 124)); then
        log "call_first_live: timed out after ${cf_timeout}s; continuing intake"
    else
        log "call_first_live: failed (rc=$cf_rc); continuing intake"
    fi
fi

# --- 3. dbt ----------------------------------------------------------------
today="$(TZ=America/Los_Angeles date +%F)"
readiness_note=""
step readiness_refresh "refreshing published columns from production (read-only)"
if ! "$PY" "$REPO/analytics/scripts/refresh_published.py" >>"$LOG" 2>&1; then
    readiness_note=";readiness-refresh-failed"
    log "readiness: production published refresh failed; building without readiness changes"
fi
step dbt "dbt build (as_of_date=$today)"
# profiles.yml reads ANALYTICS_PGHOST for client connections. Pass the socket
# only to dbt; the server's listen_addresses is untouched.
dbt_build() {
    local cf_var=false
    if [[ ${CALL_FIRST_ENABLED:-false} == true || ${CALL_FIRST_ENABLED:-false} == 1 ]]; then
        cf_var=true
    fi
    if [[ -n $PG_SOCKET ]]; then
        ANALYTICS_PGHOST="$PG_SOCKET" DBT_PROFILES_DIR="$REPO/analytics/dbt" \
            "$DBT" build --project-dir "$REPO/analytics/dbt" --full-refresh --quiet \
            --exclude tag:slow --vars "{as_of_date: '$today', enable_call_first: $cf_var}"
    else
        DBT_PROFILES_DIR="$REPO/analytics/dbt" \
            "$DBT" build --project-dir "$REPO/analytics/dbt" --full-refresh --quiet \
            --exclude tag:slow --vars "{as_of_date: '$today', enable_call_first: $cf_var}"
    fi
}
if ! dbt_build >>"$LOG" 2>&1; then
    log "dbt build failed; see $LOG"
    write_summary "dbt-failed" "$pulled" "$ingested" "${open_work:-0}" 0 0 "dbt-failed"
    exit 1
fi
# Ready-label expiry/recheck counts and the two warning views, visible in the
# one-line status summary below (B3 small fixes). Counts only; no subjects.
readiness_lists="$("$PY" "$COUNTS" readiness-lists 2>>"$LOG" || true)"
expired_count=$(get_count "$readiness_lists" expired)
recheck_count=$(get_count "$readiness_lists" recheck)
pin_check_count=$(get_count "$readiness_lists" mart_pin_check_needed)
drift_count=$(get_count "$readiness_lists" warn_readiness_label_drift)
lists_note=""
if [[ $expired_count =~ ^[0-9]+$ && $recheck_count =~ ^[0-9]+$ && $pin_check_count =~ ^[0-9]+$ && $drift_count =~ ^[0-9]+$ ]]; then
    lists_note=";expired=${expired_count};recheck=${recheck_count};mart_pin_check_needed=${pin_check_count};warn_readiness_label_drift=${drift_count}"
    log "readiness: expired=$expired_count recheck=$recheck_count mart_pin_check_needed=$pin_check_count warn_readiness_label_drift=$drift_count"
fi

# The read-only gate needs an as-of date and the run results of this build.
# This local receipt records only what the build actually used; it holds no
# secrets and is not the cloud accepted.json. CHURCHMAP_RECEIPT overrides it
# when the owner supplies a cloud receipt.
mkdir -p "$PRIVATE/dbt" 2>/dev/null || true
chmod 700 "$PRIVATE/dbt" 2>/dev/null || true
receipt="${CHURCHMAP_RECEIPT:-$PRIVATE/dbt/intake_receipt.json}"
if [[ -z ${CHURCHMAP_RECEIPT:-} ]]; then
    revision="$("$GIT_BIN" -C "$REPO" rev-parse --short HEAD 2>/dev/null || printf 'unknown')"
    printf '{"as_of_date":"%s","kind":"local-intake-build","revision":"%s","created_at":"%s"}\n' \
        "$today" "$revision" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >"$receipt"
    chmod 600 "$receipt" 2>/dev/null || true
fi

# --- 3b. upload private research inputs snapshot to R2 ---------------------
# Keeps the weekly cloud analytics job on current research data without manual
# run-id / hash updates. Only runs when R2_* credentials and R2_PRIVATE_CONFIRMED
# are configured; uploads at most once every 20 hours (judged by latest.json's
# created_at), skips unchanged blobs, and enforces a 20-minute wall-clock limit
# so a slow upload cannot hold the intake lock. Any failure or timeout is logged
# and never interrupts local publishing or leaves an incomplete pointer in R2.
step r2_inputs "uploading private research inputs to R2"
require_remote_lock "r2_inputs"
if [[ -n ${R2_ACCOUNT_ID:-} && -n ${R2_ACCESS_KEY_ID:-} \
        && -n ${R2_SECRET_ACCESS_KEY:-} && -n ${R2_BUCKET:-} \
        && ${R2_PRIVATE_CONFIRMED:-} == true ]]; then
    full_revision="$("$GIT_BIN" -C "$REPO" rev-parse HEAD 2>/dev/null || true)"
    if [[ $full_revision =~ ^[0-9a-f]{40}$ ]]; then
        mkdir -p "$PRIVATE/inputs" 2>/dev/null || true
        chmod 700 "$PRIVATE/inputs" 2>/dev/null || true
        r2_receipt="$PRIVATE/inputs/snapshot-$(date -u +%Y%m%dT%H%M%SZ)-$$.json"
        r2_min_age="${CHURCHMAP_R2_INPUTS_MIN_AGE_HOURS:-20}"
        r2_timeout="${CHURCHMAP_R2_INPUTS_TIMEOUT:-1200}"
        if [[ ! $r2_timeout =~ ^[1-9][0-9]*$ ]]; then
            r2_timeout=1200
        fi
        r2_args=(-m analytics.scripts.private_inputs publish-inputs
            --root "$REPO" --revision "$full_revision" --receipt "$r2_receipt"
            --min-age-hours "$r2_min_age")
        if [[ -n ${CHURCHMAP_REGISTRY_DIR:-} ]]; then
            r2_args+=(--registry-dir "$CHURCHMAP_REGISTRY_DIR")
        fi
        r2_rc=0
        r2_out="$(churchmap_run_timeout "$r2_timeout" "$PY" "${r2_args[@]}" 2>>"$LOG")" || r2_rc=$?
        if ((r2_rc == 0)); then
            log "r2_inputs: $r2_out"
            log_r2_upload_size "$r2_out"
        elif ((r2_rc == 124)); then
            log "r2_inputs: upload timed out after ${r2_timeout}s; continuing intake"
            log "r2_inputs: WARNING: upload size unavailable (timed out)"
        else
            log "r2_inputs: upload failed (rc=$r2_rc); continuing intake"
            log "r2_inputs: WARNING: upload size unavailable (upload failed)"
        fi
    else
        log "r2_inputs: skipped (could not resolve 40-char git revision)"
        log "r2_inputs: WARNING: upload size unavailable (skipped)"
    fi
else
    log "r2_inputs: skipped (R2_* or R2_PRIVATE_CONFIRMED not set)"
    log "r2_inputs: WARNING: upload size unavailable (skipped)"
fi

# --- 4-5. read-only publication gate, then routine sections ----------------
approved=0
written=0
publish_note=""
run_dir=""

step publish "read-only publication gate"
require_remote_lock "publish"
if [[ -z ${PUBLISH_DATABASE_URL:-} ]]; then
    log "publish: skipped (PUBLISH_DATABASE_URL is not set)"
    publish_note="publish-secret-missing"
elif [[ -z ${BACKEND_URL:-} ]]; then
    log "publish: skipped (BACKEND_URL is not set)"
    publish_note="backend-url-missing"
else
    run_dir="${CHURCHMAP_PUBLISH_RUN_DIR:-}"
    if [[ -z $run_dir ]]; then
        run_dir="$PRIVATE/publish/intake-$(date -u +%Y%m%dT%H%M%SZ)"
        log "publish: read-only dry run into $run_dir"
        if ! "$PY" -m scripts.publish_gate \
                --private-dir "$run_dir" \
                --receipt "$receipt" \
                --run-results "$REPO/analytics/dbt/target/run_results.json" >>"$LOG" 2>&1; then
            log "publish: read-only dry run failed; nothing was written"
            publish_note="dry-run-failed"
            run_dir=""
        fi
    fi
    if [[ -n $run_dir && -f $run_dir/run.json ]]; then
        expected="$("$PY" "$COUNTS" sections "$run_dir" 2>>"$LOG" || true)"
        a=$(get_count "$expected" A)
        b=$(get_count "$expected" B)
        e=$(get_count "$expected" E)
        r=$(get_count "$expected" R)
        r=${r:-0}
        r_up=$(get_count "$expected" R_upgrade)
        r_rm=$(get_count "$expected" R_remove)
        r_dn=$(get_count "$expected" R_downgrade)
        r_up=${r_up:-0}
        r_rm=${r_rm:-0}
        r_dn=${r_dn:-0}
        r_limit=200
        approve_sections="A,B,E"
        routine=$((a + b + e))
        if ((r > 0 && r_up <= r_limit && r_rm <= r_limit && r_dn <= r_limit)); then
            approve_sections="A,B,E,R"
            routine=$((routine + r))
        elif ((r > 0)); then
            log "publish: R=$r exceeds routine limit ($r_limit) by bucket (upgrade=$r_up remove=$r_rm downgrade=$r_dn); status-only rows wait for explicit --sections R approval"
        fi
        if ((routine == 0)); then
            log "publish: dry run has no $approve_sections rows; full-review rows stay for review"
            publish_note="nothing-routine"
        elif [[ ${CHURCHMAP_PUBLISH_DRY_RUN:-0} == 1 ]]; then
            log "publish: dry-run mode; nothing approved or written"
            publish_note="dry-run"
        else
            can_apply=1
            if [[ -f $run_dir/approval.json ]]; then
                log "publish: reusing the existing $approve_sections approval for this run"
            elif ! "$PY" -m scripts.publish_approved approve --run-dir "$run_dir" --sections "$approve_sections" >>"$LOG" 2>&1; then
                log "publish: approval failed (blocked run or no rows); nothing was written"
                publish_note="approval-failed"
                can_apply=0
            fi
            if ((can_apply == 1)) && ! "$PY" "$COUNTS" verify-approval "$run_dir" >>"$LOG" 2>&1; then
                log "publish: approved counts do not match the dry run; nothing was written"
                publish_note="count-mismatch"
                can_apply=0
            fi
            if ((can_apply == 1)); then
                approved=$routine
                check="$("$PY" -m scripts.publish_approved apply --run-dir "$run_dir" 2>>"$LOG" || true)"
                planned=$(printf '%s' "$check" | "$PY" -c 'import json,sys; print(json.load(sys.stdin).get("approved", -1))' 2>/dev/null || printf '%s' -1)
                to_write=$(printf '%s' "$check" | "$PY" -c 'import json,sys; print(json.load(sys.stdin).get("to_write", -1))' 2>/dev/null || printf '%s' -1)
                already=$(printf '%s' "$check" | "$PY" -c 'import json,sys; print(json.load(sys.stdin).get("already_done", -1))' 2>/dev/null || printf '%s' -1)
                if [[ $planned != "$approved" || $to_write -lt 0 || $already -lt 0 || $((to_write + already)) != "$approved" ]]; then
                    log "publish: production check does not match the approved run; nothing was written"
                    publish_note="production-changed"
                elif result="$("$PY" -m scripts.publish_approved apply --run-dir "$run_dir" --apply 2>>"$LOG")"; then
                    inserted=$(printf '%s' "$result" | "$PY" -c 'import json,sys; print(json.load(sys.stdin).get("inserted", 0))' 2>/dev/null || printf '0')
                    updated=$(printf '%s' "$result" | "$PY" -c 'import json,sys; print(json.load(sys.stdin).get("updated", 0))' 2>/dev/null || printf '0')
                    written=$((inserted + updated))
                    log "publish: approved $approve_sections=$approved, wrote $written (inserted=$inserted updated=$updated); full-review rows untouched"
                    publish_note="published"
                else
                    log "publish: apply failed; see $LOG"
                    publish_note="apply-failed"
                fi
            else
                log "publish: no apply this cycle (${publish_note:-not-ready})"
            fi
        fi
    elif [[ -z $publish_note ]]; then
        log "publish: no reviewed dry run is available; nothing was written"
        publish_note="no-dry-run"
    fi
fi

# --- 6. top up Muse's queue ----------------------------------------------
step topup "checking the open Muse queue"
require_remote_lock "topup"
if [[ -x $REPO/muse_handoff/topup_queue.sh ]]; then
    threshold="${CHURCHMAP_TOPUP_BELOW:-12}"
    if (( ${open_work:-0} < threshold )); then
        log "topup: open work ${open_work:-0} < $threshold; running topup_queue.sh"
        "$REPO/muse_handoff/topup_queue.sh" >>"$LOG" 2>&1 || log "topup: topup_queue.sh failed (rc=$?)"
    else
        log "topup: open work ${open_work:-0} >= $threshold; not needed"
    fi
else
    log "topup: muse_handoff/topup_queue.sh is not present; skipped"
fi
# The web lane has its own early warning: a low web queue should be visible in
# the counts summary note before Muse runs out of web work. Facebook packages
# do not count toward this threshold.
topup_web_note=""
web_queue_line="$("$PY" "$COUNTS" web-queue "$STATUS_CSV" 2>>"$LOG" || true)"
web_packages=$(get_count "$web_queue_line" web_packages)
web_threshold="${CHURCHMAP_WEB_QUEUE_BELOW:-40}"
if [[ $web_packages =~ ^[0-9]+$ ]]; then
    if (( web_packages < web_threshold )); then
        log "topup: WARNING: web queue ${web_packages} package(s) < $web_threshold"
        topup_web_note=";web-queue-${web_packages}-low"
    else
        log "topup: web queue ${web_packages} package(s) >= $web_threshold"
    fi
else
    log "topup: web queue count unavailable"
fi

# --- 7. push new work and status back to the Drive remote ------------------
if [[ -n $RCLONE_REMOTE ]]; then
    require_remote_lock "push"
    log "push: rclone $MIRROR -> $RCLONE_REMOTE"
    if ! "$RCLONE_DRIVE" push >>"$LOG" 2>&1; then
        log "push: rclone push failed; see $LOG"
        write_summary "push-failed" "$pulled" "$ingested" "${open_work:-0}" \
            "$approved" "$written" "rclone-push-failed"
        exit 1
    fi
fi

# --- 8. no git commit/push -------------------------------------------------
# The cycle does not commit or push: generated seeds are gitignored (the store
# holds the authoritative manifest generation), the counts summary lives in
# $SUMMARY, and main's branch protection rejects direct pushes.
final_note="${publish_note:-ok}${topup_web_note}${readiness_note}${lists_note}"
write_summary "ok" "$pulled" "$ingested" "${open_work:-0}" "$approved" "$written" "$final_note"
log "done: pulled=$pulled ingested=$ingested open=${open_work:-0} approved=$approved written=$written $final_note"
exit 0
