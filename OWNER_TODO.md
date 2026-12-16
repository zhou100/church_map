# Owner TODO: Muse intake on the Mac mini

The hourly Windows/WSL pull stays; it now also checks the shared Drive lock so
it cannot overlap the Mac. This is the parallel, always-on intake at
`/Users/agent/churchmap-intake`, running from `main` with a launchd schedule.
Complete these steps in order; each one prints what is still missing.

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
anything. `ANALYTICS_DATABASE_URL`, `BACKEND_URL`, `CHURCHMAP_RCLONE_REMOTE`,
`CHURCHMAP_DRIVE`, `CHURCHMAP_PG_SOCKET` and `CHURCHMAP_PRIVATE_DIR` are **not
secrets** and belong in `intake.env`.

There is no `GDRIVE_*` or `R2_*` requirement for this Mac intake. The rclone
token lives in `~/.config/rclone/rclone.conf`, not in an environment variable,
and the intake does not upload shadow archives.

## 4. Reach the Drive queue headlessly with rclone

Google Drive for desktop needs a browser sign-in in a GUI session. On a Mac
administered only over SSH, use **rclone** instead. It keeps a local mirror of
the shared folder and moves files with `rclone copy` only; the intake never runs
`sync`, `delete` or `purge`.

1. On the Mac, as **yujunzhou** (the Homebrew owner), install rclone once:

   ```bash
   brew install rclone
   ```

2. On a machine with a browser (for example the Windows desktop), run:

   ```bash
   rclone authorize "drive"
   ```

   Sign in as the Google account that owns `churchmap-handoff`, approve access,
   and copy the token JSON it prints. Treat that JSON like a password: never put
   it in a chat, a commit, an issue or a log.

3. On the Mac, as **agent**, create the remote with the token (keep the single
   quotes; paste the JSON inside them):

   ```bash
   rclone config create gdrive drive scope=drive config_token='<paste the JSON>'
   ```

   The interactive equivalent is `rclone config`: new remote `gdrive`, storage
   `drive`, scope `drive`, auto-config `n`, then paste the token. Either way the
   token is written to `~/.config/rclone/rclone.conf` (mode 0600); that file is
   never committed and the intake never prints it.

4. Test the remote before touching the intake:

   ```bash
   rclone lsd gdrive:
   rclone lsf gdrive:churchmap-handoff
   ```

   The second command should list `status.csv`, `outbox/`, `returns/` and the
   other queue entries.

5. Edit `/Users/agent/.config/churchmap/intake.env` and set:

   ```bash
   CHURCHMAP_RCLONE_REMOTE="gdrive:churchmap-handoff"
   CHURCHMAP_DRIVE_MIRROR="/Volumes/data/code/churchmap-drive/churchmap-handoff"
   # optional: the private bundle, read into the mirror's sibling folder
   CHURCHMAP_RCLONE_PRIVATE_REMOTE="gdrive:churchmap-private"
   ```

   `CHURCHMAP_DRIVE_MIRROR` is created on the first cycle. The intake then uses
   the mirror as `CHURCHMAP_DRIVE`; do not also set `CHURCHMAP_DRIVE` to the
   Google Drive for desktop path. `rclone_drive.sh pull` copies `returns/` and
   `status.csv` down, and `push` copies `outbox/`, `status.csv`,
   `README_FOR_MUSE.md`, `reference/` and `feedback/` up.

6. Run one manual transport check:

   ```bash
   /Users/agent/churchmap-intake/muse_handoff/mac/rclone_drive.sh pull
   /Users/agent/churchmap-intake/muse_handoff/mac/rclone_drive.sh push
   ```

   Then inspect the queue with `rclone lsf gdrive:churchmap-handoff` again.

### The overlap lock

Both workers use the same file in the shared folder:
`$CHURCHMAP_RCLONE_REMOTE/.churchmap-intake.lock` (or
`$CHURCHMAP_DRIVE/.churchmap-intake.lock` for Google Drive for desktop). It holds
the host and a Unix timestamp, refreshes a heartbeat while the cycle logs progress,
and goes stale after three hours without progress (`CHURCHMAP_INTAKE_LOCK_TTL`).
The Mac writes it through `rclone rcat`; the
Windows/WSL pull (`muse_handoff/drive_pull_hourly.sh`) reads and writes the same
name from the mounted `G:` folder. Releasing overwrites it with
`state=released`; the file is never deleted. If a run is killed, the other host
waits at most three hours, or you can overwrite the file with a released marker:

