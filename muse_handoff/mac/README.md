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
| `pg_start.sh` | start the agent-owned cluster with `pg_ctl` if it is down |
| `pull_drive.sh` | manual pull wrapper with no mount step (uses `CHURCHMAP_DRIVE`) |
| `intake_counts.py` | counts-only status and independent A/B/E classification for the cycle |
| `launchd/*.plist.template` | Postgres at login, intake every 2 hours, `caffeinate -s` |
| `../intake_cycle.sh` | the unattended cycle (lock, pull, dbt, gate, A/B/E, top-up, log, commit) |
| `../restore_from_bundle.sh` | copy private state from Drive and rebuild Postgres with dbt |

## What runs where

* **Postgres**: agent-owned data directory `~/churchmap-pg`, binaries from
  Homebrew `postgresql@16`, listening only on `127.0.0.1:5433`, trust auth on
  loopback. `launchd` starts it at login; `intake_cycle.sh` starts it if needed.
* **Analytics**: `analytics/.venv` + `dbt build --full-refresh
  --vars "{as_of_date: <today in America/Los_Angeles>}"`.
* **Muse queue**: `CHURCHMAP_DRIVE` (Google Drive for desktop path). The cycle
  takes `$CHURCHMAP_DRIVE/.churchmap-intake.lock`; if that cannot be created it
  falls back to `$CHURCHMAP_PRIVATE_DIR/.intake.lock`.
* **Publish**: read-only gate, then only sections A/B/E, after an independent
  count check and a second production check. Full-review rows are never
  approved by this cycle. No `--revert` path is called.

## Recovery

1. A skipped cycle says why in `~/churchmap-private/intake.log`:
   `drive-unset`, `drive-missing`, `venv-missing`, `postgres-missing`,
   `publish-secret-missing`. Each is an owner task, not a crash.
2. If Postgres does not start, inspect `~/churchmap-pg/server.log`, then run
   `muse_handoff/mac/pg_start.sh` manually.
3. If dbt fails, `analytics/dbt/target/run_results.json` and the tail of
   `intake.log` identify the model/test; nothing is published for that cycle.
4. If the private bundle changes, re-run `restore_from_bundle.sh --force` and
   then `dbt build --full-refresh`; never restore a Postgres dump.
5. To stop the schedule:

   ```bash
   launchctl bootout "gui/$(id -u)/com.churchmap.intake"
   launchctl bootout "gui/$(id -u)/com.churchmap.caffeinate"
   ```

   and remove the corresponding `~/Library/LaunchAgents/*.plist` files.

## Limits

The setup scripts do not install Homebrew, Google Drive for desktop or the
secrets. They cannot add a `pmset` rule (that needs admin); `caffeinate -s` is
the supported no-admin alternative and only prevents idle sleep while the Mac is
on AC power. Keep the Mac mini on a UPS or accept that a power cut pauses the
cycle until login. LaunchAgents need a GUI login session, so enable automatic
login for `agent` and unlock FileVault at boot.
