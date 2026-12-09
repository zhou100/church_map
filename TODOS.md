# ChurchMap — Active TODOs

Rewritten 2026-12-08 (PT). This replaces the 2026-07-24 backlog; the completed
detail that used to sit here is in git history and in [STATUS.md](STATUS.md),
which is now marked as a historical report (frozen 2026-07-27). Current counts
always come from `GET /api/stats` (also rendered on `/status`); the snapshot
below carries the time it was generated. Design rules:
[DESIGN.md](DESIGN.md). Engineering contract: [AGENTS.md](AGENTS.md).

## Where we are now

Public `/api/stats`, generated 2026-12-09T04:57:50Z:

| Measure | Count | Share |
|---|---:|---:|
| Churches in the directory | 134,987 | 100% |
| Churches a visitor can find | 133,026 | 98.5% of all |
| With a website recorded | 9,581 | 7.1% of all |
| Extracted (`extracted_at` set) | 7,455 | 77.8% of website-havers |
| Successful extraction attempts (`attempts.ok`) | 7,272 | 75.9% of website-havers |
| With a website summary | 6,585 | 68.7% of website-havers |
| Stale against the current prompt/model | 179 | 2.4% of attempted |

- **The extraction backfill is drained.** `awaiting_queue` is 0 and only 179
  churches remain on an older prompt/model (`2026-07-24.v3.1`,
  `google/gemini-2.5-flash-lite` is current; 132 rows are `unknown`, 46 are v3,
  1 is v2). `awaiting_queue: 0` means *no requeueable artifact*, not that
  everything is current. Those 179 have nothing left to hand to the queue:
  diagnose whether they are the terminal `error` attempts (181 attempts) or
  need a re-fetch, and do not call the backfill complete until that is settled.
  Attempts: 7,272 `ok`, 181 `error`, 2 `transient` (2.5% failure rate).
- **The pipeline is healthy.** `pipeline_ok: true`; the last seven days of
  `crawl_runs` are 20 `ok`, 11 `partial`, 0 `error`. `partial` is normal: a batch
  is `ok` only when zero rows fail.
- **Search is server-ranked now.** `GET /api/churches` supports `sort=nearest`
  and `sort=for_you` for a city or nearby scope; `for_you` scores preferences
  over the whole scope in SQL
  (`fit_sql`) and mirrors the card explanation (`fitScore`) through the shared
  cases in `frontend/src/fitParityCases.json`. The tag/language filter rows were
  removed in #65; the API still accepts `language`, `worship_style` and `stance`
  (extracted-website evidence only), and no UI calls them.
- **The bottleneck moved.** It is no longer extraction throughput on the current
  website corpus. It is (a) which churches the fetcher reaches, (b) the 125,406
  churches (92.9%) with no website recorded, and (c) the quality of the fields
  people rank and read profiles by.

## Now — the open issues (2026-12-08)

- [ ] **#104 Demand-driven crawl fetch priority.**
      [`churches_due_for_fetch`](backend/db/repository.py) still orders by
      `a.last_try ASC NULLS FIRST`, so coverage follows church_id ranges rather
      than where people search. Seed or reorder toward a top-N metro list (or
      search traffic once tracked), keep the 48h failure backoff and 30-day
      freshness rules, and report per-metro coverage before and after so the
      effect is visible.

- [ ] **#103 Finish or close draft PR #72 (offline website identity evidence).**
      The draft
      (`codex/website-identity-checks`, open since 2026-11-03) predates the
      programs/visit-facts changes. Decide whether #90/#92/#95 already cover
      what it was for; if not, rebase it on `main` and make it ready, otherwise
      close it with a note naming the replacing PR.

