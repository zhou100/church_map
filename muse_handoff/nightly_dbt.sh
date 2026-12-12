#!/usr/bin/env bash
# Full dbt build including the two slow full-coverage assertions that intake
# skips with --exclude tag:slow. Run nightly (or after a schema/policy change).
#
#   muse_handoff/nightly_dbt.sh
set -euo pipefail
cd "$(dirname "$0")/.."
DBT_PROFILES_DIR=analytics/dbt analytics/.venv/bin/dbt build \
    --project-dir analytics/dbt --full-refresh
