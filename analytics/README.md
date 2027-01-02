# ChurchMap analytics sidecar (dbt)

A small, tested analytics layer that explains the product numbers (plan §7–8 in
`churchmap_data_quality_dbt_plan.md`). The local path reads a sanitized SQLite snapshot plus seeds built from Muse returns.
The optional cloud path reads only a restricted PostgreSQL snapshot view and writes
only a fresh disposable loopback Postgres job database; it never publishes facts.
Cross-run acceptance metadata lives in private R2, not production Supabase.

```
holyhub.db (local SQLite snapshot) ──load_snapshot.py──▶ raw.churches ─┐
muse_handoff/returns/*.csv (gitignored) ──build_seeds.py──▶ seeds/*.csv ─┼─▶ dbt build ─▶ marts
denomination_scope.csv, fact_holds.csv (hand-maintained)                ─┘
```

## Cloud snapshot and dbt (weekly workflow)

[`.github/workflows/analytics.yml`](../.github/workflows/analytics.yml) runs weekly
and on dispatch: it restores the private inputs from R2, rebuilds the seeds, captures
the read-only production snapshot, builds dbt in a disposable database and writes
the public aggregate served by `GET /api/coverage`. See the
[cloud ingestion runbook](../docs/plans/analytics_cloud_snapshot.md) for the first
baseline, private inputs, conditional R2 state and failure handling. It never
publishes facts or writes production.

## Run it

```bash
# 1. One-time: tools and a local Postgres cluster (no Docker needed)
python3 -m venv analytics/.venv && analytics/.venv/bin/pip install -r analytics/requirements.txt
/usr/lib/postgresql/14/bin/initdb -D analytics/.pgdata -U analytics --auth=trust -E UTF8
/usr/lib/postgresql/14/bin/pg_ctl -D analytics/.pgdata -o "-p 5433 -k $PWD/analytics/.pgdata -c listen_addresses=localhost" -l analytics/.pgdata/server.log start
createdb -h localhost -p 5433 -U analytics churchmap_analytics

# 2. Load the snapshot and rebuild seeds. muse_results / muse_candidates / quality_reviews
#    are gitignored (public repo; Muse terms pending): they need muse_handoff/returns/ locally.
analytics/.venv/bin/python analytics/scripts/load_snapshot.py
python3 analytics/scripts/build_seeds.py

# 3. Re-verify cited excerpts against their pages (network; polite, robots-aware, never Facebook)
analytics/.venv/bin/python analytics/scripts/recheck_sources.py muse_handoff/returns/results_current.csv
python3 analytics/scripts/build_seeds.py   # picks up returns/recheck/results_current.csv as source_checks

# 4. Build models and run all tests
DBT_PROFILES_DIR=analytics/dbt analytics/.venv/bin/dbt build --project-dir analytics/dbt --full-refresh  # seeds are small; refresh picks up new columns
```

The project macro `analytics/dbt/macros/reset_csv_table.sql` keeps
`--full-refresh` from dropping a seed table `CASCADE` (and the dependent view
layer with it) when the seed columns and configured types are unchanged; only a
real seed schema change takes the drop/recreate path.

## Ingesting a Muse return

```bash
analytics/scripts/muse_intake.sh results_C.csv new_candidates_C.csv --received-at <UTC time received>
```

The intake script runs six steps:

1. Validate. It stops on errors, which go back to Muse.
2. Re-check the cited sources.
3. Rebuild the seeds.
4. Probe name-only/blank official websites (optional, time-limited; a failure or timeout is logged and never stops intake).
5. Rebuild the seeds with any new website verifications.
6. Run `dbt build`.

### Through the shared Drive queue

From round 7 on, work moves through a Google Drive folder that Muse reads and writes. Google Drive for desktop mirrors it at `/mnt/g/My Drive/churchmap-handoff`; override with `CHURCHMAP_DRIVE`. The protocol Muse follows is [`muse_handoff/drive/README_FOR_MUSE.md`](../muse_handoff/drive/README_FOR_MUSE.md).

