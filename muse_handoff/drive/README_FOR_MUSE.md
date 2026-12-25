# ChurchMap × Muse — how this folder works

This folder is a work queue. We put work packages in `outbox/`. You do them and put the results in `returns/`. Nobody needs to send a message for work to move: we check this folder several times a day.

**All research rules are in `reference/BRIEF_v3.md` (v3.9) and still apply.** v3.3 makes the deeper search in its section A required: events, news, sermons and bulletins, before any row is `unresolved`. **v3.7 makes the Facebook Page optional** (A2): open it when it helps, not as a required step. v3.5 (from WP-0034) says what we can verify: a dated quote is visible page text on a stable page, never a metadata timestamp or a video channel, and a Facebook excerpt is the post's own words. **v3.8** lets you cite text your search tool read from the exact cited URL when our re-check finds it on that page (disclose it per row), and routes rows that need their Page to a targeted second pass instead of leaving them unresolved-final. **v3.9 replaces the discovery directory sweep with web search, denomination locators and IRS EO BMF leads; churchfinder.com and church.oursweb.net must not be used.** This file covers only how work moves through the folder.

## Who writes where

| Path | Written by | You |
|---|---|---|
| `README_FOR_MUSE.md`, `status.csv`, `reference/` | ChurchMap | read only |
| `outbox/WP-xxxx/` | ChurchMap | read only |
| `feedback/WP-xxxx.md` | ChurchMap | read only |
| `returns/WP-xxxx/` | **you** | write here, and only here |

Never edit, move, or delete files outside `returns/`. Never delete anything in `returns/`: to correct a file, overwrite it.

## Picking up work

**Two accounts (from 2026-12-23).** A new Muse account started on December 16, 2026; its `STARTED.md` files say `Taken over by new account`. The original account did the work before that and is back from December 23, 2026. If you cannot tell which account you are, behave as the original account.
- **New account:** both lanes, **lowest** package number first in each lane.
- **Original account (updated 2026-12-24):** both lanes too, **highest** package number first in each lane, so the two accounts work towards each other. Its own `needs_fix` packages come first.

**Two lanes (from 2026-12-21).** Facebook opens are capped per day; web work is not. Run both lanes side by side:
- **Facebook lane:** packages whose title says "Facebook second pass" (WP-1099, WP-1100, WP-1105 to WP-1200, WP-1417 to WP-1436, and any later ones). Both accounts do them, each in its own daily Facebook session of **at most 35 Facebook opens per account per day**: the new account takes the lowest number first, the original account the highest. The two accounts use different Facebook logins, so their sessions may run at any time, also at the same time. If Facebook shows a warning, a limit, a CAPTCHA or asks to sign in again, stop Facebook for that day, note it in the package's `run_log.md`, and go on with the web lane. A package may take several days; keep it open and continue it the next day.
- **Web lane:** every other package (WP-1201 and up, and any new ones). These need no Facebook: never open Facebook for them. Both accounts work on them every day alongside the Facebook session. Do not wait for the Facebook lane to finish.

1. Open `status.csv`. Do the packages in this order:
   - first, any `needs_fix` package started by your account;
   - then, in your lane(s), the lowest-numbered `queued` package if you are the new account, or the highest-numbered `queued` package if you are the original account.
2. Never touch a package the other account started, in any state. The new-account packages include WP-1060, WP-0315, WP-0316, WP-1099, WP-1100 and WP-1232 to WP-1235. A `needs_fix` package goes back to the account that started it.
3. Before taking a package, check that `returns/WP-xxxx/STARTED.md` is absent, then create it containing the UTC time you started and `original account` or `new account`. Read it again after about a minute; if it names the other account, leave the package.
4. Read `outbox/WP-xxxx/TASK.md`. It names the inputs, the output files, the `task` value, and the `candidate_ref` prefix.
5. When a package is delivered, take the next one. **Don't wait for us.** When no package is `queued` or `needs_fix`, re-read `status.csv` the next day, as new packages are added.