- [ ] **#106 Grow the extraction golden set past 18 examples.** The current gate
      is [18 examples](evals/website_extraction/golden.md) at
      `baselines/CURRENT = 2026-07-26.v3.1-flash-lite`; one example is worth
      ~0.056 at n=18, which is why judged fields carry a 0.15 band. Use
      `python -m evals.website_extraction.bootstrap --city <X> --state <Y> --n 10`,
      review only the DRAFTs, and add program/age-range examples (the programs
      prompt changed three times in November: #92, #97, #98). Re-baseline and
      only then tighten the bands.

- [ ] **#105 (this) Refresh the planning docs and confirm the stale-branch
      list.** TODOS/STATUS are being brought in line with `main`; the owner
      confirms which branches may be deleted — nothing is deleted by the PR.

## In flight — needs private inputs, spend, or an owner decision

Ordered roughly by leverage. The detailed sequence and decision table live in
[docs/plans/crawler_visit_facts_plan.md](docs/plans/crawler_visit_facts_plan.md)
(Chinese; §0 lists the owner decisions D-A…D-H).

- [ ] **Coverage for the 92.9% with no website.** Muse is the current path:
      directory-sweep discovery, then verification packages. Brief
      [v3.7](muse_handoff/BRIEF_v3.md) makes Facebook optional, requires the
      full site search and a directory sweep, and rejects unresearched listings
      (`muse_handoff/validate_returns.py`). Private returns and ledgers have
      immutable R2 snapshots (`scripts/muse_state_store.py`, #73; manifest
      state/timing #102). Open: directory-site terms (D-F/D-G — the two
      directory sites restrict reuse; write for permission or stop), and the
      private inputs (returns, ledgers, the 2026-05 SQLite snapshot) still live
      outside the repo, so not every agent can reproduce a run.

- [ ] **Publish what has been verified.** The verified-facts path is built:
      migration
      [0006](migrations/0006_verified_facts.sql), dbt publish marts,
      `scripts/publish_verified.py` (dry run by default, `--apply`,
      `--revert <run_id>`, `publish_log`), a read-only gate
      `scripts/publish_gate.py`, and owner-approved sections
      `scripts/publish_approved.py` (#54, #82, #84, #93, #99). RLS and the
      publisher role are documented and reviewed in
      [docs/plans/publisher_role/README.md](docs/plans/publisher_role/README.md);
      no automatic apply path is active — apply stays owner-reviewed. Open:
      keep the role/policies current and record each applied run ID.

- [ ] **Analytics/dbt is code-complete but not activated.** The sidecar builds
      and tests locally ([analytics/README.md](analytics/README.md)); the cloud
      snapshot path (#77) is merged but no cloud analytics database or scheduled
      run is configured, and it was never run against production. Open: first
      independent baseline, private-input recovery check, authorized
      read-only role login, real R2 CAS and an archived run report
      ([analytics_cloud_snapshot.md](docs/plans/analytics_cloud_snapshot.md)).

- [ ] **Crawler visit facts (the programs/address workstream).**
      Pages for kids/youth/childcare/contact/activity are archived (#70), and
      programs extraction is built and bounded: schema
      [0007](migrations/0007_church_programs.sql), prompts v2/v3 (#97/#98),
      `scripts/extract_programs.py` (dry run by default, `--apply` is a
      deliberate paid batch — never a cron), detail/card/For-you display (#81).
      Still open: website-identity evidence (draft #72 / issue #103), stored raw
      responses plus structured parsers (plan PR 3), LLM visit-fact extraction
      (plan PR 4 — needs the D-A spend decision), address verification (D-D),
      and the dedup-rule corrections.

- [ ] **Denomination restore.** The extractor no longer overwrites
      `churches.denomination` (migration
      [0009](migrations/0009_extracted_denomination.sql), #89); the website
      reading lives in `extracted_denomination`. `scripts/restore_denomination.py`
      (#94) restores the pre-v2 directory values from the 2026-05 SQLite
      snapshot, with the owner's `--exclude` hold-back list (#96). Plan/apply are
      operator runs and the repo does not record their output — confirm the
      production restore and keep its run ID with the evidence.

- [ ] **Make data quality visible where it changes a claim.** Every extraction
      writes `extracted_confidence` and `extracted_source_snippets`
      (`backend/db/repository.py`); neither reaches the UI. The pull quote's
      verbatim validation is the strongest trust signal we have and is
      invisible. Only worth surfacing if it makes a visible claim more
      trustworthy — not as developer detail.

## Backlog (revisit on a trigger)

- [ ] **Synonym-tolerant language scoring.** `fit_sql` and `fitScore` compare
      normalized strings exactly, so "Kreyol" ≠ "Haitian Kreyol" and "Mandarin"
      ≠ "Chinese". Low urgency now that the extractor emits English language
      names (v3.1), but the brittleness is real for every next near-synonym.
- [ ] **Grow the golden set** — tracked as #106; see "Now".
- [ ] **Sermon transcript embeddings** — Whisper-transcribe published sermon
      audio/video, embed, rank by what is actually preached. ~3–5 days for a
      10-church v1; ~$3 for 50 ten-minute sermons. Needs an opt-out path and
      evidence users ask sermon-style questions (query logs). Revisit after the
      visit-facts work ships.
- [ ] **Public API + dataset publication** — rate-limited
      `GET /api/v1/churches` plus a static CSV/parquet dump. Trigger: eval
      precision >0.85 on high-impact fields AND >60% of churches with non-empty
      extractions. Premature exposure of thin data damages trust more than it
      builds.
- [ ] **Docs debt outside this refresh.** README still says "sort by nearest,
      rating, review count" (those controls were removed in #65) and "17 active
      tests"; it also lists only migrations 0001–0003. Refresh it separately —
      this PR only covers TODOS.md and STATUS.md.

## Recently completed (2026-07-24 → 2026-11-29)

Kept as an index; each item is a merged PR on `main`, and the July detail is in
[STATUS.md](STATUS.md) §5–§10. Do not re-litigate these without a counterexample.

- **2026-07-24 → 07-28:** eval gate, crawl keepalive/alerting and prompt v3.1
  (#14, #15); public `/api/stats` (#16); extraction backfill mechanism and its
  runbook fix (#17, #18); crawl-health visibility (#20, #25); CI that runs the
  suite against real Postgres migrations (#21); extract cadence (#22); search on
  extracted tags (#23); frontend revamp / landing / prerender / name search
  (#27–#31).
- **2026-10-19 → 11-07:** queue-advance fixes (#39), analytics Census geocoding
  and Muse deep-search re-checks (#41–#44), Muse directory sweep (#45),
  fit-preferences landing and For-you ranking (#55, #63, #65), search
  city-first paging (#64), list CDN cache (#62), Muse R2 persistence/shadow
  (#73, #79), Supabase analytics isolation and cloud snapshot (#76, #77),
  verified-facts schema and publisher (#52, #54, #80, #82, #84), RLS lockdown
  (#86), kids programs (#81).
- **2026-11-20 → 11-29:** programs prompt/finding fixes
  (#88, #90, #92, #95, #97, #98), denomination restore (#89, #94, #96),
  publish-approved sections A–E (#93, #99), Muse brief v3.7 and verification
  packages (#100, #101), nationwide verification-package manifest state and
  timing (#102).

## Not in scope right now

- Auth changes beyond the existing GSI/tokeninfo path (AGENTS.md guardrails;
  no JWT, sessions or cookie auth).
- Re-running Google Places enrichment (the one-time spend is done; the
  `/enrich` endpoint stays cap-safe and incremental).
- `backend/scrapers/` (v1) — frozen, reference-only; do not run, import or
  repair it.
- Requeue/extraction runs outside an owner-agreed, bounded batch; no paid evals
  or corpus-wide extraction as incidental cleanup.
- Deleting branches, merging, or pushing to `main` without the owner.

## How to check state

`GET /api/stats` is aggregates only, no token, cached 300s. Read
`crawl.stages[*].stale` (age since last *progress*), not `crawl.runs.error`: a
stage that dies before writing its run row contributes no error. During any
future requeue, watch `extraction.awaiting_queue` against `extraction.stale` —
falling together is progress; `awaiting_queue` at zero while `stale` sits still
means the backfill failed to a halt, which otherwise looks like completion.
Queueing still needs the Render-held `CRAWL_TOKEN`; the public endpoint answers
everything except "please do work". Cron cadence lives in
[.github/workflows/crawl.yml](.github/workflows/crawl.yml) (fetch every 4h,
extract 3×/day, tag daily).
