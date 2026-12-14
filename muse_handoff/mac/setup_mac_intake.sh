#!/usr/bin/env bash
# Agent-run, no-sudo setup for the always-on Mac mini Muse intake.
#
#   bash /Users/agent/churchmap-intake/muse_handoff/mac/setup_mac_intake.sh
#   bash .../setup_mac_intake.sh --intake-only    # refresh only the intake agent
#   bash .../setup_mac_intake.sh --postgres-only  # refresh only the Postgres agent
#
# It is idempotent and safe to re-run. It:
#   * clones church_map to /Users/agent/churchmap-intake (branch main);
#   * creates analytics/.venv and installs the dbt/analytics dependencies;
#   * initdb's an agent-owned data directory and runs Postgres on 127.0.0.1:5433;
#   * creates the analytics role/database that analytics/dbt/profiles.yml expects;
#   * installs three LaunchAgents: Postgres at login, intake_cycle.sh every two
#     hours, and caffeinate to keep the Mac awake;
#   * writes a non-secret ~/.config/churchmap/intake.env when one does not exist;
#   * prints what is still missing (secrets, Google Drive path).
#
# It never creates, reads aloud or prints a secret value, and it never uses sudo.
# The owner's Homebrew install step is muse_handoff/mac/setup_owner_brew.sh.

set -uo pipefail

APP_HOME="${CHURCHMAP_HOME:-/Users/agent/churchmap-intake}"
REPO_URL="${CHURCHMAP_REPO_URL:-https://github.com/zhou100/church_map.git}"
BRANCH="${CHURCHMAP_BRANCH:-main}"
PG_DIR="${CHURCHMAP_PG_DIR:-$HOME/churchmap-pg}"
PG_PORT="${ANALYTICS_PGPORT:-5433}"
PG_HOST="${ANALYTICS_PGHOST:-127.0.0.1}"
PG_USER="${ANALYTICS_PGUSER:-analytics}"
PG_DB="${ANALYTICS_PGDATABASE:-churchmap_analytics}"
CONFIG_DIR="$HOME/.config/churchmap"
LAUNCH_DIR="$HOME/Library/LaunchAgents"
LOG_DIR="$HOME/Library/Logs"
PATH_VALUE="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export PATH="$PATH_VALUE:${PATH:-}"

PG_TARGET_LIB="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/pg_target.sh"
[[ -r $PG_TARGET_LIB ]] || { printf 'ERROR: missing %s (update the checkout)\n' "$PG_TARGET_LIB" >&2; exit 1; }
# shellcheck source=SCRIPTDIR/pg_target.sh
. "$PG_TARGET_LIB"

