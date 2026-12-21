# Mac mini Muse intake

This directory holds the agent-run, no-sudo setup for the always-on intake at
`/Users/agent/churchmap-intake`. The owner checklist is
[`OWNER_TODO.md`](../../OWNER_TODO.md); this file is the short architecture and
recovery note.

## Files

| File | Purpose |
|---|---|
| `setup_owner_brew.sh` | owner-only, as `yujunzhou`: install `postgresql@16`, print `PG_BIN` |
| `setup_mac_intake.sh` | as `agent`: clone, venv, `initdb`, role/database, LaunchAgents, config/missing summary |
| `rclone_drive.sh` | headless Drive transport and remote lock: `pull`, `push`, `lock-status`, `lock-acquire`, `lock-release` |
| `install_daemons.sh` | as `yujunzhou` with `sudo`: convert the three LaunchAgents to system LaunchDaemons (`UserName=agent`) |
| `pg_start.sh` | start the agent-owned cluster with `pg_ctl` if it is down |
| `pull_drive.sh` | manual queue pull using `CHURCHMAP_DRIVE`; with rclone run `rclone_drive.sh pull` first, then the cycle |
| `intake_counts.py` | counts-only status and independent A/B/E classification for the cycle |
| `launchd/*.plist.template` | Postgres at login, intake every 2 hours, `caffeinate -s` |
| `../intake_cycle.sh` | the unattended cycle (lock, rclone pull, dbt, gate, A/B/E, top-up, rclone push, log; no git commit/push) |
| `rebuild_sidecar.sh` | build the sidecar from the Drive private store: seeds linked in place, returns/outbox/exports restored, snapshot to `holyhub.db`, `build_seeds`, `load_snapshot.py`, dbt |
| `../restore_from_bundle.sh` | old checkout-bundle restore; delegates the private-store layout to `rebuild_sidecar.sh` |

## What runs where

* **Postgres**: agent-owned data directory `~/churchmap-pg`, binaries from
  Homebrew `postgresql@16`, listening only on `127.0.0.1:5433`, trust auth on
  loopback. `launchd` starts it at boot/login; `intake_cycle.sh` starts it if
  needed. Client tools (`pg_isready`, psycopg, dbt) use the cluster's Unix
  socket on macOS, which avoids a launchd TCP stall; see `OWNER_TODO.md`.
  The LaunchAgent sets `LC_ALL=LANG=en_US.UTF-8` and writes its stdout/stderr
  to `~/Library/Logs/churchmap-postgres.{out,err}.log`; launchd refuses log
  paths on `/Volumes/data` with `EX_CONFIG 78`.
* **Analytics**: `analytics/.venv` + `dbt build --full-refresh
  --vars "{as_of_date: <today in America/Los_Angeles>}"`.
* **Muse queue, headless (recommended)**: with `CHURCHMAP_RCLONE_REMOTE` set,
  `intake_cycle.sh` sets `CHURCHMAP_DRIVE` to `CHURCHMAP_DRIVE_MIRROR`
  (default `/Volumes/data/code/churchmap-drive/churchmap-handoff`), takes the
  remote lock, runs `rclone_drive.sh pull` before the cycle, and runs
  `rclone_drive.sh push` after publish and top-up. `pull` copies `returns/` and
  `status.csv` down; `push` copies `outbox/`, `status.csv`,
  `README_FOR_MUSE.md`, `reference/` and `feedback/` up.
* **Muse queue, Google Drive for desktop**: without a remote, `CHURCHMAP_DRIVE`
  is the mounted folder and the old local lock is used unchanged.
  Unopened files there are File Provider placeholders ("dataless"); launchd
  starts jobs with materialization disabled, so reads return `EDEADLK`.
  `muse_handoff/dataless_io.py` sets `IOPOL_MATERIALIZE_DATALESS_FILES_ON` for
  the process; the shell entry points re-exec through
  `muse_handoff/mac/apply_io_policy.py` first so the whole process tree
  inherits it.
* **Publish**: read-only gate, then only sections A/B/E, after an independent
  count check and a second production check. Full-review rows are never
  approved by this cycle. No `--revert` path is called.

## The shared overlap lock

`$CHURCHMAP_RCLONE_REMOTE/.churchmap-intake.lock` (or
`$CHURCHMAP_DRIVE/.churchmap-intake.lock` without rclone) is a text file:

