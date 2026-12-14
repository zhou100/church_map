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
#   seeds/                                the five private dbt seeds + muse_manifest.csv,
#                                         under .generations/<id>/ named by .current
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
#   2. pins one store seed generation and adopts its muse_manifest.csv;
#   3. verifies a staged copy of churches-snapshot.db against its receipt, then
#      installs it as $REPO/holyhub.db (gitignored) without losing the last good one;
#   4. copies the returns/outbox/exports trees the store carries;
#   5. keeps the store's built private seeds for the build; --rebuild-seeds
#      regenerates them from the restored returns first;
#   6. loads raw.churches and runs dbt build --full-refresh over the cluster's
#      Unix socket (CHURCHMAP_PG_SOCKET, port 5433, never TCP).
#
# Steps 2-4 read from the Google Drive File Provider when
# CHURCHMAP_PRIVATE_DIR is under ~/Library/CloudStorage/. That mount returns
# EINTR ("Interrupted system call") on an occasional stat/readdir/read while it
# hydrates a placeholder, so every copy is retried per file (see copy_one) and
# each step and the final result are appended to $PRIVATE/rebuild_sidecar.log.
# CHURCHMAP_COPY_ATTEMPTS (default 6) and CHURCHMAP_COPY_RETRY_DELAY (default 2
# seconds) tune the retries.
#
# It is idempotent: a second run keeps the same seed links and snapshot and
# rebuilds the same sidecar. It never copies a Postgres dump and never prints a
# secret value. The store's built seeds are used as they are; --rebuild-seeds
# regenerates them from the restored returns first (the intake cycle does this
# whenever it ingests new returns). --no-build stages state only (no seeds,
# database or dbt); --no-db rebuilds the seeds but skips Postgres/dbt.
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ARGS=("$@")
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
        --from)
            if (($# < 2)) || [[ -z $2 ]]; then
                printf 'rebuild: --from is missing its directory path\n' >&2
                usage >&2
                exit 2
            fi
            FROM=$2
            shift 2
            ;;
        --dry-run) DRY_RUN=1; shift ;;
        --force) FORCE=1; shift ;;
        --rebuild-seeds) REBUILD_SEEDS=1; shift ;;
        --no-build) BUILD=0; shift ;;
        --no-db) NO_DB=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done

# LOG is set below once the private store is known. Until then log_line is a
# no-op; every say/warn/die after that is mirrored into rebuild_sidecar.log so
# the owner can see the steps, not just the last stderr line.
LOG=""
log_line() {
    [[ -n $LOG ]] || return 0
    printf '%s %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*" >>"$LOG" 2>/dev/null || true
}
log_result() { log_line "result: $*"; }
say() { printf '%s\n' "$*"; log_line "$*"; }
warn() { printf 'rebuild: %s\n' "$*" >&2; log_line "warn: $*"; }
die() { printf 'rebuild: %s\n' "$*" >&2; log_line "result: failed: $*"; exit 1; }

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
# shellcheck source=SCRIPTDIR/../private_env.sh
. "$REPO/muse_handoff/private_env.sh"

# --from is the explicit private root and wins over the config/defaults.
[[ -n $FROM ]] && export CHURCHMAP_PRIVATE_DIR="$FROM"
PRIVATE="${CHURCHMAP_PRIVATE_DIR:-}"

say "rebuild: target is $REPO"
if [[ -z $PRIVATE || ! -d $PRIVATE ]]; then
    die "private store not found: ${PRIVATE:-<unset>} (set CHURCHMAP_PRIVATE_DIR in ~/.config/churchmap/intake.env or pass --from DIR)"
fi
# Make a relative --from path absolute: seed links are installed in
# analytics/dbt/seeds, so a relative target would resolve from there and break.
store_path="$PRIVATE"
PRIVATE="$(cd "$PRIVATE" && pwd)" || die "could not resolve the private store path: $store_path"
export CHURCHMAP_PRIVATE_DIR="$PRIVATE"

LOG="$PRIVATE/rebuild_sidecar.log"
mkdir -p "$PRIVATE" 2>/dev/null || true
log_line "=== rebuild started: target=$REPO store=$PRIVATE argv=${ARGS[*]:-} ==="
say "rebuild: detailed step output goes to $LOG"

# One rebuild consumes one generation of the shared private store. Take the
# same lock as every intake writer before reading seeds, snapshot, manifest or
# state trees, and hold it through the seed rebuild and dbt build below.
# shellcheck source=SCRIPTDIR/../intake_lock.sh
. "$REPO/muse_handoff/intake_lock.sh"
LOCK_FILE="$CHURCHMAP_DRIVE/.churchmap-intake.lock"
if ! intake_lock_acquire "$LOCK_FILE"; then
    if ((REBUILD_SEEDS)); then
        say "rebuild: shared intake lock is held; keeping the store's seeds this run"
    else
        say "rebuild: shared intake lock is held; skipping the rebuild to keep one input generation"
    fi
    log_result "ok (shared intake lock held)"
    exit 0
