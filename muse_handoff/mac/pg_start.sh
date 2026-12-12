#!/usr/bin/env bash
# Start the agent-owned Postgres 16 cluster on 127.0.0.1:5433 if it is not up.
#
# Run by the launchd Postgres agent at login and by intake_cycle.sh before dbt.
# No sudo: the data directory, binaries and log all belong to agent.

set -uo pipefail

PGDATA="${CHURCHMAP_PG_DIR:-$HOME/churchmap-pg}"
PGPORT="${ANALYTICS_PGPORT:-5433}"
PGHOST="${ANALYTICS_PGHOST:-127.0.0.1}"
PG_BIN="${CHURCHMAP_PG_BIN:-}"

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

if "$PG_BIN/pg_isready" -h "$PGHOST" -p "$PGPORT" -q 2>/dev/null; then
    exit 0
fi

exec "$PG_BIN/pg_ctl" -D "$PGDATA" -l "$PGDATA/server.log" -w \
    -o "-p $PGPORT -k $PGDATA -c listen_addresses=$PGHOST" start