```text
version=1
state=held
host=<hostname>
started_at=<UTC ISO 8601>
epoch=<unix seconds>
pid=<pid>
```

The Mac reads and writes it with `rclone lsf` / `rclone rcat`; the Windows/WSL
`drive_pull_hourly.sh` reads and writes the same file from the mounted `G:`
folder. A `held` lock from another host is respected for
`CHURCHMAP_INTAKE_LOCK_TTL` seconds (default 10800, three hours). A lock from
the same host, an old lock, or `state=released` is reclaimable. Release
overwrites the file with `state=released`; nothing is ever deleted. The rclone
transfer itself never runs `sync`, `delete`, `purge` or `move`, so it cannot
remove returns or packages from Drive.

The filesystem helper (`muse_handoff/intake_lock.sh`) serializes its acquire and
release decisions through a short-lived sibling `.mutex` directory and adds a
per-acquisition `token=` to the file. It releases only when that token still
matches, so a stale owner cannot overwrite a lock another writer reclaimed.

## LaunchDaemons (no GUI login)

`install_daemons.sh` reads the rendered plists in
`/Users/agent/Library/LaunchAgents`, adds `UserName=agent`, installs
`root:wheel` `0644` copies in `/Library/LaunchDaemons`, boots them into the
system domain, and moves the old agent plists to `LaunchAgents/disabled/`.
Run it once as `yujunzhou`:

```bash
sudo bash /Users/agent/churchmap-intake/muse_handoff/mac/install_daemons.sh
```

It is idempotent and reloads the same three labels. A boot-time daemon removes
the GUI-login requirement, but FileVault still has to be unlocked before the
data volume is readable. To revert, see `OWNER_TODO.md`.

## Recovery

1. A skipped cycle says why in `~/churchmap-private/intake.log`:
   `drive-unset`, `drive-missing`, `venv-missing`, `postgres-missing`,
   `publish-secret-missing`, `rclone-missing`, `rclone-wrapper-missing`,
   `mirror-unwritable`, `remote-lock-held`, `rclone-lock-failed`,
   `rclone-pull-failed` or `rclone-push-failed`. Each is an owner task (or a
   held lock), not a crash.
   Three consecutive `pull-failed` rows in
   `~/churchmap-private/intake_log.csv` open one issue in the repository
   (`churchmap-intake: scheduled pull failing`); later failures update that
   issue and the first `ok` cycle closes it.
2. A held remote lock means another host is inside its cycle. Wait for it to
   release, or after three hours the next run reclaims it. Inspect with
   `rclone cat gdrive:churchmap-handoff/.churchmap-intake.lock`.
3. If Postgres does not start, inspect `~/churchmap-pg/server.log` and
   `~/Library/Logs/churchmap-postgres.err.log`, then run
   `muse_handoff/mac/pg_start.sh` manually.
4. If dbt fails, `analytics/dbt/target/run_results.json` and the tail of
   `intake.log` identify the model/test; nothing is published for that cycle.
5. If the private store changes, pull it (`rclone_drive.sh pull` when
   `CHURCHMAP_RCLONE_PRIVATE_REMOTE` is set), re-run
   `muse_handoff/mac/rebuild_sidecar.sh --force`, then
   `dbt build --full-refresh`; never restore a Postgres dump.
6. To stop the GUI agents:

   ```bash
   launchctl bootout "gui/$(id -u)/com.churchmap.intake"
   launchctl bootout "gui/$(id -u)/com.churchmap.caffeinate"
   ```

   and remove the corresponding `~/Library/LaunchAgents/*.plist` files. For the
   daemons: `sudo launchctl bootout system/com.churchmap.intake` (and the other
   two labels).

## Limits

The setup scripts do not install Homebrew, rclone or Google Drive for desktop
and never read a token. The owner runs `brew install rclone`, `rclone authorize`
on a browser machine and `rclone config create` on the Mac; the token stays in
`~/.config/rclone/rclone.conf` (0600) and is never committed or logged. The
scripts cannot add a `pmset` rule (that needs admin); `caffeinate -s` is the
supported no-admin alternative and only prevents idle sleep while the Mac is on
AC power. Keep the Mac mini on a UPS or accept that a power cut pauses the cycle
until boot. LaunchAgents need a GUI login session; `install_daemons.sh` is the
headless option. FileVault must be unlocked at boot in either case.
