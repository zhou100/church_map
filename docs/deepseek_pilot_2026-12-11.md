# DeepSeek as a second verifier — pilot, 2026-12-11 (updated 2026-12-12)

Issue: [zhou100/church_map#145](https://github.com/zhou100/church_map/issues/145), section 3.
Status: pilot run and scored; harness fixes applied; free Tavily second backend added;
branch `deepseek-pilot-145`. Counts only. The scratch returns and traces (excerpts,
names, addresses) are gitignored and are not in this commit.

## Verdict in one line

**Go.** On the final verification rerun, DeepSeek's recheck pass rate was **91.4%**
against Muse's **82.7%** on the same rows, with **0 validator errors** and **0 rows
lost to a JSON failure** (down from 2 errors and 4/25). The owner's ruling that
recheck-verified dated evidence beats `unresolved` covers the remaining active
disagreements. A second, different-kind package (worship location) ran at **79.2%**
recheck vs Muse's **86.4%** and **0 validator errors**; it is more decisive than Muse
(19 definite answers vs 10), so answer agreement is only 56%. Search runs free on
Tavily's free tier plus keyless ddgs; no paid search key is needed.

## 1. Search: what fills the gap

All tests were run from WSL on this desktop, no paid search, no signups.

| Option | Free / key | Result from this host |
|---|---|---|
| **Tavily** | free tier: 1,000 credits/month | **Used as the second backend.** Key `TAVILY_API_KEY` in `env.local`; 1 credit per basic search; ledger + monthly cap; ddgs fallback. |
| `ddgs` 9.16.1 (DuckDuckGo result APIs) | free, no key | **Used as the volume backend.** Final runs: WP-0070 129 searches, 3 zero-result; WP-0066 103 searches, 6 zero-result. Backends flaky individually, so the worker tries html → lite → bing → yandex → duckduckgo → brave → google → yahoo. |
| Jina Reader / Search (`r.jina.ai`, `s.jina.ai`) | used to be keyless | **401 without a key** now; not usable free. |
| DuckDuckGo lite HTML, Mojeek, Bing RSS | free | Challenge pages / garbage: lite returns 202 with a JS challenge, Mojeek 403, Bing RSS ignores the query. |
| Local SearXNG | free | **Not installed**; nothing on `:8080`/`:8888`. |
| dsh native `web_search` / `web_fetch` | DeepSeek credential for search; fetch needs none | **Exists.** The installed DeepSeek Harness bundle contains `dsh-web-search-deepseek`, `dsh-web-fetch-http` and `dsh-tool-web` (the `web_search`/`web_fetch` schemas). This dsh session itself exposes both tools plus a `skill` tool. |
| MCP servers / skills for search | free (DuckDuckGo-based) or keyed | **Exist and fit.** The bundle carries an `@modelcontextprotocol` client and a `SKILL.md` catalog. Free examples: [`mcp-web-engine`](https://pypi.org/project/mcp-web-engine/1.1.0/), [`web-researcher-mcp`](https://pypi.org/project/web-researcher-mcp/1.37.1/), [`free-search-mcp`](https://pypi.org/project/free-search-mcp/0.4.2/), and a DuckDuckGo `SKILL.md` skill ([openclaw-skill-freeUnlimited-websearch](https://github.com/lngu/openclaw-skill-freeUnlimited-websearch)). |

**Does a skill or tool close the gap? Yes.** The gap is only a search tool plus a
reader. dsh already has that pair; a free DuckDuckGo MCP server or `ddgs` skill is the
portable equivalent.

### Paid options (not used; for reference)

Prices per 1,000 queries, checked 2026-12-11:

| Provider | Free tier | Price / 1k | Notes |
|---|---|---|---|
| [Serper](https://serper.dev/) | 2,500 queries | $1.00 (starter, $50/50k) → $0.30 at 12.5M scale | Google SERP |
| [Brave Search API](https://brave.com/search/api/) | 1,000 queries/month ($5 credit) | $5.00 | Independent index |
| [Exa](https://exa.ai/docs/reference/pricing) | — | $4.00 lite / $7.00 auto / $12.00 deep | neural search |
| [Tavily](https://docs.tavily.com/documentation/api-credits) | 1,000 credits/month | $8.00 basic / $16.00 advanced at PAYG $0.008/credit | the free tier is what this pilot uses |

## 1b. Search backends: ddgs + Tavily (measured 2026-12-12)

Policy now in `scripts/deepseek_pilot/search_tools.py`:

- **Tavily first while free credits remain** (key + ledger + cap). Basic search = 1
  credit; the ledger is one JSON file per host, month-keyed; `TAVILY_MONTHLY_CAP`
  defaults to 1000. A 429 disables it for an hour; a bad key disables it for the run.
  When it is out or missing, ddgs takes over.
- **ddgs is the volume/fallback backend.** After two consecutive empty results it
  backs off, sets a 60 s cooldown, and Tavily is tried first until the cooldown ends.
- `SEARCH_PREFERENCE=ddgs` forces the keyless backend first (0 credits); `=tavily`
  forces Tavily first. Default is "Tavily if available, else ddgs".

**Measured queries per church (8-row samples of WP-0070):**

| Backend | Searches/church | Credits/church | 8-row wall time | Free capacity at this rate |
|---|---:|---:|---:|---|
| Tavily (Tavily-first) | **4.25** (34 searches / 8) | **4.25** | **378 s** | 1,000/month ≈ **235 churches/month** (~8/day) |
| ddgs (ddgs-first) | **4.88** (39 searches / 8) | 0 | 1,336 s | see ceiling below |

(A 3-row default-preference smoke run used Tavily for 8/8 searches, 2.7/church; the
per-church count varies with the model's search appetite, roughly 2.7–5.)

**Measured ddgs rate-limit ceiling** (`search_bench.py`, real WP-0070 queries,
0.4 s pacing):

- 95 attempted, **95 successful, 0 empty**, in 901 s → **380 successful queries/hour**,
  with 64 backend-level errors absorbed by the multi-backend fallback.
- **No rate-limit ceiling reached** in 15 minutes; the run stopped on its time limit.
  Earlier full runs sustained ~390 searches/hour. The practical ddgs limit observed
  here is therefore **≥380 queries/hour**, not a hard block; expect it to vary with IP
  and query mix.

**Free daily throughput estimate:**

- Search layer on ddgs alone: ~380 searches/hour ÷ ~4.9 searches/church ≈ **78
  churches/hour** of search capacity (not the end-to-end rate).
- End-to-end pilot: 25 rows in ~25 min with 4 workers ≈ **60 churches/hour**; at 8
  hours/day that is ~480 churches/day, so search is not the binding limit on ddgs.
- Tavily free tier: **~235 churches/month if Tavily serves every search**, so it is a
  speed supplement, not the volume plan. Using it first makes the 8-row run **3.5×
  faster** (378 s vs 1,336 s).
- Recommended setting: keep the default (Tavily first) while the monthly cap is
  comfortable; set `TAVILY_MONTHLY_CAP` to the owner's tolerance and let ddgs carry
  the rest. `SEARCH_PREFERENCE=ddgs` preserves all 1,000 credits for rate-limit relief.

## 2. Harness fixes

1. **JSON-convergence repair.** When the tool loop ends without parseable JSON, one
   fresh compact call sees the record plus the first 1,500 chars of up to eight
   fetched pages, then a second, stricter retry. Result: **0/25 rows without JSON** in
   the final WP-0070 run, down from 4/25; 0/25 in WP-0066.
2. **Excerpt hygiene.** Email addresses are replaced with `[removed]`; a fact with no
   source URL is dropped; an `address_excerpt` that does not state the full street is
   repaired from the cited page text or the address is dropped. The two validator
   errors from the first run are **gone**.
3. **Status hygiene.** An `active` status with no source URL, no parseable date, or a
   copyright line is downgraded to `unresolved`.

Final WP-0070 validation: `validate_returns.py` → **0 errors, 25 warnings**.

## 3. First head-to-head — WP-0070 (Los Angeles, no-website records)

Package delivered by Muse and ingested with no `needs_fix` round. Sample: 25 rows,
stratified by what Muse managed. DeepSeek `deepseek/deepseek-v4-flash` through
OpenRouter, with the search backends above and the existing ChurchMap robots-aware
fetcher.

| Metric | Muse (same 25) | DeepSeek final rerun | DeepSeek first run (before fixes) |
|---|---:|---:|---:|
| Recheck pass rate (facts) | 82.7% (43/52) | **91.4% (53/58)** | 94.6% (70/74) |
| Rows with ≥1 recheck-verified fact | 14/25 | **16/25** | 18/25 |
| Rows with any recheck failure | 8/25 | **5/25** | 4/25 |
| Own website found | 17/25 | **21/25** | 15/25 |
| Active rows | 9 | 9 | 13 |
| Active agreement | — | **15/25 (60%)** | 19/25 (76%) |
| Address: both report | — | 9 rows, **0 conflicts** | 13 rows, 0 conflicts |
| Service times: both report | — | 7 rows, **0 conflicts** | 10 rows, 0 conflicts |
| Validator | accepted, 0 `needs_fix` rounds | **0 errors, 25 warnings** | 2 errors, 30 warnings |
| Rows without JSON | — | **0/25** | 4/25 |
| Cost per church | n/a | **$0.0038** | $0.0054 |
| Time per church | 6.7 min (self-reported) | **4.3 min** row wall time | 3.6 min |
| Searches / fetches | — | 129 / 207 for 25 rows | 141 / 241 |

Active disagreement in the final run is symmetric: **5 rows DeepSeek-called-active
with a recheck-verified date that Muse left `unresolved`, and 5 rows Muse-called-active
with a recheck-verified date that DeepSeek left `unresolved`.** The owner ruled that
recheck-verified dated evidence beats `unresolved`, so neither side's extra actives are
wrong on the evidence; the 60% "agreement" number is a proxy that punishes divergence,
not an accuracy score. Where both report an address or a schedule, DeepSeek never
contradicted Muse.

Run-to-run variance is real: the first run (before the fixes) scored 94.6% recheck and
76% active agreement; the final run scored 91.4% and 60%.

## 4. Second head-to-head — WP-0066 (worship location)

Different kind: confirming that a recorded street address is where Sunday worship
happens. WP-0066 was delivered and ingested by Muse, 54 rows, 19 yes / 2 no / 33
unknown. Sample: 25 rows, stratified to keep that mix.

| Metric | Muse (same 25) | DeepSeek |
|---|---:|---:|
| Answers | 9 yes / 1 no / 15 unknown | 13 yes / 3 no / 9 unknown |
| Definite answers (yes+no) | 10/25 | **16/25** |
| Recheck pass rate (source excerpts) | **86.4% (19/22)** | 79.2% (19/24) |
| Rows with a cited source | 23/25 | 24/25 |
| Rows with any recheck failure | **3/25** | 5/25 |
| Answer agreement with Muse | — | **14/25 (56%)** |
| Worship address when both `no` | — | 1/1 agree |
| TASK.md rules | — | **0 errors, 1 warning** |
| Rows without JSON | — | **0/25** |
| Cost per subject | n/a | **$0.0028** (total $0.069) |
| Time per subject | n/a | 4.2 min row wall time |
| Searches / fetches | — | 103 / 142 for 25 rows |

Reading: DeepSeek is substantially more decisive (16 definite vs 10). Every definite
answer carries a verbatim excerpt on the cited page, and 24/25 rows have a source (one
more than Muse). Its recheck pass rate is 7.2 points below Muse's — just outside the
proposed "within 5" band — and answer agreement is low mainly because it fills in
`yes` where Muse said `unknown`. A 3-row worship-context guard (a bare footer or
copyright address is not a worship statement) was applied before scoring.

## 5. Go/no-go bar

| Clause | WP-0070 | WP-0066 | Verdict |
|---|---|---|---|
| Recheck within 5 points of Muse | +8.7 pts (better) | −7.2 pts | **pass / narrow miss** |
| Agreement ≥90% on address | 0 conflicts in 9 both-reported | n/a (worship address 1/1) | **pass** |
| Agreement ≥90% on active | 60% all-rows; 5+5 disagreements all recheck-verified | n/a | owner decided verified evidence beats unresolved; **literal fail, direction neutral** |
| `needs_fix` no worse than Muse | 0 validator errors; 5/25 dirty rows vs Muse 8/25 | 0 validator errors; 5/25 dirty rows vs Muse 3/25 | **pass / mixed** |

## 6. Recommendation

**Go.** Keep the free search stack (Tavily free tier + ddgs); no paid search API. DeepSeek
plus a search tool and a robots-aware fetcher verified at or above Muse's rate on the
verification package, never contradicted Muse where both report the same fact, and
delivered a different-kind package with zero mechanical errors. It is cheap
(cents per package) and fast (4–5 min per row wall time on 4 workers).

Before it takes real packages:

1. A human or a second reviewer should adjudicate definite worship-location answers
   before publishing; the recheck only proves the quote, not that a `yes` is the
   worship site.
2. Keep the status guard and excerpt hygiene in the pipeline; they removed all
   validator errors and all JSON losses.
3. Keep the search policy as code: Tavily first while the monthly cap allows, ddgs
   otherwise. Set `TAVILY_MONTHLY_CAP` to the owner's tolerance; `SEARCH_PREFERENCE=ddgs`
   preserves the free credits for rate-limit relief.
4. Keep Facebook out of scope (BRIEF v3.7 already does).

This is not a production change: no rows were published, and the scratch returns stay
in gitignored storage.

## 7. Artifacts and reproduction

Code (branch `deepseek-pilot-145`):

- `scripts/deepseek_pilot/search_tools.py` — ddgs + Tavily (free tier, cap, rotation).
- `scripts/deepseek_pilot/fetch_tools.py` — reuses the ChurchMap recheck fetcher.
- `scripts/deepseek_pilot/worker.py` — DeepSeek tool loop, BRIEF v3.7 prompt, both modes, guards.
- `scripts/deepseek_pilot/run_pilot.py` — sample selection, concurrent run, scratch
  package CSV / `run_log.md` / `DONE.md` / `cost_log.csv` / `traces/` (with the
  backend per search and the run's backend split).
- `scripts/deepseek_pilot/score.py` — validation + `recheck_sources.py` for both modes.
- `scripts/deepseek_pilot/trace_stats.py` — search/fetch/convergence/backend counts.
- `scripts/deepseek_pilot/search_bench.py` — ddgs ceiling measurement.
- `scripts/deepseek_pilot/report_numbers.py` — recomputes the verification counts.

Run:

```bash
analytics/.venv/bin/pip install ddgs
analytics/.venv/bin/python scripts/deepseek_pilot/run_pilot.py --wp WP-0070 --kind verify --sample 25 --workers 4
analytics/.venv/bin/python scripts/deepseek_pilot/score.py --wp WP-0070 --kind verify \
    --ours muse_handoff/returns/pilot_deepseek/WP-0070/results.csv
analytics/.venv/bin/python scripts/deepseek_pilot/run_pilot.py --wp WP-0066 --kind worship --sample 25 --workers 4 --cost-cap 1.0
analytics/.venv/bin/python scripts/deepseek_pilot/score.py --wp WP-0066 --kind worship \
    --ours muse_handoff/returns/pilot_deepseek/WP-0066/worship_location.csv
PILOT_WP=WP-0070 analytics/.venv/bin/python scripts/deepseek_pilot/trace_stats.py
analytics/.venv/bin/python scripts/deepseek_pilot/search_bench.py --wp WP-0070 --max-queries 250 --delay 0.4
```

Scratch returns: `muse_handoff/returns/pilot_deepseek/WP-0070/` and `.../WP-0066/`
(gitignored; not the Drive returns, not published). Spend: **$0.09538** for the final
WP-0070 run and **$0.06939** for WP-0066 (cap $1). Tavily credits used in the
measurement month: 44 of 1,000 (2 test + 34 Tavily-first + 8 default smoke). No keys
are printed or committed.

## Limits

- Two 25-row samples, not population estimates; no confidence intervals at this n.
- "Agreement with Muse" is a proxy for correctness, not ground truth.
- The ddgs ceiling was not reached in 15 minutes; the reported 380/hour is a sustained
  observed rate, not a hard limit. The Tavily free-tier capacity estimate assumes
  1 credit per basic search and no plan change.
- Recheck proves the quote exists on the page, not that a `yes` is the right worship
  location; that semantic step still needs review.
- No Facebook evidence was used. A worker that needs Facebook-only records is not
  covered by this pilot.