```bash
printf 'version=1\nstate=released\nhost=manual\nepoch=%s\n' "$(date -u +%s)" \
  | rclone rcat gdrive:churchmap-handoff/.churchmap-intake.lock
```

On the filesystem path, `muse_handoff/intake_lock.sh` serializes acquire and
release decisions through a short-lived sibling `.mutex` directory and records
a per-acquisition `token=`. Release only overwrites the file while that token
still matches, so an old owner cannot release a lock another writer reclaimed.

### Alternative: Google Drive for desktop

Use this only when a GUI login session is available on the Mac. Install it from
<https://www.google.com/drive/download/>, sign in to the same Google account,
keep syncing on, and set `CHURCHMAP_DRIVE` to the folder under
`/Users/agent/Library/CloudStorage/GoogleDrive-<account-email>/My Drive/`. Keep
the quotes because the path contains spaces, and do **not** set
`CHURCHMAP_RCLONE_REMOTE` at the same time. The headless rclone path takes
precedence if both are configured.

## 5. Build the sidecar from the private store

The desktop keeps private data at `My Drive/churchmap-private/`. Its layout is
`seeds/`, `registries/`, `124-analytics/` (the sanitized
`churches-snapshot.db` that becomes `raw.churches`, plus the `returns/`,
`outbox/` and `exports/` trees that `build_seeds` needs), `123/`, `127/`, `133/`
and the `muse-pools-*` / `publish-*` archives. This is not the old checkout
bundle, so a fresh Mac uses the rebuild script:

```bash
/Users/agent/churchmap-intake/muse_handoff/mac/rebuild_sidecar.sh
```

With rclone, pull the private remote first (`rclone_drive.sh pull` copies it next
to the mirror), then point at that folder:

```bash
/Users/agent/churchmap-intake/muse_handoff/mac/rebuild_sidecar.sh \
  --from /Volumes/data/code/churchmap-drive/churchmap-private
```

It links the store's five private seeds into `analytics/dbt/seeds` without copying
them, adopts the store's current `muse_manifest.csv` when the checkout's is
older, installs `124-analytics/churches-snapshot.db` as the gitignored
`holyhub.db`, restores `124-analytics/{returns,outbox,exports}` locally, and runs
`load_snapshot.py` plus `dbt build --full-refresh` over the cluster's Unix socket
from the store's prebuilt seeds. `--rebuild-seeds` regenerates those seeds from
the restored returns first (the intake cycle already does that after a delivery).
It is idempotent; `--dry-run` prints the plan and `--no-build` stages files
without Postgres.

The old `restore_from_bundle.sh` still handles an old checkout bundle and
delegates this private-store layout to the rebuild script. It ignores Postgres
dumps (`*.dump`, `*.sql`) and never copies env files.

## 6. Dry run, then enable for real

Without any secrets the cycle must log what is missing and exit 0:

```bash
/Users/agent/churchmap-intake/muse_handoff/intake_cycle.sh
echo $?   # must print 0
```

With `CHURCHMAP_RCLONE_REMOTE` (or `CHURCHMAP_DRIVE`) and `publish.env`, the
first real cycle runs within two hours (or immediately, from the same command).
Check:

```bash
tail -n 5 /Users/agent/churchmap-private/intake.log
tail -n 3 /Users/agent/churchmap-private/intake_log.csv
launchctl print "gui/$(id -u)/com.churchmap.intake"       # LaunchAgent
sudo launchctl print system/com.churchmap.intake          # LaunchDaemon
```

Do not disable the Windows task `ChurchMapMusePull` until the Mac has run
green for 24 hours.

## Installed LaunchAgents

| Label | File | Schedule / behavior |
|---|---|---|
| `com.churchmap.postgres` | `~/Library/LaunchAgents/com.churchmap.postgres.plist` | starts the agent-owned cluster at login (and the intake starts it if it is down) |
| `com.churchmap.intake` | `~/Library/LaunchAgents/com.churchmap.intake.plist` | `StartInterval 7200` (every 2 hours) and at login |
| `com.churchmap.caffeinate` | `~/Library/LaunchAgents/com.churchmap.caffeinate.plist` | `/usr/bin/caffeinate -s`, kept alive; prevents idle system sleep without `pmset` (no admin) |