missing=()
say() { printf '%s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

render() {
    local template=$1 output=$2
    sed -e "s|__APP_HOME__|$APP_HOME|g" \
        -e "s|__HOME__|$HOME|g" \
        -e "s|__PATH__|$PATH_VALUE|g" \
        -e "s|__PG_DATA__|$PG_DIR|g" \
        -e "s|__PG_BIN__|${PG_BIN:-}|g" \
        -e "s|__PG_PORT__|$PG_PORT|g" \
        "$template" >"$output" || return 1
    plutil -lint "$output" >/dev/null 2>&1 || return 1
}

load_agent() {
    local label=$1 plist=$2
    launchctl bootout "gui/$UID/$label" >/dev/null 2>&1 || true
    if launchctl bootstrap "gui/$UID" "$plist" >/dev/null 2>&1; then
        say "Loaded $label"
    elif [[ $label != com.churchmap.intake ]] && launchctl load -w "$plist" >/dev/null 2>&1; then
        say "Loaded $label (legacy launchctl load)"
    else
        warn "could not load $label; run: launchctl bootstrap gui/$UID $plist"
        return 1
    fi
}

install_intake() {
    local label=com.churchmap.intake
    render "$APP_HOME/muse_handoff/mac/launchd/$label.plist.template" "$LAUNCH_DIR/$label.plist" &&
        load_agent "$label" "$LAUNCH_DIR/$label.plist"
}

# Refresh just the logged-in Drive user's agent without restarting Postgres.
if [[ ${1:-} == --intake-only ]]; then
    launchctl print "gui/$UID" >/dev/null 2>&1 || die "Log in to the Mac GUI first"
    mkdir -p "$LAUNCH_DIR" "$LOG_DIR" || die "Cannot create LaunchAgent directories"
    install_intake || die "Cannot install the intake LaunchAgent"
    exit 0
fi

# Refresh just the Postgres agent without reloading the intake job (which
# would run a cycle immediately because the intake plist has RunAtLoad).
if [[ ${1:-} == --postgres-only ]]; then
    launchctl print "gui/$UID" >/dev/null 2>&1 || die "Log in to the Mac GUI first"
    mkdir -p "$LAUNCH_DIR" "$LOG_DIR" || die "Cannot create LaunchAgent directories"
    PG_BIN="${CHURCHMAP_PG_BIN:-}"
    if [[ -z $PG_BIN ]] && prefix="$(brew --prefix postgresql@16 2>/dev/null)"; then
        PG_BIN="$prefix/bin"
    fi
    render "$APP_HOME/muse_handoff/mac/launchd/com.churchmap.postgres.plist.template" \
        "$LAUNCH_DIR/com.churchmap.postgres.plist" \
        || die "Cannot render the Postgres LaunchAgent"
    load_agent "com.churchmap.postgres" "$LAUNCH_DIR/com.churchmap.postgres.plist" \
        || die "Cannot install the Postgres LaunchAgent"
    exit 0
fi

if [[ ! $PG_USER =~ ^[a-z_][a-z0-9_]*$ || ! $PG_DB =~ ^[a-z_][a-z0-9_]*$ ]]; then
    die "ANALYTICS_PGUSER/ANALYTICS_PGDATABASE must be simple lower-case identifiers"
fi

mkdir -p "$CONFIG_DIR" "$LAUNCH_DIR" "$LOG_DIR" "${CHURCHMAP_PRIVATE_DIR:-$HOME/churchmap-private}"
chmod 700 "$CONFIG_DIR"

# --- 1. clone --------------------------------------------------------------
if [[ ! -d $APP_HOME/.git ]]; then
    say "Cloning $REPO_URL into $APP_HOME"
    mkdir -p "$(dirname "$APP_HOME")"
    git clone --branch "$BRANCH" "$REPO_URL" "$APP_HOME" || die "git clone failed"
else
    say "Repository already present at $APP_HOME"
    git -C "$APP_HOME" fetch -q origin "$BRANCH" 2>/dev/null || warn "git fetch failed; using the current checkout"
    if [[ -z $(git -C "$APP_HOME" status --porcelain 2>/dev/null) ]]; then
        git -C "$APP_HOME" checkout -q "$BRANCH" 2>/dev/null || warn "could not check out $BRANCH"
        git -C "$APP_HOME" merge -q --ff-only "origin/$BRANCH" 2>/dev/null || warn "not fast-forwarded; local work is preserved"
    else
        warn "local changes in $APP_HOME; leaving the checkout untouched"
    fi
fi

# --- 2. Python virtualenv --------------------------------------------------
PYTHON_BIN="${CHURCHMAP_PYTHON:-}"
if [[ -z $PYTHON_BIN ]] && command -v uv >/dev/null 2>&1; then
    PYTHON_BIN="$(uv python find 3.12 2>/dev/null || true)"
fi
if [[ -z $PYTHON_BIN ]]; then
    for candidate in python3.12 python3.11 python3.10 python3; do
        if command -v "$candidate" >/dev/null 2>&1; then
            PYTHON_BIN="$(command -v "$candidate")"
            break
        fi
    done
fi
[[ -n $PYTHON_BIN ]] || die "no Python interpreter found"
"$PYTHON_BIN" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)' \
    || die "$PYTHON_BIN is older than Python 3.9"

VENV="$APP_HOME/analytics/.venv"
if [[ ! -x $VENV/bin/python ]]; then
    say "Creating analytics/.venv with $PYTHON_BIN"
    "$PYTHON_BIN" -m venv "$VENV" || die "python -m venv failed"
fi
"$VENV/bin/python" -m pip install --quiet --disable-pip-version-check --upgrade pip \
    || warn "pip self-upgrade failed; continuing"
if "$VENV/bin/python" -m pip install --quiet --disable-pip-version-check \
        -r "$APP_HOME/analytics/requirements.txt" \
        -r "$APP_HOME/analytics/requirements-drive.txt" \
        -r "$APP_HOME/requirements.txt"; then
    say "analytics dependencies installed (dbt, psycopg, requests, boto3)"
else
    missing+=("analytics Python dependencies (pip install failed; re-run this script)")
fi

# --- 3. local Postgres 16 --------------------------------------------------
PG_BIN="${CHURCHMAP_PG_BIN:-}"
if [[ -z $PG_BIN ]]; then
    if prefix="$(brew --prefix postgresql@16 2>/dev/null)"; then
        PG_BIN="$prefix/bin"
    fi
fi

