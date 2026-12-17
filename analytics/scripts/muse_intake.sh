#!/usr/bin/env bash
# Ingest Muse return files: validate -> re-check sources -> rebuild seeds ->
# probe name-only websites (optional) -> rebuild seeds -> dbt build.
#
#   analytics/scripts/muse_intake.sh results_C.csv new_candidates_C.csv [--received-at 2026-10-21T18:00:00Z]
#
# File names are looked up in muse_handoff/returns/ unless a path is given. Stops on
# validator errors: those go back to Muse, not into the seeds.
set -euo pipefail
cd "$(dirname "$0")/../.."

received=()
files=()
while (($#)); do
    case "$1" in
        --received-at) received=(--received-at "$2"); shift 2 ;;
        *) f="$1"; [[ -f "$f" ]] || f="muse_handoff/returns/$1"; files+=("$f"); shift ;;
    esac
done
((${#files[@]})) || { echo "usage: $0 <return file>... [--received-at UTC]"; exit 2; }

echo "== 1/6 validate"
for f in "${files[@]}"; do
    name=$(basename "$f" .csv)
    case "$name" in
        results_E)                 args=(ALL "$f" - --redo) ;;
        results_[A-Z])             b=${name#results_}; args=("${b}_main" "$f" - --manifest "muse_handoff/batch_${b}_manifest.csv") ;;
        new_candidates_*)          args=(ALL - "$f") ;;
        *)                         echo "  skip: don't know how to validate $f"; continue ;;
    esac
    echo "-- $f"
    python3 -I muse_handoff/validate_returns.py "${args[@]}" "${received[@]}" | grep -E "^ERROR|errors," || true
    python3 -I muse_handoff/validate_returns.py "${args[@]}" "${received[@]}" >/dev/null \
        || { echo "Validator errors in $f: send them back to Muse before ingesting."; exit 1; }
done

echo "== 2/6 re-check cited sources (network, polite; takes a few minutes)"
analytics/.venv/bin/python analytics/scripts/recheck_sources.py "${files[@]}"

echo "== 3/6 rebuild seeds"
python3 analytics/scripts/build_seeds.py

echo "== 4/6 probe name-only websites (optional, time-limited; never stops intake)"
PROBE_TIMEOUT_S="${CHURCHMAP_WEBSITE_PROBE_TIMEOUT:-600}"
if [[ ! $PROBE_TIMEOUT_S =~ ^[1-9][0-9]*$ ]]; then
    PROBE_TIMEOUT_S=600
fi
probe_rc=0
probe_margin=$(( PROBE_TIMEOUT_S / 10 ))
if (( probe_margin > 60 )); then probe_margin=60; fi
if (( probe_margin < 1 )); then probe_margin=1; fi
probe_budget=$(( PROBE_TIMEOUT_S - probe_margin ))
if (( probe_budget < 1 )); then probe_budget=1; fi
analytics/.venv/bin/python analytics/scripts/probe_websites.py \
    --time-budget-seconds "$probe_budget" &
probe_pid=$!
probe_seconds=0
while kill -0 "$probe_pid" 2>/dev/null && (( probe_seconds < PROBE_TIMEOUT_S )); do
    sleep 5
    probe_seconds=$((probe_seconds + 5))
done
if kill -0 "$probe_pid" 2>/dev/null; then
    kill "$probe_pid" 2>/dev/null || true
    wait "$probe_pid" 2>/dev/null || probe_rc=$?
    echo "  website probe exceeded ${PROBE_TIMEOUT_S}s; continuing with existing verifications"
else
    wait "$probe_pid" || probe_rc=$?
    if (( probe_rc != 0 )); then
        echo "  website probe failed (rc=${probe_rc}); continuing with existing verifications"
    fi
fi

echo "== 5/6 rebuild seeds with website probes"
python3 analytics/scripts/build_seeds.py

echo "== 6/6 dbt build"
pg_isready -h localhost -p 5433 -q || /usr/lib/postgresql/14/bin/pg_ctl -D analytics/.pgdata \
    -o "-p 5433 -k $PWD/analytics/.pgdata -c listen_addresses=localhost" -l analytics/.pgdata/server.log start
until pg_isready -h localhost -p 5433 -q; do :; done
DBT_PROFILES_DIR=analytics/dbt analytics/.venv/bin/dbt build --project-dir analytics/dbt --full-refresh | grep -E "ERROR|FAIL|Done\."