## How many packages, and how big

You may work on **up to four packages at a time** (the default cap). You may run **up to six** when all of them are `verify` or `recheck` batches of the same kind; the queue is ordered by evidence likelihood within each metro and staggered across metros so parallel packages do not share a host. **The concurrency cap applies to each account separately.** **One Facebook package per account runs in addition to this cap**: always keep one open and use the day's 35 Facebook opens on it, even when all web slots are full. If two packages you hold both need the same site, take one site at a time within your account.

If one of your packages is returned as `needs_fix`, finish that `needs_fix` package before taking new work and hold at **four** concurrent packages until the next delivery is accepted cleanly.

Packages are sized for that limit:

| Package | Rows |
|---|---:|
| `verify` and `recheck` | 100–150 |
| `find` (D12 discovery sources) | about 50 |
| `worship-location` and `service-times` confirms | up to 300 (one fact per row) |

## Facebook is a second pass

Facebook is optional in pass one (A2). If a row's only remaining evidence is its Facebook Page, write `facebook lead` in `notes` and leave `status = unresolved`. We route those rows to a targeted second pass; they are not unresolved-final. A Page fact you do report still follows F1–F6.

## Citations from a search extract

If your search tool read the text of the **exact cited URL**, you may cite it: our re-check is the gate, and it passes only when the excerpt is on that page. Disclose it in the row's `notes` (`excerpt read from search extract of <url>`), and we count these rows on intake. A snippet from another site, a paraphrase, or a page you never fetched is still not a source (N9).

## Delivering

1. Write the output files named in `TASK.md` into `returns/WP-xxxx/`, plus `run_log.md` (D9 manifest, counts, blocked sites, hard rows).
2. Check them with `python3 reference/validate_returns.py`, using the command given in `TASK.md`. It is the same check we run.
3. **Write `DONE.md` last.** We read nothing in a package until `DONE.md` exists, and we read only the files it lists. It must contain one line per output file, with the file name, the row count, and the sha256 of the file **as saved in this folder**:

   ```
   new_candidates.csv  rows=87  sha256=3f5c…(64 hex characters)
   run_log.md          sha256=…
   partial: no
   ```

4. If you were rate-limited or ran out of time, deliver what is finished. Write `partial: yes` in `DONE.md` and list the cities or rows not yet checked in `run_log.md`. We will queue the rest as a new package. Never mark a row `unresolved` only because you ran out of time.

## Timestamps (D7)

Write each row's `checked_at` at the moment you check that church, from a UTC clock. Never generate stamps in a sequence or stamp at write time: we can tell, and those stamps are discarded. The facts are kept, but we lose the record of when they were true.

## When we send a package back

If our checks fail, `status.csv` shows `needs_fix` and `feedback/WP-xxxx.md` lists each problem.
- Fix the files in `returns/WP-xxxx/` in place.
- Never edit an excerpt to pass a check (N9). Copy a new verbatim excerpt from the page, or blank the fact.
- Then rewrite `DONE.md` with the new hashes. A new `DONE.md` is what tells us to look again.

## IDs

- Use the `candidate_ref` prefix given in `TASK.md` (for example `WP0001-001`, `WP0001-002`, …).
- Refs are permanent (D11). Never reuse one, even across packages. A removed row leaves a gap.
- `task` = the package id without the dash (for example `WP0001`).

## States in `status.csv`

| state | meaning |
|---|---|
| `queued` | ready for you |
| `started` | we saw your `STARTED.md` |
| `delivered` | we saw your `DONE.md` and are checking it |
| `needs_fix` | see `feedback/WP-xxxx.md` |
| `pending_build`, `build_failed` | accepted; we are loading it on our side, nothing for you to do |
| `ingested` | accepted; nothing more to do |
| `withdrawn` | no longer needed; do not start |