if [[ -n $PG_BIN && -x $PG_BIN/initdb && -x $PG_BIN/pg_ctl ]]; then
    mkdir -p "$PG_DIR"
    chmod 700 "$PG_DIR"
    if [[ ! -f $PG_DIR/PG_VERSION ]]; then
        say "Initialising Postgres data directory $PG_DIR"
        "$PG_BIN/initdb" -D "$PG_DIR" -U "$PG_USER" --auth=trust -E UTF8 >/dev/null \
            || die "initdb failed"
    fi
    PG_SOCKET=""
    if PG_SOCKET="$(churchmap_pg_socket "$PG_DIR" "$PG_PORT")"; then :; else PG_SOCKET=""; fi
    PG_TARGET_HOST="${PG_SOCKET:-$PG_HOST}"
    if ! churchmap_run_timeout 3 "$PG_BIN/pg_isready" -h "$PG_TARGET_HOST" -p "$PG_PORT" \
            -t 3 -q 2>/dev/null; then
        say "Starting Postgres on 127.0.0.1:$PG_PORT (socket $PG_DIR)"
        "$PG_BIN/pg_ctl" -D "$PG_DIR" -l "$PG_DIR/server.log" -w \
            -o "-p $PG_PORT -k $PG_DIR -c listen_addresses=127.0.0.1" start >/dev/null \
            || warn "pg_ctl start failed; see $PG_DIR/server.log"
        # A fresh start creates the socket; use it for the probes below.
        if PG_SOCKET="$(churchmap_pg_socket "$PG_DIR" "$PG_PORT")"; then :; else PG_SOCKET=""; fi
        PG_TARGET_HOST="${PG_SOCKET:-$PG_HOST}"
    fi
    if churchmap_run_timeout 3 "$PG_BIN/pg_isready" -h "$PG_TARGET_HOST" -p "$PG_PORT" \
            -t 3 -q 2>/dev/null; then
        if ! churchmap_run_timeout 10 "$PG_BIN/psql" -h "$PG_TARGET_HOST" -p "$PG_PORT" \
                -U "$PG_USER" -d postgres -tAc \
                "select 1 from pg_roles where rolname = '$PG_USER'" 2>/dev/null | grep -q 1; then
            churchmap_run_timeout 10 "$PG_BIN/psql" -h "$PG_TARGET_HOST" -p "$PG_PORT" \
                -U "$PG_USER" -d postgres -c \
                "create role $PG_USER login" >/dev/null || warn "could not create role $PG_USER"
        fi
        if ! churchmap_run_timeout 10 "$PG_BIN/psql" -h "$PG_TARGET_HOST" -p "$PG_PORT" \
                -U "$PG_USER" -d postgres -tAc \
                "select 1 from pg_database where datname = '$PG_DB'" 2>/dev/null | grep -q 1; then
            churchmap_run_timeout 10 "$PG_BIN/createdb" -h "$PG_TARGET_HOST" -p "$PG_PORT" \
                -U "$PG_USER" "$PG_DB" \
                || warn "could not create database $PG_DB"
        fi
        say "Postgres ready: $PG_USER@$PG_TARGET_HOST:$PG_PORT/$PG_DB (trust on loopback only)"
    else
        missing+=("Postgres not running on $PG_TARGET_HOST:$PG_PORT (see $PG_DIR/server.log)")
    fi
else
    missing+=("postgresql@16 binaries (owner runs muse_handoff/mac/setup_owner_brew.sh)")
fi

# --- 4. non-secret configuration ------------------------------------------
INTAKE_ENV="$CONFIG_DIR/intake.env"
if [[ ! -f $INTAKE_ENV ]]; then
    umask 077
    cat >"$INTAKE_ENV" <<EOF
# ChurchMap Mac intake configuration. No secrets belong in this file.
# Headless Drive through rclone (recommended for an SSH-only Mac). The remote
# token lives in ~/.config/rclone/rclone.conf, never here:
# CHURCHMAP_RCLONE_REMOTE="gdrive:churchmap-handoff"
# CHURCHMAP_RCLONE_PRIVATE_REMOTE="gdrive:churchmap-private"
# CHURCHMAP_DRIVE_MIRROR="/Volumes/data/code/churchmap-drive/churchmap-handoff"
# Alternative: Google Drive for desktop, only when a GUI login is available.
# Set CHURCHMAP_DRIVE after Google Drive for desktop is signed in; keep quotes
# because the path contains spaces:
# CHURCHMAP_DRIVE="\$HOME/Library/CloudStorage/GoogleDrive-<account>/My Drive/churchmap-handoff"
CHURCHMAP_HOME="$APP_HOME"
CHURCHMAP_PRIVATE_DIR="\$HOME/churchmap-private"
ANALYTICS_PGPORT="$PG_PORT"
ANALYTICS_PGUSER="$PG_USER"
ANALYTICS_PGDATABASE="$PG_DB"
# The intake reaches Postgres through the cluster's Unix socket. That avoids
# the launchd TCP/Local Network stall; the server still listens on loopback.
CHURCHMAP_PG_SOCKET="$PG_DIR"
# Leave ANALYTICS_PGHOST and ANALYTICS_DATABASE_URL unset so the socket wins.
# ANALYTICS_PGHOST="$PG_HOST"
# ANALYTICS_DATABASE_URL="postgresql://$PG_USER@$PG_HOST:$PG_PORT/$PG_DB"
BACKEND_URL="https://churchmap-api.onrender.com"
# CHURCHMAP_TOPUP_BELOW=12
# CHURCHMAP_PG_BIN="$PG_BIN"
# CHURCHMAP_PG_DIR="\$HOME/churchmap-pg"
EOF
    chmod 600 "$INTAKE_ENV"
    say "Wrote non-secret configuration to $INTAKE_ENV"