fi
trap intake_lock_release EXIT
say "rebuild: holding the shared intake lock $LOCK_FILE"

# dbt reads analytics/dbt/seeds (a project path, not an env var), and build_seeds
# writes the tracked muse_manifest.csv / dedup_candidates.csv there. The five
# private seeds are gitignored, so they are linked from the store into that dir
# and stay in place: build_seeds publishes a new generation and relinks them.
DEFAULT_SEEDS="$REPO/analytics/dbt/seeds"
SEEDS="${CHURCHMAP_SEEDS_DIR:-$DEFAULT_SEEDS}"
STORE_SEEDS="$PRIVATE/seeds"
export CHURCHMAP_SEEDS_DIR="$SEEDS"
export CHURCHMAP_REGISTRY_DIR="${CHURCHMAP_REGISTRY_DIR:-$PRIVATE/registries}"
REGISTRY="$CHURCHMAP_REGISTRY_DIR"
say "rebuild: private store is $PRIVATE"
say "rebuild: private seeds are used in place from $STORE_SEEDS (linked into $DEFAULT_SEEDS)"
say "rebuild: registries are in place at $REGISTRY"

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

# --- robust copies out of a Google Drive File Provider ----------------------
# A folder under ~/Library/CloudStorage/GoogleDrive-*/ is a File Provider mount,
# not a local disk. While it hydrates a placeholder an occasional stat, readdir
# or read fails with EINTR, and a file can stay unread for a few seconds. The
# stock /usr/bin/rsync (openrsync) aborts the whole transfer on the first such
# error, and its -a finish (temp file plus utimensat) then prints a second,
# misleading error. So the state trees are copied one file at a time:
#   * the source is only ever read, never written;
#   * a local destination is staged as .churchmap-copy.* and renamed, so an
#     interrupted copy cannot leave a truncated file in the tree;
#   * a destination inside a Drive path is written in place, with no temp file
#     and no mtime from the source (utimensat there can fail on its own);
#   * every attempt is logged, and an existing file is kept only when its size
#     and SHA-256 match the store copy; a staged copy is hash-verified before
#     rename, so a resumed run repairs a partial or corrupted copy.
COPY_ATTEMPTS="${CHURCHMAP_COPY_ATTEMPTS:-6}"
COPY_RETRY_DELAY="${CHURCHMAP_COPY_RETRY_DELAY:-2}"
[[ $COPY_ATTEMPTS =~ ^[1-9][0-9]*$ ]] || COPY_ATTEMPTS=6
[[ $COPY_RETRY_DELAY =~ ^[0-9]+$ ]] || COPY_RETRY_DELAY=2

retry_sleep() {
    local secs=$1
    if ((secs > 0)); then
        sleep "$secs"
    fi
}