To refresh one agent without reloading the others (reloading intake runs a
cycle immediately because it has `RunAtLoad`):

```bash
APP_HOME=/Volumes/data/code/churchmap-intake
CHURCHMAP_HOME=$APP_HOME \
  CHURCHMAP_PG_DIR=/Volumes/data/code/churchmap-pg \
  CHURCHMAP_PG_BIN=/opt/homebrew/opt/postgresql@16/bin \
  bash "$APP_HOME/muse_handoff/mac/setup_mac_intake.sh" --postgres-only
CHURCHMAP_HOME=$APP_HOME bash "$APP_HOME/muse_handoff/mac/setup_mac_intake.sh" --intake-only
```

Logs: `~/churchmap-private/intake.log`, `~/churchmap-private/intake_log.csv`,
`~/Library/Logs/churchmap-intake.out.log` (and `.err.log`),
`~/Library/Logs/churchmap-postgres.out.log` (and `.err.log`), and
`~/churchmap-pg/server.log`. The Postgres LaunchAgent runs with
`LC_ALL=LANG=en_US.UTF-8`; without a valid locale the postmaster aborts with
"postmaster became multithreaded during startup".

## Optional: LaunchDaemons (no GUI login)

LaunchAgents only load inside `agent`'s GUI login session. On an SSH-only Mac,
run this once as **yujunzhou** with `sudo`:

```bash
sudo bash /Users/agent/churchmap-intake/muse_handoff/mac/install_daemons.sh
```

It converts the three rendered plists to `/Library/LaunchDaemons`, adds
`UserName=agent` (the jobs still run as agent, not root), installs them
`root:wheel` `0644`, loads them into the system domain, and moves the old
LaunchAgents to `~/Library/LaunchAgents/disabled/` so the same job cannot run
twice. Re-running is safe; it refreshes and reloads the same three daemons.
Verify with:

```bash
sudo launchctl print system/com.churchmap.intake
ls -l /Library/LaunchDaemons/com.churchmap.*.plist
sudo tail -n 5 /Users/agent/churchmap-private/intake.log
```

To revert to the GUI agents:

```bash
sudo launchctl bootout system/com.churchmap.intake
sudo rm /Library/LaunchDaemons/com.churchmap.*.plist
sudo mv /Users/agent/Library/LaunchAgents/disabled/*.plist \
        /Users/agent/Library/LaunchAgents/
```

then re-run `setup_mac_intake.sh` as agent. If a conversion stops a cycle with
SIGTERM, the remote rclone lock is stale after three hours and a leftover
`~/churchmap-private/.intake.lock.d` can be removed after checking that its
`pid` is gone.

Without LaunchDaemons, keep an automatic login for `agent` in System Settings →
Users & Groups → Automatically log in as. LaunchAgents load in the user's GUI
session; a Mac that stops at the login window will not start the intake.
**FileVault must be unlocked at boot either way**: LaunchDaemons remove the GUI
login requirement, not the encrypted-volume unlock.

The cycle does not commit or push: generated seeds are gitignored and rebuilt by
`build_seeds.py` (the manifest also lives in the private Drive store), while the
counts summary is `intake_log.csv` in that store. Keep the checkout aligned with
`origin/main` by pulling main manually when a PR merges.

## What the cycle publishes

The read-only gate (`scripts/publish_gate.py`) runs first. The cycle then
approves only sections **A, B and E** with `scripts/publish_approved.py`, checks
that the approved counts equal the independent dry-run counts, checks production
again, and only then applies. Section E holds only labels that keep a church on
the site (`in_scope`, `in_scope_labeled` or `pending`); a label that would hide
one needs approval by name. A directory church's fill from no label to a visible
label stays in section E with no `d1_write` reason and counts towards the 200-row
limit; only a fill to `pending` is exempt from that limit. A `scope_status`
replacement, a fill to a hiding label, every `display_tradition` write or a D-1
write by a new church is set aside row by row (reason `d1_write`, listed in
`rows.json` as `d1_held`) and also needs approval by name. C, D and every
full-review row stay unapproved for a human/bot review. The cycle never calls
`--revert`, so it never deletes a production row.

