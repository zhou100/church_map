# Owner TODO: Muse intake on the Mac mini

The hourly Windows/WSL pull stays untouched. This is the parallel, always-on
intake at `/Users/agent/churchmap-intake`, running from `main` with a launchd
schedule. Complete these steps in order; each one prints what is still missing.

Never paste a secret into a command, a chat, a commit or a log. The intake reads
secrets from files and never prints their values.

## 1. Install the Postgres binaries (once, as the Homebrew owner)

Run as **yujunzhou** (the account that owns `/opt/homebrew`), not as `agent`:

```bash
bash /Users/agent/churchmap-intake/muse_handoff/mac/setup_owner_brew.sh
```

It only runs `brew install postgresql@16` (idempotent) and prints
`PG_BIN=/opt/homebrew/opt/postgresql@16/bin`. It creates no data directory and
no service. If Homebrew is not installed under that account, install it first
from <https://brew.sh>; no `sudo` is needed for the formula.

## 2. Set up the intake checkout and agents (as agent)

```bash
bash /Users/agent/churchmap-intake/muse_handoff/mac/setup_mac_intake.sh
```

This clones `zhou100/church_map` (`main`) to `/Users/agent/churchmap-intake`,
creates `analytics/.venv`, installs `analytics/requirements.txt`,
`analytics/requirements-drive.txt` and `requirements.txt` (dbt, psycopg,
requests, boto3), `initdb`s `/Users/agent/churchmap-pg`, starts Postgres on
`127.0.0.1:5433`, creates the `analytics` role and `churchmap_analytics`
database that `analytics/dbt/profiles.yml` expects, and installs the three
LaunchAgents below. It needs no `sudo`.

It writes `/Users/agent/.config/churchmap/intake.env` (mode 0600) **once**; edit
that file instead of deleting it. Re-running the setup is safe.

## 3. Create the secret files (exact paths and variable names)

| Path | Mode | Variable | Used for |
|---|---|---|---|
| `/Users/agent/churchmap-intake/env.local` | 0600 | `SUPABASE_AUDIT_DATABASE_URL` | read-only audit/reporting tasks |
| same file | 0600 | `TAVILY_API_KEY` | optional, DeepSeek pilot search only |
| `/Users/agent/.config/churchmap/publish.env` | 0600 | `PUBLISH_DATABASE_URL` | the publisher role: production writes |

`env.local` is gitignored and is only read from the checkout; do not put the
publisher credential there. `publish.env` is read before the cycle publishes
anything. `ANALYTICS_DATABASE_URL`, `BACKEND_URL`, `CHURCHMAP_DRIVE` and
`CHURCHMAP_PRIVATE_DIR` are **not secrets** and belong in `intake.env`.

There is no `GDRIVE_*` or `R2_*` requirement for this Mac intake: it uses Google
Drive for desktop, not the Drive API, and it does not upload shadow archives.

## 4. Google Drive for desktop

1. Install **Google Drive for desktop** for macOS from
   <https://www.google.com/drive/download/>.
2. Sign in as the Google account that owns the shared `churchmap-handoff`
   folder, finish setup, and leave "Start Google Drive at login" enabled.
3. Choose either **Mirror files** or **Stream files**; both expose the same
   path. Do not pause syncing.
4. Confirm the folder appears at:

   ```text
   /Users/agent/Library/CloudStorage/GoogleDrive-<account-email>/My Drive/churchmap-handoff
   ```

   The `GoogleDrive-<account-email>` component contains the account address; use
   the exact name Finder shows. `My Drive` may be localized.
5. Verify the queue is readable:

   ```bash
   ls "/Users/agent/Library/CloudStorage/GoogleDrive-<account-email>/My Drive/churchmap-handoff"
   ```

6. Edit `/Users/agent/.config/churchmap/intake.env` and set:

   ```bash
   CHURCHMAP_DRIVE="/Users/agent/Library/CloudStorage/GoogleDrive-<account-email>/My Drive/churchmap-handoff"
   ```

   Keep the quotes: the path contains spaces. The intake takes its lock at
   `$CHURCHMAP_DRIVE/.churchmap-intake.lock` so it cannot overlap the desktop
   worker; set `CHURCHMAP_DRIVE_LOCK` if the desktop uses another lock path.

## 5. Restore private state (if the bundle exists)

The desktop worker leaves the private state at `My Drive/churchmap-private/`
(the original name was `My Drive/churchmap-private-migration/`). Restore and
rebuild:

```bash
/Users/agent/churchmap-intake/muse_handoff/restore_from_bundle.sh --dry-run
/Users/agent/churchmap-intake/muse_handoff/restore_from_bundle.sh
```

It copies only `muse_handoff/outbox`, `muse_handoff/returns`,
`analytics/dbt/seeds` and `analytics/exports`, plus the local SQLite directory
snapshot `holyhub.db` if bundled. It ignores Postgres dumps (`*.dump`, `*.sql`)
and never copies env files. It then runs `load_snapshot.py`, `build_seeds.py`
and `dbt build --full-refresh`, which is how Postgres is rebuilt: there is no
dump restore. If the bundle is absent the script exits 0 and stays ready.

