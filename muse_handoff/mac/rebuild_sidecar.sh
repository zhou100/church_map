#!/usr/bin/env bash
# Rebuild the local analytics sidecar from the Drive private store plus the repo.
#
#   muse_handoff/mac/rebuild_sidecar.sh [--from DIR] [--dry-run] [--force]
#                                      [--rebuild-seeds] [--no-build] [--no-db]
#
# A fresh Mac has an empty Postgres sidecar and no local private state. The
# private store on Google Drive (CHURCHMAP_PRIVATE_DIR) is the source of truth
# for what is not in git:
#
#   seeds/                                the five private dbt seeds + current muse_manifest.csv
#   registries/                           status.csv, received.csv, dispatch_history.jsonl, manifests/
#   124-analytics/churches-snapshot.db    sanitized Churches SQLite -> raw.churches
#   124-analytics/churches-snapshot.json  bytes/sha256/rows receipt for that file
#   124-analytics/{returns,outbox,exports}  local-only state that build_seeds reads
#
# The 14 columns in churches-snapshot.db are exactly what
# analytics/scripts/load_snapshot.py copies (no reviews, users, photos or hours).
#
# What one run does:
#   1. points CHURCHMAP_REGISTRY_DIR at the store (in place) and links the
#      store's five private seeds into analytics/dbt/seeds (no copy);
#   2. adopts the store's current muse_manifest.csv when the checkout's is older;
#   3. installs churches-snapshot.db as $REPO/holyhub.db (gitignored);
#   4. copies the returns/outbox/exports trees the store carries;
#   5. keeps the store's built private seeds for the build; --rebuild-seeds
#      regenerates them from the restored returns first;
#   6. loads raw.churches and runs dbt build --full-refresh over the cluster's
#      Unix socket (CHURCHMAP_PG_SOCKET, port 5433, never TCP).
#
# It is idempotent: a second run keeps the same seed links and snapshot and
# rebuilds the same sidecar. It never copies a Postgres dump and never prints a
# secret value. The store's built seeds are used as they are; --rebuild-seeds
# regenerates them from the restored returns first (the intake cycle does this
# whenever it ingests new returns). --no-build stages state only (no seeds,
# database or dbt); --no-db rebuilds the seeds but skips Postgres/dbt.
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
FROM=""
DRY_RUN=0
FORCE=0
BUILD=1
NO_DB=0
REBUILD_SEEDS=0

usage() {
    printf 'usage: %s [--from DIR] [--dry-run] [--force] [--rebuild-seeds] [--no-build] [--no-db]\n' "$0"
}

while (($#)); do
    case "$1" in
        --from) FROM="${2:-}"; shift 2 ;;
        --dry-run) DRY_RUN=1; shift ;;
        --force) FORCE=1; shift ;;
        --rebuild-seeds) REBUILD_SEEDS=1; shift ;;
        --no-build) BUILD=0; shift ;;
        --no-db) NO_DB=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done

say() { printf '%s\n' "$*"; }
warn() { printf 'rebuild: %s\n' "$*" >&2; }
die() { printf 'rebuild: %s\n' "$*" >&2; exit 1; }

# --- configuration, in the same order as intake_cycle.sh -------------------
# No value is printed. env.local and publish.env may be absent.
for env_file in \
    "${CHURCHMAP_INTAKE_ENV:-$HOME/.config/churchmap/intake.env}" \
    "$REPO/env.local" \
    "$HOME/.config/churchmap/publish.env"; do
    if [[ -r $env_file ]]; then
        set -a
        # shellcheck disable=SC1090  # owner-supplied config, resolved at runtime
        . "$env_file"
        set +a
    fi
done
# shellcheck disable=SC1091  # resolved from the checkout at runtime
. "$REPO/muse_handoff/private_env.sh"

# --from is the explicit private root and wins over the config/defaults.
[[ -n $FROM ]] && export CHURCHMAP_PRIVATE_DIR="$FROM"
PRIVATE="${CHURCHMAP_PRIVATE_DIR:-}"

say "rebuild: target is $REPO"
if [[ -z $PRIVATE || ! -d $PRIVATE ]]; then
    die "private store not found: ${PRIVATE:-<unset>} (set CHURCHMAP_PRIVATE_DIR in ~/.config/churchmap/intake.env or pass --from DIR)"
fi

