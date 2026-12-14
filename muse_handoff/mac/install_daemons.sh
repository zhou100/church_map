#!/usr/bin/env bash
# Convert the three rendered ChurchMap LaunchAgents for user `agent` into
# system LaunchDaemons, so the intake runs after boot with no GUI login. This is
# the headless option for a Mac mini the owner reaches only over SSH.
#
# Run it once as yujunzhou with sudo:
#
#   sudo bash /Users/agent/churchmap-intake/muse_handoff/mac/install_daemons.sh
#
# It is idempotent. For each label it:
#   * copies the rendered plist from /Users/agent/Library/LaunchAgents to
#     /Library/LaunchDaemons, adding UserName=agent so the job is not root;
#   * installs it root:wheel, mode 0644 (launchd rejects other ownership);
#   * unloads the GUI LaunchAgent and moves its plist into LaunchAgents/disabled/
#     so the same job cannot run twice;
#   * boots the daemon into the system domain.
#
# If a cycle is running when the old agent is unloaded, launchd sends SIGTERM
# and the intake's lock file can be left behind: the remote rclone lock is
# reclaimed after three hours, and ~/churchmap-private/.intake.lock.d can be
# removed once its pid is gone. Run this when the Mac is idle where possible.
#
# This script reads no secret and prints none. Revert with:
#   sudo launchctl bootout system/com.churchmap.intake
#   sudo rm /Library/LaunchDaemons/com.churchmap.*.plist
#   sudo mv /Users/agent/Library/LaunchAgents/disabled/*.plist \
#           /Users/agent/Library/LaunchAgents/
# and re-run setup_mac_intake.sh as agent if the GUI agents are wanted again.

set -uo pipefail

AGENT_USER="${CHURCHMAP_AGENT_USER:-agent}"
AGENT_HOME="${CHURCHMAP_AGENT_HOME:-/Users/agent}"
AGENT_DIR="$AGENT_HOME/Library/LaunchAgents"
AGENT_DISABLED="$AGENT_DIR/disabled"
DAEMON_DIR="/Library/LaunchDaemons"
PLIST_BUDDY="/usr/libexec/PlistBuddy"
LABELS=(com.churchmap.postgres com.churchmap.intake com.churchmap.caffeinate)

