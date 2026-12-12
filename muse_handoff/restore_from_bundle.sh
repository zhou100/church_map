#!/usr/bin/env bash
# Restore the private Muse state that the desktop worker leaves in Google Drive.
#
#   muse_handoff/restore_from_bundle.sh [--from DIR|TARBALL] [--dry-run] [--force] [--no-build]
#
# The bundle is expected at "My Drive/churchmap-private/" (the coordinator's
# location) or "My Drive/churchmap-private-migration/" (the original handoff
# name), next to CHURCHMAP_DRIVE. This script understands the old checkout-bundle
# layout; for the current private store (seeds/, registries/, 124-analytics/) it
# delegates to muse_handoff/mac/rebuild_sidecar.sh. Only these gitignored state
# roots are copied from an old bundle:
#
#   muse_handoff/outbox/      package definitions and status.csv
#   muse_handoff/returns/     received files, recheck history, receive stamps
#   analytics/dbt/seeds/      private Muse-derived seeds
#   analytics/exports/        geocode ledger/history and Census receipts
#   holyhub.db                local SQLite directory snapshot (if bundled)
#
# It never copies a Postgres dump (*.dump, *.sql), and never copies env files or
# secrets. Postgres itself is rebuilt from the repo and these inputs:
#   load_snapshot.py  -> raw.churches
#   build_seeds.py    -> private dbt seeds
#   dbt build         -> seeds + models + tests
#
# Copying is additive by default, so a resumed restore does not overwrite files
# already present. Use --force to replace them. A missing bundle is a no-op.

set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DRIVE="${CHURCHMAP_DRIVE:-}"
BUNDLE="${CHURCHMAP_BUNDLE_DIR:-}"
PRIVATE="${CHURCHMAP_PRIVATE_DIR:-$HOME/churchmap-private}"
PY="$REPO/analytics/.venv/bin/python"
DBT="$REPO/analytics/.venv/bin/dbt"
DRY_RUN=0
FORCE=0
BUILD=1

usage() {
    printf 'usage: %s [--from DIR|TARBALL] [--dry-run] [--force] [--no-build]\n' "$0"
}

while (($#)); do
    case "$1" in
        --from) BUNDLE="${2:-}"; shift 2 ;;
        --dry-run) DRY_RUN=1; shift ;;
        --force) FORCE=1; shift ;;
        --no-build) BUILD=0; shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done

say() { printf '%s\n' "$*"; }
log_file="$PRIVATE/restore.log"
mkdir -p "$PRIVATE" 2>/dev/null || true

if [[ -z $BUNDLE ]]; then
    if [[ -n $DRIVE ]]; then
        parent="$(dirname "$DRIVE")"
        for candidate in "$parent/churchmap-private" "$parent/churchmap-private-migration"; do
            [[ -e $candidate ]] && BUNDLE="$candidate" && break
        done
    fi
fi

if [[ -z $BUNDLE || ! -e $BUNDLE ]]; then
    say "restore: no bundle found (looked for My Drive/churchmap-private and churchmap-private-migration)"
    say "restore: nothing to do; the script is ready for the owner to run later"
    exit 0
fi

tmp=""
cleanup() { [[ -n $tmp && -d $tmp ]] && rm -rf "$tmp"; }
trap cleanup EXIT

if [[ -f $BUNDLE && $BUNDLE == *.tar.gz ]]; then
    tmp="$(mktemp -d "${TMPDIR:-/tmp}/churchmap-restore.XXXXXX")"
    tar -xzf "$BUNDLE" -C "$tmp" || { say "restore: could not extract $BUNDLE"; exit 1; }
    BUNDLE="$tmp"
fi
if [[ ! -d $BUNDLE ]]; then
    say "restore: bundle is not a directory or .tar.gz: $BUNDLE"
    exit 1
fi

# 2026-12 private store layout (seeds/, registries/, 124-analytics/,
# muse-pools-*) is not a checkout bundle. The Mac rebuild script knows that
# layout; delegate instead of failing with "no church_map state found".
if [[ -d $BUNDLE/seeds && -d $BUNDLE/registries ]]; then
    say "restore: $BUNDLE is the Drive private store; using muse_handoff/mac/rebuild_sidecar.sh"
    delegate=(--from "$BUNDLE")
    ((DRY_RUN)) && delegate+=(--dry-run)
    ((FORCE)) && delegate+=(--force)
    ((BUILD == 0)) && delegate+=(--no-build)
    exec "$REPO/muse_handoff/mac/rebuild_sidecar.sh" "${delegate[@]}"
fi

# The bundle may be the checkout itself, or wrap it in one folder.
ROOT=""
for candidate in "$BUNDLE" "$BUNDLE/church_map" "$BUNDLE/holyhub" "$BUNDLE/churchmap-intake"; do
    if [[ -d $candidate/muse_handoff || -d $candidate/analytics/dbt ]]; then
        ROOT="$candidate"
        break
    fi
