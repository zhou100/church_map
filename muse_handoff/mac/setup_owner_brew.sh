#!/usr/bin/env bash
# Owner-only step: install the Postgres 16 binaries the Mac intake uses.
#
# Run once as the Homebrew owner (yujunzhou), not as agent:
#
#   bash /Users/agent/churchmap-intake/muse_handoff/mac/setup_owner_brew.sh
#
# This script only installs formula postgresql@16, idempotently, and prints the
# binary directory. It writes no data directory and no service definition; those
# belong to agent and are created by setup_mac_intake.sh. No sudo is used.

set -euo pipefail

if ! command -v brew >/dev/null 2>&1; then
    printf 'Homebrew is not on PATH. Run this as the Homebrew owner (yujunzhou).\n' >&2
    exit 1
fi

if brew list --versions postgresql@16 >/dev/null 2>&1; then
    printf 'postgresql@16 is already installed\n'
else
    printf 'Installing postgresql@16 (formula only, no service)\n'
    brew install postgresql@16
fi

prefix="$(brew --prefix postgresql@16)"
if [[ ! -x $prefix/bin/postgres ]]; then
    printf 'postgresql@16 installed but %s/bin/postgres is missing\n' "$prefix" >&2
    exit 1
fi

"$prefix/bin/postgres" --version
printf 'PG_BIN=%s/bin\n' "$prefix"