# dbt reads analytics/dbt/seeds (a project path, not an env var), and build_seeds
# writes the tracked muse_manifest.csv / dedup_candidates.csv there. The five
# private seeds are gitignored, so they are linked from the store into that dir
# and stay in place: build_seeds writes them through the links.
DEFAULT_SEEDS="$REPO/analytics/dbt/seeds"
SEEDS="${CHURCHMAP_SEEDS_DIR:-$DEFAULT_SEEDS}"
STORE_SEEDS="$PRIVATE/seeds"
export CHURCHMAP_SEEDS_DIR="$SEEDS"
export CHURCHMAP_REGISTRY_DIR="${CHURCHMAP_REGISTRY_DIR:-$PRIVATE/registries}"
REGISTRY="$CHURCHMAP_REGISTRY_DIR"
say "rebuild: private store is $PRIVATE"
say "rebuild: private seeds are used in place from $STORE_SEEDS (linked into $DEFAULT_SEEDS)"
say "rebuild: registries are in place at $REGISTRY"

LOG="$PRIVATE/rebuild_sidecar.log"
mkdir -p "$PRIVATE" 2>/dev/null || true
say "rebuild: detailed step output goes to $LOG"

PY="$REPO/analytics/.venv/bin/python"
DBT="$REPO/analytics/.venv/bin/dbt"
PY_ANY="$PY"
if [[ ! -x $PY_ANY ]]; then
    PY_ANY="$(command -v python3 || true)"
fi

file_sha() {
    if [[ -n $PY_ANY ]]; then
        "$PY_ANY" - "$1" <<'PY'
import hashlib
import sys
h = hashlib.sha256()
with open(sys.argv[1], "rb") as fh:
    for chunk in iter(lambda: fh.read(1024 * 1024), b""):
        h.update(chunk)
print(h.hexdigest())
PY
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$1" | awk '{print $1}'
    else
        sha256sum "$1" | awk '{print $1}'
    fi
}

# --- required private seeds -------------------------------------------------
# The store holds the built private seeds. An existing Mac may already have them
# in CHURCHMAP_SEEDS_DIR; either source is fine, but one of them must have them.
SEED_SRC="$STORE_SEEDS"
if [[ ! -f $SEED_SRC/muse_results.csv && -f $SEEDS/muse_results.csv ]]; then
    SEED_SRC="$SEEDS"
fi
missing=()
for name in muse_results.csv muse_candidates.csv source_checks.csv quality_reviews.csv geocodes.csv; do
    [[ -f $SEED_SRC/$name ]] || missing+=("$name")