is_drive_path() {
    case "$1" in
        */Library/CloudStorage/GoogleDrive-*) return 0 ;;
        */Volumes/GoogleDrive*) return 0 ;;
        */My\ Drive/*) return 0 ;;
    esac
    return 1
}

file_size() {
    if [[ ${OSTYPE:-} == darwin* ]]; then
        stat -f %z "$1" 2>/dev/null
    else
        stat -c %s "$1" 2>/dev/null
    fi
}

# copy_one SRC DST LABEL [MODE] [EXPECTED_SHA]: copy one regular file, retrying
# transient File Provider errors, then optionally chmod it. When EXPECTED_SHA is
# given, a local staged copy is hashed before rename and a content mismatch
# rejects the copy instead of replacing a good destination. Returns non-zero
# after COPY_ATTEMPTS failed attempts.
copy_one() {
    local src=$1 dst=$2 label=$3 mode=${4:-} expected_sha=${5:-} attempt tmp dir delay got_sha
    dir="$(dirname "$dst")"
    mkdir -p "$dir" 2>>"$LOG" || { warn "could not create $dir for $label"; return 1; }
    for ((attempt = 1; attempt <= COPY_ATTEMPTS; attempt++)); do
        if is_drive_path "$dst"; then
            if cp -f "$src" "$dst" 2>>"$LOG"; then
                if [[ -n $expected_sha ]]; then
                    got_sha="$(file_sha "$dst" 2>>"$LOG" || true)"
                    if [[ -z $got_sha || $got_sha != "$expected_sha" ]]; then
                        warn "copied $label does not match the source sha256 (${got_sha:-unknown} vs $expected_sha)"
                        return 1
                    fi
                fi
                [[ -z $mode ]] || chmod "$mode" "$dst" 2>/dev/null || true
                return 0
            fi
        else
            tmp="$dir/.churchmap-copy.$$.$RANDOM"
            if cp -f "$src" "$tmp" 2>>"$LOG"; then
                if [[ -n $expected_sha ]]; then
                    got_sha="$(file_sha "$tmp" 2>>"$LOG" || true)"
                    if [[ -z $got_sha || $got_sha != "$expected_sha" ]]; then
                        warn "staged copy of $label does not match the source sha256 (${got_sha:-unknown} vs $expected_sha); keeping the previous file"
                        rm -f "$tmp" 2>/dev/null || true
                        return 1
                    fi
                fi
                if mv -f "$tmp" "$dst" 2>>"$LOG"; then
                    [[ -z $mode ]] || chmod "$mode" "$dst" 2>/dev/null || true
                    return 0
                fi
            fi
            rm -f "$tmp" 2>/dev/null || true
        fi
        if ((attempt < COPY_ATTEMPTS)); then
            delay=$((COPY_RETRY_DELAY * attempt))
            warn "copying $label failed (attempt $attempt/$COPY_ATTEMPTS); retrying in ${delay}s"
            retry_sleep "$delay"
        fi
    done
    return 1
}

count_nul() {
    tr -dc '\000' <"$1" | wc -c | tr -d ' '
}

# list_tree_files SRC LIST LABEL: write the tree's regular files (NUL
# separated, no dumps) to LIST, retrying a walk interrupted by the File
# Provider.
list_tree_files() {
    local src=$1 list=$2 label=$3 attempt delay
    for ((attempt = 1; attempt <= COPY_ATTEMPTS; attempt++)); do
        if find "$src" -type f ! -name '*.dump' ! -name '*.sql' -print0 \
                >"$list" 2>>"$LOG"; then
            return 0
        fi
        if ((attempt < COPY_ATTEMPTS)); then
            delay=$((COPY_RETRY_DELAY * attempt))
            warn "listing the $label tree failed (attempt $attempt/$COPY_ATTEMPTS); retrying in ${delay}s"
            retry_sleep "$delay"
        fi
    done
    return 1
}

# --- the store generation, pinned for this run ------------------------------
# build_seeds publishes the store's private seeds and muse_manifest.csv in an
# immutable generation directory and writes the small regular .current file
# naming it last (the store has no symlinks: Google Drive does not sync them
# reliably). Read .current once and pin that directory: every seed link and the
# manifest come from one generation even if a new one is published while this
# run reads. A legacy flat store with no .current still works as before.
resolve_store_base() {
    STORE_ROOT="$STORE_SEEDS"
    [[ -d $STORE_SEEDS ]] && STORE_ROOT="$(cd "$STORE_SEEDS" && pwd -P)"
    STORE_BASE="$STORE_SEEDS"
    if [[ -L $STORE_SEEDS/.current || -e $STORE_SEEDS/.current ]]; then
        [[ -n $PY_ANY ]] \
            || die "cannot read the store's generation pointer $STORE_SEEDS/.current without Python; refusing to read mixed seeds"
        if ! STORE_BASE="$("$PY_ANY" - "$STORE_SEEDS" <<'PY'
import sys
from pathlib import Path

store = Path(sys.argv[1])
current = store / ".current"
if current.is_symlink():
    generation = current.resolve()
    if not generation.is_dir():
        print(f"store generation pointer {current} does not resolve to a directory", file=sys.stderr)
        raise SystemExit(1)
    print(generation)
    raise SystemExit(0)
try:
    name = current.read_text(encoding="utf-8").strip()
except OSError as exc:
    print(f"cannot read store generation pointer {current}: {exc}", file=sys.stderr)
    raise SystemExit(1)
if not name or "/" in name or "\\" in name or name in (".", ".."):
    print(f"invalid store generation pointer {current}: {name!r}", file=sys.stderr)
    raise SystemExit(1)
generation = store / ".generations" / name
if not generation.is_dir():
    print(f"store generation {name!r} named by {current} is missing", file=sys.stderr)
    raise SystemExit(1)
print(generation.resolve())
PY
)"; then
            die "the store's generation pointer $STORE_SEEDS/.current is unreadable or points at a missing generation; refusing to read mixed seeds"
        fi
    fi
    SEED_SRC="$STORE_BASE"
    if [[ ! -f $SEED_SRC/muse_results.csv && -f $SEEDS/muse_results.csv ]]; then
        SEED_SRC="$SEEDS"
    fi
    USING_STORE=0
    [[ $SEED_SRC == "$STORE_BASE" ]] && USING_STORE=1
}

# A store manifest must describe the same generation as its results. If it
# cannot be paired (missing, unreadable or naming churches outside the manifest),
# stop instead of running dbt over mixed generations.
verify_store_pairing() {
    local src=$1
    [[ -n $PY_ANY ]] \
        || die "cannot verify the store's muse_manifest.csv against its seeds without Python; refusing to pair them"
    if ! "$PY_ANY" - "$src/muse_manifest.csv" "$src/muse_results.csv" <<'PY'
import csv
import sys

manifest_path, results_path = sys.argv[1], sys.argv[2]


def church_ids(path):
    try:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            if not reader.fieldnames or "church_id" not in reader.fieldnames:
                raise ValueError("missing church_id column")
            ids = set()
            for row in reader:
                cid = (row.get("church_id") or "").strip()
                if not cid:
                    raise ValueError("empty church_id")
                ids.add(cid)
            return ids
    except Exception as exc:
        print(f"cannot read {path}: {exc}", file=sys.stderr)
        raise SystemExit(1)


manifest = church_ids(manifest_path)
results = church_ids(results_path)
orphans = sorted(results - manifest)
if orphans:
    print(
        f"{len(orphans)} muse_results church_id(s) are not in the store's "
        f"muse_manifest.csv (first: {orphans[0]})",
        file=sys.stderr,
    )
    raise SystemExit(1)
PY
    then
        return 1
    fi
}

ensure_store_pairing() {
    ((USING_STORE)) || return 0
    [[ -f $SEED_SRC/muse_manifest.csv ]] \
        || die "the store's private seeds have no muse_manifest.csv beside them in $SEED_SRC; refusing to pair them with a manifest from another generation"
    verify_store_pairing "$SEED_SRC" \
        || die "the store's muse_manifest.csv does not pair with its muse_results.csv; refusing to build from a mixed generation"
}

# The store holds the built private seeds. An existing Mac may already have them
# in CHURCHMAP_SEEDS_DIR; either source is fine, but one of them must have them.
resolve_store_base
missing=()
for name in muse_results.csv muse_candidates.csv source_checks.csv quality_reviews.csv geocodes.csv; do
    [[ -f $SEED_SRC/$name ]] || missing+=("$name")
done
if ((${#missing[@]})); then
    die "private seeds are missing in $STORE_SEEDS and $SEEDS: ${missing[*]} (put the store's seeds/ dir there)"
fi
ensure_store_pairing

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
                log_result "ok (dry run)"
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

# Print the snapshot receipt's byte count and SHA-256, or fail when the receipt
# cannot be parsed or does not carry both fields in a usable form. Callers must
# treat a failure as "not verified", never as "nothing to check".
snapshot_receipt_fields() {
    local receipt=$1
    [[ -n $PY_ANY ]] || return 1
    "$PY_ANY" - "$receipt" <<'PY'
import json
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        data = json.load(fh)
except Exception:
    raise SystemExit(1)

if not isinstance(data, dict):
    raise SystemExit(1)
sha = data.get("sha256")
size = data.get("bytes")
if not isinstance(sha, str) or len(sha) != 64 \
        or any(c not in "0123456789abcdefABCDEF" for c in sha):
    raise SystemExit(1)
if not isinstance(size, int) or isinstance(size, bool) or size < 0:
    raise SystemExit(1)
print(size)
print(sha.lower())
PY
}

verify_snapshot() {
    local db=$1 receipt="${1%.db}.json" want_sha want_bytes got_sha got_bytes fields
    [[ -f $receipt ]] || { warn "no receipt next to $db; using it as-is"; return 0; }
    [[ -n $PY_ANY ]] || { warn "no Python to verify $receipt; using $db as-is"; return 0; }
    if ! fields="$(snapshot_receipt_fields "$receipt")"; then
        warn "snapshot receipt is malformed (need numeric bytes and a 64-character sha256): $receipt"
        return 1
    fi
    want_bytes="${fields%%$'\n'*}"
    want_sha="${fields#*$'\n'}"
    got_bytes="$(file_size "$db")"
    if [[ $want_bytes != "$got_bytes" ]]; then
        warn "snapshot size ${got_bytes:-unknown} does not match the receipt ($want_bytes): $db"
        return 1
    fi
    got_sha="$(file_sha "$db")"
    if [[ $want_sha != "$got_sha" ]]; then
        warn "snapshot sha256 does not match the receipt: $db"
        return 1
    fi
    say "rebuild: snapshot receipt verified ($got_sha, $got_bytes bytes)"
    return 0
}

# Check a staged snapshot before it replaces the last valid holyhub.db. With a
# receipt, both byte count and SHA-256 must match; without one, compare against
# the source snapshot itself. A mismatch keeps the previous holyhub.db intact.
verify_staged_snapshot() {
    local staged=$1 receipt="${SNAPSHOT%.db}.json" want_sha want_bytes got_sha got_bytes fields
    if [[ -f $receipt ]]; then
        [[ -n $PY_ANY ]] || { warn "cannot verify the staged holyhub.db without Python; see $LOG"; return 1; }
        if ! fields="$(snapshot_receipt_fields "$receipt")"; then
            warn "the store receipt became malformed after the copy: $receipt; see $LOG"
            return 1
        fi
        want_bytes="${fields%%$'\n'*}"
        want_sha="${fields#*$'\n'}"
        got_bytes="$(file_size "$staged")"
        got_sha="$(file_sha "$staged" 2>>"$LOG" || true)"
        if [[ -z $got_sha || $want_sha != "$got_sha" || $want_bytes != "$got_bytes" ]]; then
            warn "the staged holyhub.db does not match the store receipt (sha256 ${got_sha:-unknown} vs $want_sha, bytes ${got_bytes:-unknown} vs $want_bytes); leaving the previous holyhub.db unchanged; see $LOG"
            return 1
        fi
        say "rebuild: staged holyhub.db matches the store receipt"
        return 0
    fi
    want_bytes="$(file_size "$SNAPSHOT")"
    got_bytes="$(file_size "$staged")"
    want_sha="$(file_sha "$SNAPSHOT" 2>>"$LOG" || true)"
    got_sha="$(file_sha "$staged" 2>>"$LOG" || true)"
    if [[ -z $want_sha || $want_sha != "$got_sha" || $want_bytes != "$got_bytes" ]]; then
        warn "the staged holyhub.db does not match the source snapshot (sha256 ${got_sha:-unknown} vs ${want_sha:-unknown}, bytes ${got_bytes:-unknown} vs ${want_bytes:-unknown}); leaving the previous holyhub.db unchanged; see $LOG"
        return 1
    fi
    say "rebuild: staged holyhub.db matches the source snapshot"
    return 0
}

# Recognize an already-installed holyhub.db by the trusted store receipt
# fingerprint (bytes and SHA-256), not by size alone. Without a receipt, compare
# it to the source snapshot.
existing_snapshot_matches() {
    local db=$1 receipt="${SNAPSHOT%.db}.json" fields want_bytes want_sha got_bytes got_sha
    if [[ ! -f $receipt ]]; then
        [[ -f $SNAPSHOT ]] && cmp -s "$SNAPSHOT" "$db"
        return
    fi
    [[ -n $PY_ANY ]] || return 1
    fields="$(snapshot_receipt_fields "$receipt")" || return 1
    want_bytes="${fields%%$'\n'*}"
    want_sha="${fields#*$'\n'}"
    got_bytes="$(file_size "$db")"
    [[ -n $got_bytes && $want_bytes == "$got_bytes" ]] || return 1
    got_sha="$(file_sha "$db" 2>>"$LOG" || true)"
    [[ -n $got_sha && $want_sha == "$got_sha" ]]
}

verify_installed_snapshot() {
    local installed=$1 receipt="${SNAPSHOT%.db}.json" want_sha want_bytes got_sha got_bytes fields
    [[ -f $receipt ]] || return 0
    [[ -n $PY_ANY ]] || die "cannot verify the installed holyhub.db without Python; see $LOG"
    if ! fields="$(snapshot_receipt_fields "$receipt")"; then
        die "the store receipt became malformed after the copy: $receipt; see $LOG"
    fi
    want_bytes="${fields%%$'\n'*}"
    want_sha="${fields#*$'\n'}"
    got_bytes="$(file_size "$installed")"
    got_sha="$(file_sha "$installed")"
    if [[ $want_sha != "$got_sha" || $want_bytes != "$got_bytes" ]]; then
        die "the installed holyhub.db does not match the store receipt (sha256 ${got_sha:-unknown} vs $want_sha, bytes ${got_bytes:-unknown} vs $want_bytes); the Drive copy was incomplete; see $LOG"
    fi
    say "rebuild: installed holyhub.db matches the store receipt"
}

# --- install the private seeds for dbt --------------------------------------
link_private_seeds() {
    local name src dst existing
    for name in muse_results.csv muse_candidates.csv source_checks.csv quality_reviews.csv geocodes.csv dedup_auto.csv; do
        src="$SEED_SRC/$name"
        dst="$DEFAULT_SEEDS/$name"
        [[ -f $src ]] || continue
        [[ $src == "$dst" ]] && continue
        if ((DRY_RUN)); then
            say "rebuild: would link analytics/dbt/seeds/$name -> $src"
            continue
        fi
        if [[ -L $dst ]]; then
            existing="$(readlink "$dst")"
            if [[ $existing == "$src" ]]; then
                say "rebuild: analytics/dbt/seeds/$name already linked"
                continue
            fi
            if ((FORCE)) \
                    || [[ $existing == "$STORE_SEEDS/"* || $existing == "$STORE_ROOT/"* || $existing == "$STORE_BASE/"* ]]; then
                ln -sfn "$src" "$dst"
                say "rebuild: relinked analytics/dbt/seeds/$name"
            else
                say "rebuild: kept the existing analytics/dbt/seeds/$name link (use --force to relink)"
            fi
        elif [[ -e $dst ]]; then
            if ((FORCE)); then
                copy_one "$src" "$dst" "analytics/dbt/seeds/$name" 600 \
                    || die "could not replace $dst from the store after $COPY_ATTEMPTS attempts; see $LOG"
                say "rebuild: replaced analytics/dbt/seeds/$name"
            else
                say "rebuild: kept the existing analytics/dbt/seeds/$name (use --force to replace)"
            fi
        else
            ln -s "$src" "$dst" || die "could not link $dst"
            say "rebuild: linked analytics/dbt/seeds/$name -> $src"
        fi
    done
    if ((DRY_RUN == 0)); then
        for name in muse_results.csv muse_candidates.csv source_checks.csv quality_reviews.csv geocodes.csv; do
            [[ -f $DEFAULT_SEEDS/$name ]] \
                || die "required seed link does not resolve: $DEFAULT_SEEDS/$name -> $(readlink "$DEFAULT_SEEDS/$name" 2>/dev/null || true)"
        done
    fi
}

# muse_manifest.csv is tracked in git (public OSM data), so it cannot be a
# symlink into the private store. A fresh checkout carries a copy from another
# generation (row counts can even match with different church_ids), so whenever
# the store seeds are used its pinned manifest is the one that pairs with them;
# adopt it whenever it differs. build_seeds regenerates it locally from the
# restored returns/outbox when --rebuild-seeds runs.
adopt_manifest() {
    local src="$SEED_SRC/muse_manifest.csv" dst="$DEFAULT_SEEDS/muse_manifest.csv"
    local src_rows
    [[ $src == "$dst" ]] && return 0
    if [[ ! -f $src ]]; then
        if ((USING_STORE)); then
            die "the store's private seeds have no muse_manifest.csv beside them in $SEED_SRC; refusing to pair them with a manifest from another generation"
        fi
        return 0
    fi
    src_rows="$(wc -l <"$src" | tr -d ' ')"
    if [[ -f $dst ]] && cmp -s "$src" "$dst"; then
        say "rebuild: kept the existing muse_manifest.csv (matches the store's; $src_rows lines)"
        return 0
    fi
    if ((DRY_RUN)); then
        say "rebuild: would adopt the store's muse_manifest.csv ($src_rows lines)"
        return 0
    fi
    copy_one "$src" "$dst" "muse_manifest.csv" \
        || die "could not install $src as $dst after $COPY_ATTEMPTS attempts; see $LOG"
    say "rebuild: adopted the store's muse_manifest.csv ($src_rows lines)"
}

# --- optional local-only state trees ---------------------------------------
copy_state_tree() {
    local rel=$1 src="" base dst list count=0 copied=0 skipped=0 file target relpath
    local want_size got_size want_sha got_sha
    local -a failed=()
    for base in "$PRIVATE/124-analytics/$rel" "$PRIVATE/124-analytics/${rel##*/}" "$PRIVATE/$rel"; do
        if [[ -d $base ]]; then
            src="$base"
            break
        fi
    done
    if [[ -z $src ]]; then
        say "rebuild: no $rel tree in the store; nothing to restore"
        return 0
    fi
    dst="$REPO/$rel"
    list="$(mktemp "${TMPDIR:-/tmp}/churchmap-copy.XXXXXX")" \
        || die "could not create a file list for the $rel tree (set TMPDIR to a writable directory)"
    if ! list_tree_files "$src" "$list" "$rel"; then
        rm -f "$list"
        die "could not read the $rel tree from $src after $COPY_ATTEMPTS attempts; Google Drive may still be downloading it (open the folder in Finder, then rerun); see $LOG"
    fi
    count="$(count_nul "$list")"
    if ((DRY_RUN)); then
        say "rebuild: would copy $rel ($count files) from $src"
        rm -f "$list"
        return 0
    fi
    log_line "copy $rel: $count files from $src to $dst"
    if ((count > 0)); then
        say "rebuild: copying $rel ($count files) from the store"
    fi
    if ! mkdir -p "$dst" 2>>"$LOG"; then
        rm -f "$list"
        die "could not create $dst for the $rel tree; see $LOG"
    fi
    if [[ $src != "$dst" ]]; then
        while IFS= read -r -d '' file; do
            relpath="${file#"$src"/}"
            target="$dst/$relpath"
            want_sha=""
            if [[ -e $target || -L $target ]] && ((FORCE == 0)); then
                want_size="$(file_size "$file")"
                got_size="$(file_size "$target")"
                want_sha="$(file_sha "$file" 2>>"$LOG" || true)"
                got_sha=""
                if [[ -n $want_size && $want_size == "$got_size" ]]; then
                    got_sha="$(file_sha "$target" 2>>"$LOG" || true)"
                fi
                if [[ -n $want_sha && $want_sha == "$got_sha" ]]; then
                    skipped=$((skipped + 1))
                    continue
                fi
                warn "existing $rel/$relpath does not match the store copy (size ${got_size:-unknown} vs ${want_size:-unknown}, sha256 ${got_sha:-unknown} vs ${want_sha:-unknown}); replacing it"
            fi
            [[ -n $want_sha ]] || want_sha="$(file_sha "$file" 2>>"$LOG" || true)"
            if [[ -z $want_sha ]]; then
                warn "could not read the store copy of $rel/$relpath to verify it; not copying it"
                failed+=("$relpath")
                continue
            fi
            if copy_one "$file" "$target" "$rel/$relpath" 600 "$want_sha"; then
                copied=$((copied + 1))
                if ((copied % 100 == 0)); then
                    log_line "copy $rel: $copied/$count files"
                fi
            else
                failed+=("$relpath")
            fi
        done <"$list"
    fi
    rm -f "$list"
    if ((${#failed[@]})); then
        die "could not copy the $rel tree from $src: ${#failed[@]} of $count file(s) failed after $COPY_ATTEMPTS attempts (first: ${failed[0]}); the tree is incomplete; see $LOG"
    fi
    say "rebuild: copied $rel ($copied of $count files; $skipped already present) from the store"
    log_line "copied $rel: $copied copied, $skipped kept, $count listed"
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
elif [[ -f $REPO/holyhub.db ]] && existing_snapshot_matches "$REPO/holyhub.db"; then
    say "rebuild: kept the existing holyhub.db (same snapshot)"
elif [[ -f $REPO/holyhub.db ]] && ((FORCE == 0)); then
    say "rebuild: kept the existing holyhub.db (pass --force to adopt the store snapshot)"
else
    staged="$REPO/.holyhub.db.stage.$$.$RANDOM"
    if ! copy_one "$SNAPSHOT" "$staged" "holyhub.db" 600; then
        rm -f "$staged"
        die "could not copy the Churches snapshot $SNAPSHOT to a staged target for $REPO/holyhub.db after $COPY_ATTEMPTS attempts; leaving the previous holyhub.db unchanged; see $LOG"
    fi
    if ! verify_staged_snapshot "$staged"; then
        rm -f "$staged"
        die "refusing to replace $REPO/holyhub.db with a staged snapshot that does not match the store receipt; the previous holyhub.db was left unchanged; see $LOG"
    fi
    if ! mv -f "$staged" "$REPO/holyhub.db" 2>>"$LOG"; then
        rm -f "$staged"
        die "could not replace $REPO/holyhub.db with the verified staged snapshot; see $LOG"
    fi
    verify_installed_snapshot "$REPO/holyhub.db"
    say "rebuild: installed $SNAPSHOT as $REPO/holyhub.db"
fi

if ((BUILD == 0)); then
    say "rebuild: --no-build; Postgres and dbt were not run"
    if ((DRY_RUN)); then say "rebuild: dry run complete; nothing was written"; fi
    log_result "ok (state staged; --no-build)"
    exit 0
fi

if ((DRY_RUN)); then
    say "rebuild: would load raw.churches and run dbt build --full-refresh"
    say "rebuild: dry run complete; nothing was written"
    log_result "ok (dry run)"
    exit 0
fi

if [[ ! -x $PY ]]; then
    die "analytics venv is missing; run muse_handoff/mac/setup_mac_intake.sh first"
fi
if ((NO_DB == 0)) && [[ ! -x $DBT ]]; then
    die "analytics venv is missing; run muse_handoff/mac/setup_mac_intake.sh first"
fi

# --- optionally rebuild the private seeds ----------------------------------
# The shared intake lock taken above covers this shared-state write (and keeps
# the store's seeds and snapshot on one generation while the build consumes it).
if ((REBUILD_SEEDS)); then
    have_inputs=0
    compgen -G "$REPO/muse_handoff/returns/*.csv" >/dev/null 2>&1 && have_inputs=1
    compgen -G "$REPO/muse_handoff/outbox/WP-*/manifest.csv" >/dev/null 2>&1 && have_inputs=1
    if ((have_inputs)); then
        say "rebuild: rebuilding the private seeds from the local returns"
        CHURCHMAP_SEEDS_DIR="$SEEDS" CHURCHMAP_REGISTRY_DIR="$REGISTRY" \
            "$PY" "$REPO/analytics/scripts/build_seeds.py" >>"$LOG" 2>&1 \
            || die "build_seeds.py failed; see $LOG"
        say "rebuild: seeds rebuilt in place"
        resolve_store_base
        ensure_store_pairing
        link_private_seeds
        adopt_manifest
    else
        say "rebuild: no local returns/outbox yet; keeping the store's seeds"
    fi
else
    say "rebuild: using the store's built private seeds (pass --rebuild-seeds to regenerate them from the restored returns)"
fi

if ((NO_DB)); then
    say "rebuild: --no-db; Postgres and dbt were not run"
    log_result "ok (seeds rebuilt; --no-db)"
    exit 0
fi

# --- Postgres over the Unix socket, load raw.churches, dbt build -----------
PGDATA="${CHURCHMAP_PG_DIR:-$HOME/churchmap-pg}"
PGPORT="${ANALYTICS_PGPORT:-5433}"
PG_TCP_HOST="${ANALYTICS_PGHOST:-127.0.0.1}"
PG_USER="${ANALYTICS_PGUSER:-analytics}"
PG_DATABASE="${ANALYTICS_PGDATABASE:-churchmap_analytics}"
PG_BIN="${CHURCHMAP_PG_BIN:-}"
if [[ -z $PG_BIN ]]; then
    prefix="$(brew --prefix postgresql@16 2>/dev/null || true)"
    [[ -n $prefix ]] && PG_BIN="$prefix/bin"
fi

PG_TARGET_LIB="$REPO/muse_handoff/mac/pg_target.sh"
[[ -r $PG_TARGET_LIB ]] || die "$PG_TARGET_LIB is missing (update the checkout)"
# shellcheck source=SCRIPTDIR/pg_target.sh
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
    local host=${PG_SOCKET:-$PG_TCP_HOST}
    [[ -n $PG_BIN && -x $PG_BIN/pg_isready ]] || return 1
    churchmap_run_timeout 3 "$PG_BIN/pg_isready" -h "$host" -p "$PGPORT" \
        -d "$PG_DATABASE" -t 3 -q 2>/dev/null
}

resolve_pg_socket
deadline=$((SECONDS + 30))
while ((SECONDS < deadline)); do
    pg_ready && break
    resolve_pg_socket
    sleep 1
done
if ! pg_ready; then
    die "Postgres is not ready on ${PG_SOCKET:-$PG_TCP_HOST}:$PGPORT/$PG_DATABASE (run muse_handoff/mac/setup_mac_intake.sh)"
fi

# One resolved target for the probe, the snapshot loader and dbt.
PG_HOST="${PG_SOCKET:-$PG_TCP_HOST}"
if [[ -n $PG_SOCKET ]]; then
    say "rebuild: using the Unix socket $PG_SOCKET on port $PGPORT (database $PG_DATABASE)"
    ANALYTICS_DATABASE_URL="$(churchmap_pg_url "$PG_SOCKET" "$PG_USER" "$PG_DATABASE" "$PGPORT")"
else
    say "rebuild: no Unix socket; using TCP $PG_HOST:$PGPORT (database $PG_DATABASE)"
    # On the TCP path a connection URL already in the environment may only be
    # kept when it names the same host/port/database; otherwise the probe, the
    # loader and dbt would use different targets.
    if [[ -n ${ANALYTICS_DATABASE_URL:-} ]]; then
        [[ -n $PY_ANY ]] \
            || die "cannot check ANALYTICS_DATABASE_URL without Python; unset it or install python3"
        url_target=""
        url_target="$("$PY_ANY" - "$ANALYTICS_DATABASE_URL" <<'PY'
import sys
from urllib.parse import parse_qs, unquote, urlsplit

u = urlsplit(sys.argv[1])
qs = parse_qs(u.query)
host = qs.get("host", [u.hostname or ""])[0]
port = qs.get("port", [str(u.port) if u.port else ""])[0]
print(f"{host}\t{port}\t{unquote(u.path.lstrip('/'))}")
PY
)"
        url_host="" url_port="" url_db=""
        IFS=$'\t' read -r url_host url_port url_db <<<"$url_target"
        [[ -n $url_host && -n $url_port && -n $url_db ]] \
            || die "could not parse ANALYTICS_DATABASE_URL; refusing to write to an unknown target"
        if [[ $url_host != "$PG_HOST" || $url_port != "$PGPORT" || $url_db != "$PG_DATABASE" ]]; then
            die "ANALYTICS_DATABASE_URL targets $url_host:$url_port/$url_db, but the resolved target is $PG_HOST:$PGPORT/$PG_DATABASE; refusing to write to an inconsistent target"
        fi
    else
        ANALYTICS_DATABASE_URL="postgresql://$PG_USER@$PG_HOST:$PGPORT/$PG_DATABASE"
    fi
fi
export ANALYTICS_DATABASE_URL ANALYTICS_PGHOST="$PG_HOST" ANALYTICS_PGPORT="$PGPORT"
export ANALYTICS_PGUSER="$PG_USER" ANALYTICS_PGDATABASE="$PG_DATABASE"

say "rebuild: loading raw.churches from $(basename "$REPO/holyhub.db")"
churchmap_run_timeout 600 "$PY" "$REPO/analytics/scripts/load_snapshot.py" \
    --sqlite "$REPO/holyhub.db" >>"$LOG" 2>&1 \
    || die "load_snapshot.py failed; see $LOG"

today="$(TZ=America/Los_Angeles date +%F)"
say "rebuild: dbt build --full-refresh (as_of_date=$today)"
dbt_build() {
    DBT_PROFILES_DIR="$REPO/analytics/dbt" \
        "$DBT" build --project-dir "$REPO/analytics/dbt" --full-refresh --quiet \
        --vars "{as_of_date: '$today'}"
}
dbt_build >>"$LOG" 2>&1 || die "dbt build failed; see $LOG"
say "rebuild: sidecar ready; next run $REPO/muse_handoff/intake_cycle.sh"
log_result "ok (sidecar rebuilt; next run $REPO/muse_handoff/intake_cycle.sh)"
