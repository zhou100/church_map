#!/usr/bin/env bash
# Shared Postgres connection-target helpers for the Mac Muse intake.
#
# The always-on Mac runs the intake from launchd. From that context a TCP
# connect to loopback can stall for minutes on macOS Local Network privacy,
# even though the same probe answers instantly over SSH. The agent-owned
# cluster already listens on a Unix socket inside CHURCHMAP_PG_DIR (it is
# started with -k), so client tools should use the socket and skip TCP.
#
# This file only describes client connections. The server is unaffected: it
# still starts with -c listen_addresses=127.0.0.1, and a socket directory is
# never passed as listen_addresses.
#
# Source this file; it defines functions only:
#
#   churchmap_pg_socket <pgdata> [port]
#       Print the socket directory to use, or fail when TCP is the target.
#       CHURCHMAP_PG_SOCKET always wins. On macOS it otherwise defaults to
#       <pgdata> when that directory already holds .s.PGSQL.<port>.
#       Everywhere else (Linux/WSL) the existing TCP behaviour is unchanged.
#
#   churchmap_pg_url <socket-dir> [user] [database] [port]
#       Print the libpq/psycopg URL with host=<socket-dir>. The port matters:
#       without it libpq would look for .s.PGSQL.5432 instead of the cluster's
#       .s.PGSQL.5433.
#
#   churchmap_run_timeout <seconds> <command...>
#       Run one command with a hard wall-clock limit. A timeout exits 124 so
#       callers can log it as a skip instead of hanging the cycle.

churchmap_pg_socket() {
    local pgdata=${1:-} port=${2:-${ANALYTICS_PGPORT:-5433}}
    local os
    if [[ -n ${CHURCHMAP_PG_SOCKET:-} ]]; then
        printf '%s\n' "$CHURCHMAP_PG_SOCKET"
        return 0
    fi
    os="$(uname -s 2>/dev/null || true)"
    [[ $os == Darwin ]] || return 1
    [[ -n $pgdata && -S $pgdata/.s.PGSQL."$port" ]] || return 1
    printf '%s\n' "$pgdata"
}

# Percent-encode only the characters that would change the meaning of the
# query parameter. Slashes are legal in a URI query value and are kept as-is.
churchmap_urlencode() {
    printf '%s' "$1" | sed -e 's/%/%25/g' -e 's/ /%20/g' -e 's/#/%23/g' \
        -e 's/?/%3F/g' -e 's/&/%26/g'
}

churchmap_pg_url() {
    local socket=${1:?socket directory is required}
    local user=${2:-${ANALYTICS_PGUSER:-analytics}}
    local db=${3:-${ANALYTICS_PGDATABASE:-churchmap_analytics}}
    local port=${4:-${ANALYTICS_PGPORT:-5433}}
    printf 'postgresql://%s@/%s?host=%s&port=%s\n' \
        "$user" "$db" "$(churchmap_urlencode "$socket")" "$port"
}

churchmap_run_timeout() {
    local seconds=$1
    shift
    if command -v timeout >/dev/null 2>&1; then
        timeout -k 5 "$seconds" "$@"
        return $?
    fi
    if command -v gtimeout >/dev/null 2>&1; then
        gtimeout -k 5 "$seconds" "$@"
        return $?
    fi
    # macOS ships no timeout(1). The watchdog subshell closes stdio so it never
    # blocks command substitutions, traps TERM to stop sleep immediately, and
    # escalates TERM -> KILL if the child ignores SIGTERM.
    local pid watcher rc marker
    marker="$(mktemp "${TMPDIR:-/tmp}/churchmap-timeout.XXXXXX")"
    "$@" &
    pid=$!
    (
        spid=""
        trap '[[ -n $spid ]] && kill -TERM "$spid" 2>/dev/null; exit 0' TERM INT
        sleep "$seconds" &
        spid=$!
        wait "$spid"
        printf '1\n' >"$marker" 2>/dev/null || true
        kill -TERM "$pid" 2>/dev/null || true
        sleep 5 &
        spid=$!
        wait "$spid"
        kill -KILL "$pid" 2>/dev/null || true
    ) </dev/null >/dev/null 2>&1 &
    watcher=$!
    wait "$pid"
    rc=$?
    kill -TERM "$watcher" 2>/dev/null || true
    wait "$watcher" 2>/dev/null || true
    if [[ -s $marker ]]; then
        rm -f "$marker"
        return 124
    fi
    rm -f "$marker"
    if ((rc == 143)); then
        return 124
    fi
    return "$rc"
}