## 6. Dry run, then enable for real

Without any secrets the cycle must log what is missing and exit 0:

```bash
/Users/agent/churchmap-intake/muse_handoff/intake_cycle.sh
echo $?   # must print 0
```

With the Drive path and `publish.env`, the first real cycle runs within two
hours (or immediately, from the same command). Check:

```bash
tail -n 5 /Users/agent/churchmap-private/intake.log
tail -n 3 /Users/agent/churchmap-private/intake_log.csv
launchctl print "gui/$(id -u)/com.churchmap.intake"
```

Do not disable the Windows task `ChurchMapMusePull` until the Mac has run
green for 24 hours.

## Installed LaunchAgents

| Label | File | Schedule / behavior |
|---|---|---|
| `com.churchmap.postgres` | `~/Library/LaunchAgents/com.churchmap.postgres.plist` | starts the agent-owned cluster at login (and the intake starts it if it is down) |
| `com.churchmap.intake` | `~/Library/LaunchAgents/com.churchmap.intake.plist` | `StartInterval 7200` (every 2 hours) and at login |
| `com.churchmap.caffeinate` | `~/Library/LaunchAgents/com.churchmap.caffeinate.plist` | `/usr/bin/caffeinate -s`, kept alive; prevents idle system sleep without `pmset` (no admin) |

Logs: `~/churchmap-private/intake.log`, `~/churchmap-private/intake_log.csv`,
`~/Library/Logs/churchmap-intake.out.log` (and `.err.log`), and
`~/churchmap-pg/server.log`.

For reboot survival, keep an automatic login for `agent` in
System Settings → Users & Groups → Automatically log in as. LaunchAgents load
in the user's GUI session; a Mac that stops at the login window will not start
the intake. FileVault must be unlocked at boot for automatic login to work.

The commit/push step needs a GitHub credential for `agent` (for example
`gh auth login`, or a credential helper). Without one, set
`CHURCHMAP_GIT_PUSH=0` in `intake.env` and merge the checkout manually.

## What the cycle publishes

The read-only gate (`scripts/publish_gate.py`) runs first. The cycle then
approves only sections **A, B and E** with `scripts/publish_approved.py`, checks
that the approved counts equal the independent dry-run counts, checks production
again, and only then applies. C, D and every full-review row stay unapproved for
a human/bot review. The cycle never calls `--revert`, so it never deletes a
production row. Set `CHURCHMAP_GIT_PUSH=0` in `intake.env` to stop the
commit/push step.

## If the Homebrew Postgres is unusable by agent

`/opt/homebrew` belongs to `yujunzhou`; the agent never owns it. If agent cannot
execute the binaries, install **Postgres.app** (no admin) from
<https://postgresapp.com>, then set in `intake.env`:

```bash
CHURCHMAP_PG_BIN="/Applications/Postgres.app/Contents/Versions/16/bin"
```

and re-run `setup_mac_intake.sh` (it uses the existing data directory and
re-renders the agent with that binary). Do not build Postgres from source. As a
last resort, delete `~/churchmap-pg` and let setup `initdb` again with the new
binaries, then re-run the restore.

## Optional knobs (non-secret, in `intake.env`)

| Variable | Default | Meaning |
|---|---|---|
| `CHURCHMAP_PRIVATE_DIR` | `~/churchmap-private` | logs, publish run dirs, local receipt |
| `CHURCHMAP_PG_DIR` | `~/churchmap-pg` | agent-owned Postgres data directory |
| `CHURCHMAP_PG_BIN` | Homebrew `postgresql@16/bin` | Postgres binaries |
| `CHURCHMAP_TOPUP_BELOW` | `12` | top up the Muse queue when open packages are below this |
| `CHURCHMAP_INTAKE_CMD` | unset | explicit incremental intake command, if it is not one of the auto-detected paths |
| `CHURCHMAP_GIT_PUSH` | `1` | `0` disables the commit/push step |
| `CHURCHMAP_PUBLISH_RUN_DIR` | unset | reuse an already reviewed gate run directory instead of a fresh dry run |
| `CHURCHMAP_RECEIPT` | local `intake_receipt.json` | override the gate receipt (for example a cloud `accepted.json`) |
| `BACKEND_URL` | `https://churchmap-api.onrender.com` | read-only health probe used by the publish guard |

The intake detects `muse_handoff/incremental_intake.sh`,
`muse_handoff/intake_incremental.sh`, `muse_handoff/incremental_intake.py`,
`analytics/scripts/muse_intake_incremental.sh` and
`muse_handoff/topup_queue.sh` when the desktop worker adds them; otherwise it uses the current
`muse_handoff/drive_sync.py pull` steps. For a manual pull with no WSL mount
step, run `muse_handoff/mac/pull_drive.sh`; the scheduled path is
`muse_handoff/intake_cycle.sh`.