```bash
python3 muse_handoff/drive_sync.py new-discovery --title "Marin County" --state CA --cities "San Rafael=25,Novato=20"
python3 muse_handoff/drive_sync.py new-recheck --title "Unresolved congregations"   # brief section A again, 100 per package; rows replace the earlier ones by candidate_ref
python3 muse_handoff/drive_sync.py publish WP-0003    # after reading its TASK.md
python3 muse_handoff/drive_sync.py pull               # validate, re-check and ingest finished packages, rebuild
python3 muse_handoff/drive_sync.py status
```

The bulk queue (issue #145 §4) is built by
[`muse_handoff/build_bulk_queue.py`](../muse_handoff/build_bulk_queue.py): the top-20 metros from
`backend/data/metro_demand.json` first, ordered by evidence likelihood inside each metro,
staggered across metros, then the remaining places by the church count of their `(state, city)`
group (the metro seed stops at 20) with the small-town tail last. It creates local `outbox/WP-xxxx/`
packages.

All remaining verification is queued and **published** from the 2026-12-12 build: **WP-0355–WP-1039,
685 packages / 102,362 rows** (102,324 no-website directory records and 38 re-checks; the earlier
packages — websites, contact-only, Facebook leads and discovery — are already queued or ingested).
The owner measured Muse at 3,700 rows/hour with four 150-row verify packages in flight, so the
whole queue is on Drive; the small rolling window is retired. `muse_handoff/topup_queue.sh` stays
as the safety valve if the queue is ever held back or a hard Drive/Muse limit appears; its default
window is now 130,000 open rows (~1.5 days at 3,700/hour):

```bash
muse_handoff/topup_queue.sh              # fill a window (default 130,000 open rows)
muse_handoff/topup_queue.sh --dry-run    # show what it would publish, change nothing
MUSE_OPEN_ROWS_TARGET=150000 muse_handoff/topup_queue.sh
```

### Incremental intake

`drive_sync.py pull` is incremental: it processes only packages whose `DONE.md` has not been handled
yet, so it can run every 2–4 hours instead of once a day. Every writer (the desktop hourly pull,
the Mac `intake_cycle.sh` and this wrapper) takes the same shared Drive lock,
`$CHURCHMAP_DRIVE/.churchmap-intake.lock`, before touching `status.csv` or the registries; a caller
that already holds it exports `CHURCHMAP_LOCK_HELD=1`. The wrapper starts the local Postgres and
runs one pass:

```bash
muse_handoff/intake_incremental.sh                    # pull + re-check + rebuild + geocode
muse_handoff/intake_incremental.sh --max-packages 40  # bounded pass, run again for the rest
muse_handoff/intake_incremental.sh --no-geocode       # skip the Census step
```

The source re-check runs at `CHURCHMAP_RECHECK_HOSTS` distinct hosts in parallel (default 48),
still one request per host every 2 s, and `pull` re-checks every new delivery in one batched pass.
Measured 2026-12-12: 600 rows in 73 s (~29k rows/hour); validation ~0.05 s per 150-row file. The
intake dbt build now excludes the two slow full-coverage assertions (`--exclude tag:slow`) and
takes ~72 s instead of ~11 min; run the full build nightly with
[`muse_handoff/nightly_dbt.sh`](../muse_handoff/nightly_dbt.sh).

`drive_sync.rebuild()` runs `probe_websites.py` between the two `build_seeds.py` calls with
`CHURCHMAP_WEBSITE_PROBE_TIMEOUT` (default 600 s). A failed or timed-out probe leaves the previous
website probe receipt in place and the rebuild continues, so P4 runs on the Mac/desktop intake
without ever stopping ingestion. The manual `analytics/scripts/muse_intake.sh` has the same
time-limited probe step.

### Duplicate rows

The dbt duplicate match
([`mart_new_congregation_directory_matches`](dbt/models/marts/mart_new_congregation_directory_matches.sql))
sets a matched candidate aside from `mart_new_congregations`, `mart_publish_new` and
`mart_language_supply`, so one bad duplicate never stops a pull or reaches publication while the
rest of the build continues. After each
build, [`analytics/scripts/dedup_review.py`](../analytics/scripts/dedup_review.py) routes its
findings: exact pairs (same normalized name + verified/directory/published address) go to
`dedup_auto.csv`, which `build_seeds.py` merges into `CANDIDATE_DUPLICATES` automatically; Census-only
matches go to `duplicate_review_queue.csv` in the private store for a human. `save_status` also
merges with the on-disk registry (temp file + rename), so a stale pull snapshot cannot drop rows.

The DeepSeek verifier harness ([`scripts/deepseek_pilot/`](../scripts/deepseek_pilot/README.md))
is **standby only**: the owner decision of 2026-12-12 sends all church verification to Muse and
drops the DeepSeek and agy bulk lanes. Keep the harness in place for an emergency or a
measurement, do not publish its scratch output, and do not run it as a production lane.

### Private store on Google Drive

Owner decision 2026-12-12: the private data lives permanently at `My Drive/churchmap-private/` on
the Google Drive mirrored at `/mnt/g`, **outside** `churchmap-handoff` so Muse cannot read it.
Layout:

- `123/`, `127/`, `133/`, `muse-pools-*/` — the moved `~/churchmap-private` inputs;
- `seeds/` — the private dbt seeds (`muse_results.csv`, `muse_candidates.csv`, `source_checks.csv`, `check_history.csv`,
  `quality_reviews.csv`, `geocodes.csv`) plus the generated public seeds
  (`muse_manifest.csv`, `dedup_candidates.csv`); the repo copies are gitignored and rebuilt by
  `build_seeds.py` (the manifest generation is also published to the store);
- `registries/` — `status.csv`, `received.csv`, `dispatch_history.jsonl`, `manifests/`;
- `124-analytics/churches-snapshot.db` — sanitized Churches-only SQLite for `raw.churches`, with a
  `churches-snapshot.json` bytes/sha256 receipt; `124-analytics/` also holds the restore receipts
  and the `returns/`, `outbox/` and `exports/` trees that `build_seeds.py` reads;
- `MANIFEST.txt`; the shared writer lock is `churchmap-handoff/.churchmap-intake.lock`.

[`muse_handoff/private_env.sh`](../muse_handoff/private_env.sh) exports the paths:

- `CHURCHMAP_DRIVE` — the Muse handoff folder (`churchmap-handoff`);
- `CHURCHMAP_PRIVATE_DIR` — the private root (the Drive folder; the Mac worker reads this name);
- `CHURCHMAP_SEEDS_DIR` — the private dbt seeds dir (default: the repo seeds dir, symlinked);
- `CHURCHMAP_REGISTRY_DIR` — the registry dir holding `status.csv` / `received.csv`.

`CHURCHMAP_PRIVATE_DIR` defaults to an explicit value, then `CHURCHMAP_PRIVATE_DRIVE`, then
`$HOME/Library/CloudStorage/GoogleDrive-*/My Drive/churchmap-private` on macOS, then the sibling of
`CHURCHMAP_DRIVE`. `drive_sync.py` and `build_seeds.py` honor the seed and registry variables; on
the desktop the private seed and registry files are symlinks into the Drive store, so the
historical repo paths keep working. The local analytics Postgres is rebuilt from the seeds with
`dbt build --full-refresh`, so no pg_dump is kept.

A fresh Mac rebuilds the sidecar with
[`muse_handoff/mac/rebuild_sidecar.sh`](../muse_handoff/mac/rebuild_sidecar.sh): it links the
store's six private seeds into `analytics/dbt/seeds` in place, installs
`124-analytics/churches-snapshot.db` as the gitignored `holyhub.db`, restores the store's
`returns/`, `outbox/` and `exports/`, and runs `dbt build --full-refresh` from the store's
prebuilt seeds over the cluster's Unix socket (`--rebuild-seeds` regenerates them first). The
old `restore_from_bundle.sh` still restores an old checkout bundle and delegates this store
layout to the rebuild script.

What `pull` does:
- It reads a package only after Muse writes `DONE.md`, and only if every listed file matches its sha256.
- A package that fails validation is not ingested. It goes back to Muse as `feedback/WP-xxxx.md`, with the state set to `needs_fix`.
- Discovery packages use web search, denomination locators and IRS EO BMF leads, not churchfinder.com or church.oursweb.net (brief v3.9, D12). A discovery package from WP-0020 on must include `run_log.md` reporting its per-city discovery sources and counts; the old directory-sweep format and `U` rejection are retired. Rows are still validated and re-checked.
- [`muse_handoff/sweep_accepted.csv`](../muse_handoff/sweep_accepted.csv) is the historical owner ledger from the retired directory-sweep checks; it is not used for new packages.
- Ingested files land in `muse_handoff/returns/` as `<kind>_WP0001.csv`, with their receive times in `received.csv`. `build_seeds.py` picks them up after the lettered rounds.
- Excerpt repair (`repair_excerpts.py`) stays a manual step.
- After the rebuild, every pull geocodes the addresses that have no pin yet (`geocode_incremental.py --fetch`) and rebuilds again if any result changed. Skip it with `--no-geocode`.

`pull` runs every hour from the Windows scheduled task `ChurchMapMusePull`, through [`muse_handoff/drive_pull_hourly.sh`](../muse_handoff/drive_pull_hourly.sh). The script does three things:
- re-mounts G: if WSL lost the mount;
- starts the local Postgres;
- appends its output to `muse_handoff/returns/drive_pull.log`.

Register (or re-register) the task with [`muse_handoff/register_pull_task.ps1`](../muse_handoff/register_pull_task.ps1); remove it with `schtasks.exe /Delete /TN ChurchMapMusePull /F`. WSL mounts only the drives present when it boots, and G: appears after login, so the task's hourly re-mount is what keeps `/mnt/g` up.

## Geocoding

```bash
analytics/.venv/bin/python analytics/scripts/geocode_incremental.py           # how many addresses are pending
analytics/.venv/bin/python analytics/scripts/geocode_incremental.py --fetch   # submit them to the Census geocoder
```

- The input is the plan's appendix query, run against the sidecar and saved as `exports/geocode_input_<sha8>.csv`.
- Results live in `exports/geocode_ledger.csv`, keyed by `geo_id` plus the exact street, city, state and ZIP. A result is reused only for the address it was made from. A corrected address goes back to Census.
- Only pending rows are submitted, in one batch. The raw response and its metadata go to `exports/geocode_history/census_<time>_*`.
- `geocode_reconciliation.json` binds `geocode_output.csv` to its input; `build_seeds.py` uses no pin without that binding.
- **Acceptance (`classify` in `geocode_census.py`):**
  - House number and street must match. A ZIP or city centroid fails.
  - The matched ZIP must equal the input ZIP, or, without an input ZIP, the matched city must equal the input city.
  - The pin must fall inside the state the address states. The Census cartographic state boundary file is cached and fetched on demand into `exports/geocode_state_boundaries/` and verified against its recorded sha256; an unrecognised or missing state fails closed.
  - County checks run only where we hold an expected county: San Francisco, Santa Clara, San Mateo and the listed Alameda cities.
- After a rule change, `--reclassify census_<time>_raw.csv` re-applies the rules to a saved batch without resubmitting it.
- **Direction-only matches** (input "W Eaton Ave", Census "EATON AVE") are settled from the matched county's Census TIGER/Line address ranges and feature names. Any county in any state is fetched on demand and cached in `exports/geocode_review_evidence/` with its URL and sha256:
  - A match is accepted when the ZIPs agree and Census's segment is the only one in that ZIP that covers the house number for that street name, in any direction.
  - Two stated directions that disagree ("W" against "E") stay `needs_review`.
  - Each decision and its evidence are in `geocode_direction_reviews.json`, once per exact address.
- `reconcile_geocodes_census.py` and `review_geocodes_census.py` describe the first 196-row run and are kept as history. Don't re-run them: they overwrite `geocode_output.csv`.

`build_seeds.py` merges every pass it finds, so files that haven't arrived yet are simply skipped. The merge order:

- **Results:** pilot (A, B, Facebook passes) → E → C, D, F. A later pass wins for the same `church_id`.
- **Candidates:** v2 rows from A and B are unified with v3 rows from CN, C, D, E, F, and L. Task E's full rows replace the A/B rows they rebuild.
- **Re-check verdicts:** each row takes the verdicts from the file it came from. A returned file without a re-check is reported, and its web facts stay hidden.

## Repairing excerpts in-house

When a fact is on its cited page but the agent's excerpt isn't (paraphrased, stitched, truncated), `repair_excerpts.py` swaps in a verbatim passage of that page:

```bash
analytics/.venv/bin/python analytics/scripts/repair_excerpts.py muse_handoff/returns/results_C.csv \
    --manual muse_handoff/returns/repairs/manual_results_C.csv   # optional hand-written corrections
analytics/.venv/bin/python analytics/scripts/recheck_sources.py muse_handoff/returns/results_C.csv
```

- The original file is kept as `<stem>.muse.csv`.
- Every change is logged in `returns/repairs/`.
- Facts that aren't on their page are left alone.
- Service times are repaired only when the recorded schedule itself is on the page. Seeds publish times only if the excerpt states the same times on the same days, for the same kind of gathering and language (`excerpt_supports_service`).
- Repairs accumulate across runs. Re-check between runs.
- `--resource-blocked`: if the cited page blocks our checker (403, robots.txt), look for the same fact on the church's own site (homepage plus up to 3 contact/schedule links) and cite that page instead.

## Models and grains

| Model | Grain | Purpose |
|---|---|---|
| `stg_churches` | church | Cleaned directory record; house-number and US-envelope flags |
| `stg_muse_results` / `stg_muse_candidates` | church / candidate | Muse verdicts across all passes (no excerpts, no notes) |
| `stg_source_checks` | subject x fact group | Re-check verdicts for churches and candidates |
| `int_scope` | church | Decision D-1 (`in_scope`, `in_scope_labeled`, `out_of_scope`, `not_a_congregation`, `pending`, `duplicate`) |
| `int_coordinate_clusters` | church in a dense point | Centroid / bulk-import pins |
| `int_location_readiness` | church | Readiness flags; display rule (macro `displayable`); `visit_ready` |
| `stg_geocodes` | subject | Census pin from `analytics/exports/geocode_output.csv`, with the address it was geocoded from |
| `int_geocodes` | subject | `pin_usable`: an `ok` pin whose geocoded address is still the record's address |
| `int_candidate_readiness` | candidate | Same display rule; `profile_ready`; `map_ready` = profile-ready with a usable pin |
| `int_new_congregations` | candidate | New-congregation candidates before directory/published duplicate matches are set aside |
| `dim_church` | church | Display-ready attributes, only rule-passing facts; `proposed_*` Census pin (applied at publishing, plan B2) |
| `mart_coverage_snapshot` | geo_scope × source | Map-readiness funnel: national, plus one scope per Muse manifest |
| `mart_muse_scorecard` | Muse pass (+ all) | Yield per pass |
| `mart_new_congregations` | candidate | Congregations the directory lacks (duplicates and enrichments excluded) |
| `mart_new_congregation_directory_matches` | candidate x match | Candidates set aside as directory or published-Muse duplicates, for dedup routing/review |
| `mart_language_supply` | language × city × origin | Where a service in a given language exists, and how much of it can be shown |
| `mart_quality_audit` | field (+ all) | Owner's blind audit vs Muse |
| `mart_readiness_recheck` | kept label | B3 recheck list from 21 days before expiry (day 39 onward); `list_status` is `recheck` or `expired` |
| `mart_readiness_expired` | kept label | B3 "expired, needs recheck" list after day 60; label stays until a check passes or an R7 removal reason is confirmed |
| `mart_pin_check_needed` | visit-ready church | R8 pin-check queue (`pin_check='off'`, no usable pin) |
| `warn_readiness_label_drift` | label | Kept labels that differ from the rules alone (warning view, not a dbt test) |

`int_location_readiness` / `int_candidate_readiness` keep the R4 same-host `website_verified` label flag, but `dim_church` and `int_new_congregations` publish a website only from `website_confirmed` (the earlier url_evidence/live-proof rule, never same-host label support alone), and shared/denomination hosts require a path match in R4/R5. Kept labels past day 60 stay published and appear in `mart_readiness_expired`; `mart_readiness_recheck` is the B3 package-builder list (free `recheck_sources.py` first).

`visit_ready` is **California-only by default** (owner decision 2026-12-10, #124).
The `visit_ready_coverage` dbt var (default `california_only`) gates the count and
labels every mart and the public aggregate; `cloud_dbt.py` passes it from the
`VISIT_READY_COVERAGE` environment variable and the analytics workflow reads the
repo variable of the same name. Set it to `national` only after the national pin
re-run (#145) has been reviewed; the gate, the label and the public record then
move together.

`visit_ready` = inside the current coverage (California by default), in scope, active per Muse, **an address stated to be where they meet**
(`address_is_worship_location = yes`; an office or unknown address stays contact-only), from the church's own site or
its denomination **whose excerpt our re-check found on the cited page**, or (D-3) from
its fresh Facebook Page; valid coordinates; pin not off; and a verified website,
fresh Page or displayable phone.

### Owner-approved publishing rules (2026-12-17)

- **Safe corrections (`scripts/publish_gate.py`):** a replacement on an existing row
  no longer holds the row when match confidence is high/medium and every replaced
  field is (a) a city paired with a newly filled address whose pin matches or a
  usable Census pin is within 500 m, (b) an address completing a house number on
  the same street name without contradicting directions or street types, (c) a
  phone whose source is `own_site`, or (d) a verified website URL that does not
  downgrade a root URL to a sub-page (never `/staff`, `/events` or `/calendar`).
  Every guard fails closed when its evidence (source type, URL evidence, either
  city) is missing. One unsafe replacement still holds the whole row, and the
  publish log keeps every old/new value.
- **Census pin corrections (`int_location_readiness`, `mart_publish_churches`):**
  a usable Census pin more than 50 m away is emitted, except when `pin_check = 'matches'`
  and the move is <= 1 km (keep the Muse-checked building pin); the gate auto-approves
  moves <= 5 km when both cities are known and match, with an `Exact` Census match, high/medium
  confidence and no conflict/closure in the notes. Larger moves stay held. Visit-readiness
  still requires the pin be within 1 km of the verified worship address: a > 1 km move
  stays not visit-ready until the corrected pin is published and appears in the next
  snapshot. Every pin change remains in `publish_log`.
- **Name-only websites (`analytics/scripts/probe_websites.py`):** a `name_only` or
  blank `url_evidence` official URL becomes verified only after a polite HTTP-200
  live fetch shows the church's street address, or its name and city, with no
  conflicting street address. Run `probe_websites.py`, then `build_seeds.py`, before
  dbt. The receipt (`analytics/exports/website_probes.csv`) stores URL, expected
  identity/address and verdict; `build_seeds.py` sets `website_live_verified` only
  while those match. The Mac/desktop intake runs this step between seed builds with
  a time limit; a failed probe never stops intake. Receipt rows are reused while
  URL, name, street and city match: verified for 30 days, not verified for 7 days
  and temporary failures (timeout/429/5xx) for 1 day; only new, changed or expired
  rows are fetched, oldest first. Results are saved atomically as they finish and
  an internal time budget (default 540 s, below the 600 s outer timeout) exits
  cleanly; a temporary failure never overwrites an earlier matching verified row,
  while a loaded conflict page does. The receipt contains no page text and is in
  the R2 private-inputs upload allowlist, so the weekly cloud build restores it and
  counts the same verified websites as the Mac.

## Source re-verification

`analytics/scripts/recheck_sources.py` replaces further human audit. For every non-Facebook fact, it fetches the cited URL and checks that the excerpt is on the page.

How it fetches:
- the ChurchMapBot user agent, robots.txt (RFC 9309: redirects followed and safety-checked; 4xx allows; 5xx or unreachable disallows), 2 s per host;
- public addresses only, with every redirect hop re-checked;
- HTML and PDF.

How it matches:
- The excerpt is tried whole, then fragment by fragment. All fragments must be found.
- Punctuation, table borders, line breaks, zero-width characters, and digit/letter spacing are ignored. Numbers and Latin words must match whole: 94022 ≠ 94024, "23 Main" is not in "123 Main".
- Short fragments ("9 am") must sit within 300 characters of the previous fragment.
- Spaceless matching keeps the gap between numbers. Number boundaries are checked at the same occurrence, so "23 Main" never matches inside "123 Main".
- A word cut by the 200-character excerpt cap may match as a prefix; a cut number may not.

Each verdict carries a **fact fingerprint** (`analytics/scripts/fact_fingerprint.py`): value + source URL + excerpt. `build_seeds.py` only accepts a verdict whose fingerprint matches the row it publishes. A later correction is `stale` until it is re-checked.

| Verdict | Meaning |
|---|---|
| `verified` | the excerpt (or every fragment) is on the page |
| `partial` | some fragments found, not all |
| `not_found` | page fetched, excerpt absent (page changed, JS-rendered, or not verbatim) |
| `not_an_excerpt` | the "excerpt" describes the page instead of quoting it |
| `fetch_failed` / `robots_blocked` / `unsupported` / `unsafe_url` | could not check |
| `skipped_facebook` | Page facts follow D-3; we never fetch Facebook |
| `source_gone` | the cited page returns 404/410 |
| `stale` | the fact, its URL or excerpt changed since the check; re-run the check |

A transient `fetch_failed` doesn't undo a recent `verified`. Transient means no response (timeout or connection error), 408, 425, 429, or 5xx. The seed keeps the earlier `verified`, with `carried_over = true` and the original check time (history in `returns/recheck/history/`), only if all of these hold:
- the fact fingerprint is the same;
- that verification is at most 30 days old;
- the latest verdict that judged the fact (`verified`, `not_found`, `partial`, `not_an_excerpt`, `source_gone`) is that verification.

A 404/410 is `source_gone` and never carries; a 403 doesn't carry either.

Only `verified` lets a website or denomination fact through. Everything else needs
another source or another pass.

## Rules enforced by tests

- A street name without a house number is never a routable address.
- Exactly one Muse verdict per manifest church; every Muse fact has a source.
- D-1: hidden records are never visit-ready. D-2: personal phones are never kept.
- Only California churches are visit-ready, and the label says so.
- D-3: Facebook-only facts appear only for active rows with a Page post in the last 12 months, never when on hold.
- A shown website or denomination fact was re-verified on its cited page (churches and candidates).
- For every returned batch, each manifest church has exactly one verdict.
- Duplicates and enrichments never count as new congregations.
- No join inflates church counts.

`as_of_date` (dbt var) pins the D-3 freshness date for reproducible builds.
CI is not wired yet: the snapshot is a local file. A fixture-based CI job is Later work.
