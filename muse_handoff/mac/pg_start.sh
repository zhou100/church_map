#!/usr/bin/env bash
# Start the agent-owned Postgres 16 cluster on 127.0.0.1:5433 if it is not up.
#
# Run by the launchd Postgres agent at login and by intake_cycle.sh before dbt.
# No sudo: the data directory, binaries and log all belong to agent.

set -uo pipefail

# Postgres 16 refuses to start when the locale environment is unset (it aborts
# with "postmaster became multithreaded during startup"); launchd agents have
# no LANG/LC_ALL unless the plist or this script supplies them.
if [[ $(uname -s) == Darwin ]]; then
    export LC_ALL="${LC_ALL:-en_US.UTF-8}"
    export LANG="${LANG:-en_US.UTF-8}"
fi

PGDATA="${CHURCHMAP_PG_DIR:-$HOME/churchmap-pg}"
PGPORT="${ANALYTICS_PGPORT:-5433}"
PGHOST="${ANALYTICS_PGHOST:-127.0.0.1}"
PG_START_TIMEOUT="${CHURCHMAP_PG_START_TIMEOUT:-30}"
if [[ ! $PG_START_TIMEOUT =~ ^[1-9][0-9]*$ ]]; then
    PG_START_TIMEOUT=30
fi
PG_BIN="${CHURCHMAP_PG_BIN:-}"
PG_TARGET_LIB="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/pg_target.sh"

if [[ -z $PG_BIN ]]; then
    if prefix="$(brew --prefix postgresql@16 2>/dev/null)"; then
        PG_BIN="$prefix/bin"
    fi
fi
if [[ ! -x $PG_BIN/pg_ctl ]]; then
    printf 'pg_start: Postgres 16 binaries not found; run setup_owner_brew.sh as the Homebrew owner\n' >&2
    exit 1
fi
if [[ ! -d $PGDATA ]]; then
    printf 'pg_start: data directory %s does not exist; run setup_mac_intake.sh\n' "$PGDATA" >&2
    exit 1
fi

if [[ ! -r $PG_TARGET_LIB ]]; then
    printf 'pg_start: %s is missing (update the checkout)\n' "$PG_TARGET_LIB" >&2
    exit 1
fi
# shellcheck source=SCRIPTDIR/pg_target.sh
. "$PG_TARGET_LIB"

# launchd is the reported hang: probe the Unix socket when one is configured or
# already present, with -t 3 and a watchdog so a stall cannot delay the start.
PG_SOCKET=""
if PG_SOCKET="$(churchmap_pg_socket "$PGDATA" "$PGPORT")"; then :; else PG_SOCKET=""; fi
PG_TARGET_HOST="${PG_SOCKET:-$PGHOST}"

ready_rc=0
churchmap_run_timeout 3 "$PG_BIN/pg_isready" -h "$PG_TARGET_HOST" -p "$PGPORT" \
    -t 3 -q 2>/dev/null || ready_rc=$?
if ((ready_rc == 0)); then
    exit 0
fi
if ((ready_rc == 124)); then
    printf 'pg_start: pg_isready on %s:%s timed out after 3s; starting the cluster\n' \
        "$PG_TARGET_HOST" "$PGPORT" >&2
fi

# listen_addresses stays loopback; the socket path is only ever passed to -k.
start_rc=0
churchmap_run_timeout "$PG_START_TIMEOUT" "$PG_BIN/pg_ctl" -D "$PGDATA" \
    -l "$PGDATA/server.log" -w \
    -o "-p $PGPORT -k $PGDATA -c listen_addresses=127.0.0.1" start || start_rc=$?
if ((start_rc == 124)); then
    printf 'pg_start: pg_ctl start timed out after %ss\n' "$PG_START_TIMEOUT" >&2
fi
exit "$start_rc"