say() { printf '%s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
err() { printf 'ERROR: %s\n' "$*" >&2; }

if [[ $(id -u) -ne 0 ]]; then
    err "run with sudo, as yujunzhou: sudo bash $0"
    exit 1
fi
if ! id "$AGENT_USER" >/dev/null 2>&1; then
    err "user $AGENT_USER does not exist"
    exit 1
fi
if [[ -n ${SUDO_USER:-} && ${SUDO_USER:-} != yujunzhou ]]; then
    warn "SUDO_USER is ${SUDO_USER}; the documented owner account is yujunzhou"
fi
AGENT_UID="$(id -u "$AGENT_USER")"
AGENT_GROUP="$(id -gn "$AGENT_USER")"

command -v launchctl >/dev/null 2>&1 || {
    err "launchctl is not available"
    exit 1
}
[[ -x $PLIST_BUDDY ]] || {
    err "$PLIST_BUDDY is not available"
    exit 1
}
[[ -d $DAEMON_DIR ]] || {
    err "$DAEMON_DIR does not exist"
    exit 1
}
[[ -d $AGENT_DIR ]] || {
    err "$AGENT_DIR does not exist; run setup_mac_intake.sh as $AGENT_USER first"
    exit 1
}
mkdir -p "$AGENT_DISABLED" || {
    err "could not create $AGENT_DISABLED"
    exit 1
}
chown "$AGENT_UID:$AGENT_GROUP" "$AGENT_DISABLED" 2>/dev/null || true
chmod 700 "$AGENT_DISABLED" 2>/dev/null || true

failed=0
for label in "${LABELS[@]}"; do
    src="$AGENT_DIR/$label.plist"
    dst="$DAEMON_DIR/$label.plist"
    tmp="$(mktemp "${TMPDIR:-/tmp}/churchmap-daemon.XXXXXX")" || {
        err "$label: could not create a temporary file"
        failed=1
        continue
    }

    if [[ -f $src ]]; then
        cp "$src" "$tmp" || {
            err "$label: could not read $src"
            rm -f "$tmp"
            failed=1
            continue
        }
        say "$label: converting the rendered LaunchAgent"
    elif [[ -f $dst ]]; then
        cp "$dst" "$tmp" || {
            err "$label: could not read the existing $dst"
            rm -f "$tmp"
            failed=1
            continue
        }
        say "$label: already converted; refreshing the daemon copy"
    else
        err "$label: neither $src nor $dst exists; run setup_mac_intake.sh as $AGENT_USER first"
        rm -f "$tmp"
        failed=1
        continue
    fi

    if "$PLIST_BUDDY" -c "Print :UserName" "$tmp" >/dev/null 2>&1; then
        "$PLIST_BUDDY" -c "Set :UserName $AGENT_USER" "$tmp" >/dev/null || {
            err "$label: could not set UserName in the plist"
            rm -f "$tmp"
            failed=1
            continue
        }
    else
        "$PLIST_BUDDY" -c "Add :UserName string $AGENT_USER" "$tmp" >/dev/null || {
            err "$label: could not add UserName to the plist"
            rm -f "$tmp"
            failed=1
            continue
        }
    fi

    # Aqua applies only to the GUI LaunchAgent, never the headless daemon.
    if [[ $label == com.churchmap.intake ]] && "$PLIST_BUDDY" -c "Print :LimitLoadToSessionType" "$tmp" >/dev/null 2>&1; then
        "$PLIST_BUDDY" -c "Delete :LimitLoadToSessionType" "$tmp" || {
            err "$label: could not remove the GUI session restriction"
            rm -f "$tmp"
            failed=1
            continue
        }
    fi

    if ! plutil -lint "$tmp" >/dev/null 2>&1; then
        err "$label: the converted plist is not valid"
        rm -f "$tmp"
        failed=1
        continue
    fi
    if ! install -o root -g wheel -m 0644 "$tmp" "$dst"; then
        err "$label: could not install $dst"
        rm -f "$tmp"
        failed=1
        continue
    fi
    rm -f "$tmp"

    # Stop the GUI agent before the system daemon starts, then move its plist
    # out of LaunchAgents so a later login cannot load a second copy.
    if launchctl print "gui/$AGENT_UID/$label" >/dev/null 2>&1; then
        launchctl bootout "gui/$AGENT_UID/$label" >/dev/null 2>&1 || true
        if launchctl print "gui/$AGENT_UID/$label" >/dev/null 2>&1; then
            warn "$label: the GUI agent is still loaded; log out or reboot to stop it"
        fi
    fi
    if [[ -f $src ]]; then
        if mv "$src" "$AGENT_DISABLED/$label.plist"; then
            say "$label: moved the LaunchAgent to $AGENT_DISABLED/"
        else
            err "$label: could not move $src aside; it may still load at login"
            failed=1
        fi
    fi

    launchctl bootout "system/$label" >/dev/null 2>&1 || true
    launchctl enable "system/$label" >/dev/null 2>&1 || true
    if launchctl bootstrap system "$dst" >/dev/null 2>&1; then
        say "$label: running in the system domain as $AGENT_USER"
    elif launchctl print "system/$label" >/dev/null 2>&1; then
        say "$label: already loaded in the system domain"
    else
        err "$label: launchctl bootstrap failed; inspect with: launchctl print system/$label"
        failed=1
    fi
done

if ((failed)); then
    err "one or more LaunchDaemons were not installed; fix the errors above and re-run"
    exit 1
fi

say ""
say "LaunchDaemons installed. Verify with:"
say "  sudo launchctl print system/com.churchmap.intake"
say "  ls -l $DAEMON_DIR/com.churchmap.*.plist"
say "The old LaunchAgents are in $AGENT_DISABLED/ and will not run at login."
say "FileVault still has to be unlocked after a reboot before the data volume is readable."