## If a launchd intake run hangs on Postgres

The LaunchAgent runs in the `gui` session. On macOS a loopback TCP connect from
there can stall for minutes on Local Network privacy, even when
`pg_isready -h 127.0.0.1 -p 5433` answers instantly over SSH. The intake
therefore uses the cluster's Unix socket (started with `-k $CHURCHMAP_PG_DIR`)
for its client connections. The server still listens on `127.0.0.1:5433` only.

New installs from `setup_mac_intake.sh` already write `CHURCHMAP_PG_SOCKET` and
leave `ANALYTICS_PGHOST`/`ANALYTICS_DATABASE_URL` unset. For an **existing**
install, comment those two TCP client settings out so the socket default wins.
One line, macOS `sed`:

```bash
sed -i '' -E 's/^(ANALYTICS_DATABASE_URL|ANALYTICS_PGHOST)=/#\1=/' ~/.config/churchmap/intake.env
```

Then set the socket directory explicitly (use the same path as
`CHURCHMAP_PG_DIR`; on this Mac it is `/Volumes/data/code/churchmap-pg`):

```bash
printf 'CHURCHMAP_PG_SOCKET="/Volumes/data/code/churchmap-pg"\n' >> ~/.config/churchmap/intake.env
```

Alternatively keep both variables and set them to the socket form instead:

```bash
ANALYTICS_PGHOST="/Volumes/data/code/churchmap-pg"
ANALYTICS_DATABASE_URL="postgresql://analytics@/churchmap_analytics?host=/Volumes/data/code/churchmap-pg&port=5433"
```

Reload the agent and read the log:

```bash
launchctl kickstart -k "gui/$(id -u)/com.churchmap.intake"
tail -n 20 ~/churchmap-private/intake.log
```

A healthy cycle logs `pg: using Unix socket ...` plus one `step <name>:` line
per step (pull, preflight, pg, ingest, dbt, publish, topup); if it ever hangs,
the last step line names where. Every `pg_isready` and database probe is bound
by `-t 3` and a shell watchdog, so a stall now ends in a logged skip such as
`postgres-missing` instead of minutes of silence. Confirm the server itself did
not move off loopback:

```bash
/opt/homebrew/opt/postgresql@16/bin/psql -h /Volumes/data/code/churchmap-pg -p 5433 \
  -d postgres -Atc "show listen_addresses; show unix_socket_directories"
```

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
| `CHURCHMAP_RCLONE_REMOTE` | unset | headless Drive root, for example `gdrive:churchmap-handoff`; when set, the intake uses the mirror instead of Google Drive for desktop |
| `CHURCHMAP_RCLONE_PRIVATE_REMOTE` | unset | optional `gdrive:churchmap-private`; `pull` copies it next to the mirror for `restore_from_bundle.sh` |
| `CHURCHMAP_DRIVE_MIRROR` | `/Volumes/data/code/churchmap-drive/churchmap-handoff` | local mirror that becomes `CHURCHMAP_DRIVE` when rclone is configured |
| `CHURCHMAP_INTAKE_LOCK_TTL` | `10800` (3 hours) | seconds without a cycle heartbeat before the shared `.churchmap-intake.lock` is treated as stale |
| `CHURCHMAP_RCLONE_BIN` | `rclone` | rclone executable |
| `CHURCHMAP_PG_DIR` | `~/churchmap-pg` | agent-owned Postgres data directory |
| `CHURCHMAP_PG_SOCKET` | macOS: `CHURCHMAP_PG_DIR` when it holds `.s.PGSQL.<port>`; unset elsewhere | Unix socket directory for `pg_isready`, psycopg and dbt client connections; the server still listens on `127.0.0.1` only |
| `CHURCHMAP_PG_BIN` | Homebrew `postgresql@16/bin` | Postgres binaries |
| `CHURCHMAP_PG_START_TIMEOUT` | `30` | seconds before a hung `pg_ctl start` is stopped and the cycle skips to the next run |
| `CHURCHMAP_TOPUP_BELOW` | `12` | top up the Muse queue when open packages are below this |
| `CHURCHMAP_INTAKE_CMD` | unset | explicit incremental intake command, if it is not one of the auto-detected paths |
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