done
if ((${#missing[@]})); then
    die "private seeds are missing in $STORE_SEEDS and $SEEDS: ${missing[*]} (put the store's seeds/ dir there)"
fi

# --- the raw.churches snapshot ---------------------------------------------
find_snapshot() {
    local candidate
    for candidate in \
        "$PRIVATE/124-analytics/churches-snapshot.db" \
        "$PRIVATE/124-analytics/holyhub.db" \
        "$PRIVATE/snapshot/holyhub.db" \
        "$PRIVATE/holyhub.db" \
        "$REPO/holyhub.db"; do
        if [[ -f $candidate ]]; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 1
}

SNAPSHOT="$(find_snapshot || true)"
if [[ -z $SNAPSHOT ]]; then
    # Optional fallback: the private R2 store keeps the same SQLite file under a
    # content address. The Mac intake does not need R2 for a normal rebuild.
    r2_receipt="$PRIVATE/124-analytics/sqlite-receipt.json"
    if [[ -f $r2_receipt && -n ${R2_ACCOUNT_ID:-} && ${R2_PRIVATE_CONFIRMED:-} == true && -n $PY_ANY ]]; then
        r2_sha="$("$PY_ANY" -c 'import json,sys
with open(sys.argv[1], encoding="utf-8") as fh:
    print(json.load(fh).get("sha256", ""))' "$r2_receipt" 2>/dev/null || true)"
        if [[ -n $r2_sha ]]; then
            if ((DRY_RUN)); then
                say "rebuild: would restore the SQLite snapshot from R2 ($r2_sha)"
                say "rebuild: dry run complete; nothing was written"
                exit 0
            fi
            say "rebuild: restoring the SQLite snapshot from R2"
            PYTHONPATH="$REPO" "$PY_ANY" -m analytics.scripts.private_inputs restore-sqlite \
                --sha256 "$r2_sha" --destination "$REPO/holyhub.db" >>"$LOG" 2>&1 \
                || die "R2 snapshot restore failed; see $LOG"
            SNAPSHOT="$REPO/holyhub.db"
        fi
    fi
fi
if [[ -z $SNAPSHOT ]]; then
    die "no Churches snapshot found (looked for 124-analytics/churches-snapshot.db in $PRIVATE and $REPO/holyhub.db); ask the desktop to put one in the private store, or restore it from R2"
fi

verify_snapshot() {
    local db=$1 receipt="${1%.db}.json" want_sha want_bytes got_sha got_bytes
    [[ -f $receipt ]] || { warn "no receipt next to $db; using it as-is"; return 0; }
    [[ -n $PY_ANY ]] || { warn "no Python to verify $receipt; using $db as-is"; return 0; }
    want_sha="$("$PY_ANY" -c 'import json,sys
with open(sys.argv[1], encoding="utf-8") as fh:
    print(json.load(fh).get("sha256", ""))' "$receipt" 2>/dev/null || true)"
    want_bytes="$("$PY_ANY" -c 'import json,sys
with open(sys.argv[1], encoding="utf-8") as fh:
    print(json.load(fh).get("bytes", ""))' "$receipt" 2>/dev/null || true)"
    got_bytes="$(wc -c <"$db" | tr -d ' ')"
    if [[ -n $want_bytes && $want_bytes != "$got_bytes" ]]; then
        warn "snapshot size $got_bytes does not match the receipt ($want_bytes): $db"
        return 1
    fi
    got_sha="$(file_sha "$db")"
    if [[ -n $want_sha && $want_sha != "$got_sha" ]]; then
        warn "snapshot sha256 does not match the receipt: $db"
        return 1
    fi
    say "rebuild: snapshot receipt verified ($got_sha, $got_bytes bytes)"
    return 0
}

# --- install the private seeds for dbt --------------------------------------
link_private_seeds() {
    local name src dst
    for name in muse_results.csv muse_candidates.csv source_checks.csv quality_reviews.csv geocodes.csv dedup_auto.csv; do
        src="$SEED_SRC/$name"
        dst="$DEFAULT_SEEDS/$name"
        [[ -f $src ]] || continue
        [[ $src == "$dst" ]] && continue
        if [[ -L $dst && $(readlink "$dst") == "$src" ]]; then
            say "rebuild: analytics/dbt/seeds/$name already linked"
            continue
        fi
        if ((DRY_RUN)); then
            say "rebuild: would link analytics/dbt/seeds/$name -> $src"
            continue
        fi
        if [[ -L $dst ]]; then
            if ((FORCE)); then
                ln -sfn "$src" "$dst"
                say "rebuild: relinked analytics/dbt/seeds/$name"
            else
                say "rebuild: kept the existing analytics/dbt/seeds/$name link (use --force to relink)"
            fi
        elif [[ -e $dst ]]; then
            if ((FORCE)); then
                cp -p "$src" "$dst"
                say "rebuild: replaced analytics/dbt/seeds/$name"
            else
                say "rebuild: kept the existing analytics/dbt/seeds/$name (use --force to replace)"
            fi
        else
            ln -s "$src" "$dst" || die "could not link $dst"
            say "rebuild: linked analytics/dbt/seeds/$name -> $src"
        fi
    done
}

# muse_manifest.csv is tracked in git (public OSM data), so it cannot be a
# symlink into the private store. A fresh checkout carries a much older copy;
# adopt the store's current manifest when it covers more rows. build_seeds then
# regenerates it locally from the restored returns/outbox.
adopt_manifest() {
    local src="$STORE_SEEDS/muse_manifest.csv" dst="$DEFAULT_SEEDS/muse_manifest.csv"
    local src_rows dst_rows=0
    [[ -f $src ]] || return 0
    [[ $src == "$dst" ]] && return 0
    src_rows="$(wc -l <"$src" | tr -d ' ')"
    [[ -f $dst ]] && dst_rows="$(wc -l <"$dst" | tr -d ' ')"
    if ((FORCE == 0)) && ((src_rows <= dst_rows)); then
        say "rebuild: kept the existing muse_manifest.csv ($dst_rows lines; store has $src_rows)"
        return 0
    fi
    if ((DRY_RUN)); then
        say "rebuild: would adopt the store's muse_manifest.csv ($src_rows lines)"
        return 0
    fi
    cp "$src" "$dst" || die "could not install $src as $dst"
    say "rebuild: adopted the store's muse_manifest.csv ($src_rows lines)"
}

# --- optional local-only state trees ---------------------------------------
copy_state_tree() {
    local rel=$1 src="" base dst files
    for base in "$PRIVATE/124-analytics/$rel" "$PRIVATE/124-analytics/${rel##*/}" "$PRIVATE/$rel"; do
        if [[ -d $base ]]; then
            src="$base"
            break
        fi
    done
    [[ -n $src ]] || return 0
    dst="$REPO/$rel"
    files="$(find "$src" -type f ! -name '*.dump' ! -name '*.sql' | wc -l | tr -d ' ')"
    if ((DRY_RUN)); then
        say "rebuild: would copy $rel ($files files) from $src"
        return 0
    fi
    mkdir -p "$dst"
    local args=(-a --exclude '*.dump' --exclude '*.sql')
    if ((FORCE == 0)); then
        args+=(--ignore-existing)
    fi
    if command -v rsync >/dev/null 2>&1; then
        rsync "${args[@]}" "$src/" "$dst/" >>"$LOG" 2>&1 || die "rsync failed for $rel; see $LOG"
    else
        cp -R "$src/." "$dst/" 2>>"$LOG" || die "copy failed for $rel; see $LOG"
    fi
    say "rebuild: copied $rel ($files files) from the store"
}

if ! verify_snapshot "$SNAPSHOT"; then
    die "refusing to load a snapshot that does not match its receipt"
fi

link_private_seeds
adopt_manifest
for rel in muse_handoff/returns muse_handoff/outbox analytics/exports; do
    copy_state_tree "$rel"
done

# Install the snapshot only when the repo has none; --force adopts a newer one.
if ((DRY_RUN)); then
    say "rebuild: would install $SNAPSHOT as $REPO/holyhub.db"
elif [[ -f $REPO/holyhub.db ]] && cmp -s "$SNAPSHOT" "$REPO/holyhub.db"; then
    say "rebuild: kept the existing holyhub.db (same snapshot)"
elif [[ -f $REPO/holyhub.db ]] && ((FORCE == 0)); then
    say "rebuild: kept the existing holyhub.db (pass --force to adopt the store snapshot)"
else
    if cp "$SNAPSHOT" "$REPO/holyhub.db.tmp.$$" \
            && mv -f "$REPO/holyhub.db.tmp.$$" "$REPO/holyhub.db"; then
        say "rebuild: installed $SNAPSHOT as $REPO/holyhub.db"
    else
        rm -f "$REPO/holyhub.db.tmp.$$"
        die "could not install $SNAPSHOT as $REPO/holyhub.db"
    fi
fi

if ((BUILD == 0)); then
    say "rebuild: --no-build; Postgres and dbt were not run"
    if ((DRY_RUN)); then say "rebuild: dry run complete; nothing was written"; fi
    exit 0
fi

if ((DRY_RUN)); then
    say "rebuild: would load raw.churches and run dbt build --full-refresh"
    say "rebuild: dry run complete; nothing was written"
    exit 0
fi

if [[ ! -x $PY ]]; then
    die "analytics venv is missing; run muse_handoff/mac/setup_mac_intake.sh first"
fi
if ((NO_DB == 0)) && [[ ! -x $DBT ]]; then
    die "analytics venv is missing; run muse_handoff/mac/setup_mac_intake.sh first"
fi

# --- optionally rebuild the private seeds ----------------------------------
# Writing the store's seeds is a shared-state write: take the same lock as
# the intake cycles, and skip the seed step (keeping the store's seeds) when
# another host is inside a cycle.
if ((REBUILD_SEEDS)); then
    have_inputs=0
    compgen -G "$REPO/muse_handoff/returns/*.csv" >/dev/null 2>&1 && have_inputs=1
    compgen -G "$REPO/muse_handoff/outbox/WP-*/manifest.csv" >/dev/null 2>&1 && have_inputs=1
    if ((have_inputs)); then
        lock_lib="$REPO/muse_handoff/intake_lock.sh"
        if [[ -r $lock_lib ]]; then
            # shellcheck disable=SC1090,SC1091  # resolved from the checkout at runtime
            . "$lock_lib"
        fi
        if declare -F intake_lock_acquire >/dev/null 2>&1 \
                && intake_lock_acquire "$CHURCHMAP_DRIVE/.churchmap-intake.lock"; then
            trap intake_lock_release EXIT
            say "rebuild: rebuilding the private seeds from the local returns"
            CHURCHMAP_SEEDS_DIR="$SEEDS" CHURCHMAP_REGISTRY_DIR="$REGISTRY" \
                "$PY" "$REPO/analytics/scripts/build_seeds.py" >>"$LOG" 2>&1 \
                || die "build_seeds.py failed; see $LOG"
            intake_lock_release
            trap - EXIT
            say "rebuild: seeds rebuilt in place"
        else
            say "rebuild: shared intake lock is held; keeping the store's seeds this run"
        fi
    else
        say "rebuild: no local returns/outbox yet; keeping the store's seeds"
    fi
else
    say "rebuild: using the store's built private seeds (pass --rebuild-seeds to regenerate them from the restored returns)"
fi

if ((NO_DB)); then
    say "rebuild: --no-db; Postgres and dbt were not run"
    exit 0
fi

# --- Postgres over the Unix socket, load raw.churches, dbt build -----------
PGDATA="${CHURCHMAP_PG_DIR:-$HOME/churchmap-pg}"
PGPORT="${ANALYTICS_PGPORT:-5433}"
PGHOST="${ANALYTICS_PGHOST:-127.0.0.1}"
PG_BIN="${CHURCHMAP_PG_BIN:-}"
if [[ -z $PG_BIN ]]; then
    prefix="$(brew --prefix postgresql@16 2>/dev/null || true)"
    [[ -n $prefix ]] && PG_BIN="$prefix/bin"
fi

PG_TARGET_LIB="$REPO/muse_handoff/mac/pg_target.sh"
[[ -r $PG_TARGET_LIB ]] || die "$PG_TARGET_LIB is missing (update the checkout)"
# shellcheck source=muse_handoff/mac/pg_target.sh
. "$PG_TARGET_LIB"

if [[ -x $REPO/muse_handoff/mac/pg_start.sh ]]; then
    "$REPO/muse_handoff/mac/pg_start.sh" >>"$LOG" 2>&1 \
        || die "Postgres did not start; see $LOG and $PGDATA/server.log"
fi

PG_SOCKET=""
resolve_pg_socket() {
    if PG_SOCKET="$(churchmap_pg_socket "$PGDATA" "$PGPORT")"; then
        return 0
    fi
    PG_SOCKET=""
    return 1
}
pg_ready() {
    local host=${PG_SOCKET:-$PGHOST}
    [[ -n $PG_BIN && -x $PG_BIN/pg_isready ]] || return 1
    churchmap_run_timeout 3 "$PG_BIN/pg_isready" -h "$host" -p "$PGPORT" -t 3 -q 2>/dev/null
}

resolve_pg_socket
deadline=$((SECONDS + 30))
while ((SECONDS < deadline)); do
    pg_ready && break
    resolve_pg_socket
    sleep 1
done
if ! pg_ready; then
    die "Postgres is not ready on ${PG_SOCKET:-$PGHOST}:$PGPORT (run muse_handoff/mac/setup_mac_intake.sh)"
fi
if [[ -n $PG_SOCKET ]]; then
    say "rebuild: using the Unix socket $PG_SOCKET on port $PGPORT"
    ANALYTICS_DATABASE_URL="$(churchmap_pg_url "$PG_SOCKET" \
        "${ANALYTICS_PGUSER:-analytics}" "${ANALYTICS_PGDATABASE:-churchmap_analytics}" "$PGPORT")"
else
    say "rebuild: no Unix socket; using TCP $PGHOST:$PGPORT"
    ANALYTICS_DATABASE_URL="${ANALYTICS_DATABASE_URL:-postgresql://${ANALYTICS_PGUSER:-analytics}@$PGHOST:$PGPORT/${ANALYTICS_PGDATABASE:-churchmap_analytics}}"
fi
export ANALYTICS_DATABASE_URL

say "rebuild: loading raw.churches from $(basename "$REPO/holyhub.db")"
churchmap_run_timeout 600 "$PY" "$REPO/analytics/scripts/load_snapshot.py" \
    --sqlite "$REPO/holyhub.db" >>"$LOG" 2>&1 \
    || die "load_snapshot.py failed; see $LOG"

today="$(TZ=America/Los_Angeles date +%F)"
say "rebuild: dbt build --full-refresh (as_of_date=$today)"
dbt_build() {
    if [[ -n $PG_SOCKET ]]; then
        ANALYTICS_PGHOST="$PG_SOCKET" DBT_PROFILES_DIR="$REPO/analytics/dbt" \
            "$DBT" build --project-dir "$REPO/analytics/dbt" --full-refresh --quiet \
            --vars "{as_of_date: '$today'}"
    else
        DBT_PROFILES_DIR="$REPO/analytics/dbt" \
            "$DBT" build --project-dir "$REPO/analytics/dbt" --full-refresh --quiet \
            --vars "{as_of_date: '$today'}"
    fi
}
dbt_build >>"$LOG" 2>&1 || die "dbt build failed; see $LOG"
say "rebuild: sidecar ready; next run $REPO/muse_handoff/intake_cycle.sh"