else
    say "Kept existing configuration at $INTAKE_ENV"
fi

# --- 5. LaunchAgents -------------------------------------------------------
if render "$APP_HOME/muse_handoff/mac/launchd/com.churchmap.postgres.plist.template" \
        "$LAUNCH_DIR/com.churchmap.postgres.plist"; then
    load_agent "com.churchmap.postgres" "$LAUNCH_DIR/com.churchmap.postgres.plist"
else
    missing+=("com.churchmap.postgres.plist (template render or plutil failed)")
fi

install_intake || missing+=("com.churchmap.intake (render or GUI bootstrap failed)")

if render "$APP_HOME/muse_handoff/mac/launchd/com.churchmap.caffeinate.plist.template" \
        "$LAUNCH_DIR/com.churchmap.caffeinate.plist"; then
    load_agent "com.churchmap.caffeinate" "$LAUNCH_DIR/com.churchmap.caffeinate.plist"
else
    missing+=("com.churchmap.caffeinate.plist (template render or plutil failed)")
fi

# --- 6. what is still missing ---------------------------------------------
[[ -r $APP_HOME/env.local ]] || missing+=("$APP_HOME/env.local (SUPABASE_AUDIT_DATABASE_URL; TAVILY_API_KEY optional)")
[[ -r "$CONFIG_DIR/publish.env" ]] || missing+=("$CONFIG_DIR/publish.env (PUBLISH_DATABASE_URL)")

drive_config="$(
    # Subshell keeps the config out of this script environment.
    set -a
    # shellcheck disable=SC1090
    . "$INTAKE_ENV" 2>/dev/null || true
    set +a
    printf '%s|%s|%s' "${CHURCHMAP_DRIVE:-}" "${CHURCHMAP_RCLONE_REMOTE:-}" \
        "${CHURCHMAP_DRIVE_MIRROR:-/Volumes/data/code/churchmap-drive/churchmap-handoff}"
)"
IFS='|' read -r drive rclone_remote mirror <<<"$drive_config"
if [[ -n $rclone_remote ]]; then
    drive="$mirror"
fi
if [[ -z $rclone_remote && -z $drive ]]; then
    missing+=("CHURCHMAP_RCLONE_REMOTE (or CHURCHMAP_DRIVE) in $INTAKE_ENV")
elif [[ ! -d $drive ]]; then
    if [[ -n $rclone_remote ]]; then
        say "rclone mirror will be created on the first cycle: $drive"
    else
        missing+=("CHURCHMAP_DRIVE path is not present: $drive")
    fi
fi

if ((${#missing[@]})); then
    say ""
    say "Still missing (the intake logs a skip and exits 0 until these are fixed):"
    printf '  - %s\n' "${missing[@]}"
fi

say ""
say "Next:"
say "  1. Configure headless Drive: brew install rclone, rclone config create gdrive ..."
say "     and set CHURCHMAP_RCLONE_REMOTE in $INTAKE_ENV (see OWNER_TODO.md)."
say "  2. Create $APP_HOME/env.local and $CONFIG_DIR/publish.env (see OWNER_TODO.md)."
say "  3. Build the sidecar from the Drive private store:"
say "       $APP_HOME/muse_handoff/mac/rclone_drive.sh pull   # when rclone is configured"
say "       $APP_HOME/muse_handoff/mac/rebuild_sidecar.sh"
say "  4. Dry run: $APP_HOME/muse_handoff/intake_cycle.sh"
say "  5. Verify: launchctl print gui/$UID/com.churchmap.intake"
say "  6. Optional headless boot (no GUI login): sudo bash"
say "       $APP_HOME/muse_handoff/mac/install_daemons.sh"