done
if [[ -z $ROOT ]]; then
    for candidate in "$BUNDLE"/*/; do
        candidate="${candidate%/}"
        if [[ -d $candidate/muse_handoff || -d $candidate/analytics/dbt ]]; then
            ROOT="$candidate"
            break
        fi
    done
fi
if [[ -z $ROOT ]]; then
    say "restore: no church_map state found under $BUNDLE"
    exit 1
fi

say "restore: bundle root is a church_map checkout"
say "restore: target is $REPO"

copy_tree() {
    local rel=$1 src="$ROOT/$1" dst="$REPO/$1"
    if [[ ! -d $src && $rel == "analytics/dbt/seeds" && -d $ROOT/seeds ]]; then
        src="$ROOT/seeds"
    fi
    if [[ ! -d $src ]]; then
        return 0
    fi
    local files
    files="$(find "$src" -type f ! -name '*.dump' ! -name '*.sql' ! -name '*.db' ! -name '*.sqlite*' | wc -l | tr -d ' ')"
    if ((DRY_RUN)); then
        say "restore: would copy $rel ($files files)"
        return 0
    fi
    mkdir -p "$dst"
    local args=(-a --exclude '*.dump' --exclude '*.sql' --exclude '*.db' --exclude '*.sqlite*')
    if ((FORCE == 0)); then
        args+=(--ignore-existing)
    fi
    if command -v rsync >/dev/null 2>&1; then
        rsync "${args[@]}" "$src/" "$dst/" >>"$log_file" 2>&1 || {
            say "restore: rsync failed for $rel"
            return 1
        }
    else
        cp -R "$src/." "$dst/" 2>>"$log_file" || {
            say "restore: copy failed for $rel"
            return 1
        }
    fi
    say "restore: copied $rel ($files files)"
}

failed=0
for rel in muse_handoff/outbox muse_handoff/returns analytics/dbt/seeds analytics/exports; do
    copy_tree "$rel" || failed=1
done

# The local SQLite directory snapshot is a research input, not a Postgres dump:
# load_snapshot.py copies it read-only into raw.churches. A *.dump/*.sql
# Postgres dump in the bundle is deliberately ignored.
if [[ -f $ROOT/holyhub.db ]]; then
    if ((DRY_RUN)); then
        say "restore: would copy holyhub.db (SQLite directory snapshot)"
    elif ((FORCE)) || [[ ! -f $REPO/holyhub.db ]]; then
        cp "$ROOT/holyhub.db" "$REPO/holyhub.db" || failed=1
        say "restore: copied holyhub.db (SQLite directory snapshot)"
    else
        say "restore: kept existing holyhub.db"
    fi
fi
if find "$ROOT" -maxdepth 3 -type f \( -name '*.dump' -o -name '*.sql' \) | grep -q .; then
    say "restore: ignored Postgres dump/SQL files in the bundle; Postgres is rebuilt with dbt"
fi

if ((failed)); then
    say "restore: one or more state roots failed to copy; see $log_file"
    exit 1
fi
if ((DRY_RUN)); then
    say "restore: dry run complete; nothing was written"
    exit 0
fi

# --- rebuild the local sidecar --------------------------------------------
if ((BUILD == 0)); then
    say "restore: --no-build; Postgres was not rebuilt"
    exit 0
fi
if [[ ! -x $PY || ! -x $DBT ]]; then
    say "restore: analytics venv is missing; run setup_mac_intake.sh, then re-run with build"
    exit 0
fi

if [[ -x $REPO/muse_handoff/mac/pg_start.sh ]]; then
    "$REPO/muse_handoff/mac/pg_start.sh" >>"$log_file" 2>&1 || {
        say "restore: Postgres did not start; see $log_file"
        exit 1
    }
fi

if [[ -f $REPO/holyhub.db ]]; then
    say "restore: loading raw.churches from holyhub.db"
    "$PY" "$REPO/analytics/scripts/load_snapshot.py" --sqlite "$REPO/holyhub.db" >>"$log_file" 2>&1 || {
        say "restore: load_snapshot.py failed; see $log_file"
        exit 1
    }
else
    say "restore: no holyhub.db; raw.churches must already exist in the sidecar"
fi

if [[ -f $REPO/analytics/scripts/build_seeds.py ]]; then
    say "restore: rebuilding private seeds"
    "$PY" "$REPO/analytics/scripts/build_seeds.py" >>"$log_file" 2>&1 || {
        say "restore: build_seeds.py failed; see $log_file"
        exit 1
    }
fi

today="$(TZ=America/Los_Angeles date +%F)"
say "restore: dbt build --full-refresh (seeds included; as_of_date=$today)"
if DBT_PROFILES_DIR="$REPO/analytics/dbt" "$DBT" build \
        --project-dir "$REPO/analytics/dbt" --full-refresh --quiet \
        --vars "{as_of_date: '$today'}" >>"$log_file" 2>&1; then
    say "restore: dbt build completed; run intake_cycle.sh next"
else
    say "restore: dbt build failed; see $log_file"
    exit 1
fi
