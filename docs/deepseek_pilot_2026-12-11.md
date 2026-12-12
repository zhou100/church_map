# DeepSeek as a second verifier — pilot, 2026-12-11 (updated 2026-12-12)

Issue: [zhou100/church_map#145](https://github.com/zhou100/church_map/issues/145), section 3.
Status: pilot run and scored; harness fixes applied; branch `deepseek-pilot-145`.
Counts only. The scratch returns and traces (excerpts, names, addresses) are
gitignored and are not in this commit.

## Verdict in one line

**Go.** On the final verification rerun, DeepSeek's recheck pass rate was **91.4%**
against Muse's **82.7%** on the same rows, with **0 validator errors** and **0 rows
lost to a JSON failure** (down from 2 errors and 4/25). The owner's ruling that
recheck-verified dated evidence beats `unresolved` covers the remaining active
disagreements. A second, different-kind package (worship location) ran at **79.2%**
recheck vs Muse's **86.4%** and **0 validator errors**; it is more decisive than Muse
(19 definite answers vs 10), so answer agreement is only 56%. Free search closes the
browsing gap; no paid search key is needed.

## 1. Search: what fills the gap

All tests were run from WSL on this desktop, no signups, no paid key.

| Option | Free / key | Result from this host |
|---|---|---|
| `ddgs` 9.16.1 (DuckDuckGo result APIs) | free, no key | **Used.** Installed in `analytics/.venv`. Final runs: WP-0070 129 searches, 3 zero-result; WP-0066 103 searches, 6 zero-result. Backends flaky individually, so the worker tries html → lite → bing → yandex → duckduckgo → brave → google → yahoo and keeps the first real-URL set. |
| Jina Reader / Search (`r.jina.ai`, `s.jina.ai`) | used to be keyless | **401 without a key** now; not usable free. |
| DuckDuckGo lite HTML, Mojeek, Bing RSS | free | Challenge pages / garbage: lite returns 202 with a JS challenge, Mojeek 403, Bing RSS ignores the query. Not usable from a plain client. |
| Local SearXNG | free | **Not installed**; nothing on `:8080`/`:8888`. A self-hosted instance would work, but it is extra infrastructure. |
| dsh native `web_search` / `web_fetch` | DeepSeek credential for search; fetch needs none | **Exists.** The installed DeepSeek Harness bundle contains `dsh-web-search-deepseek` ("DeepSeek-backed search provider (native `web_search` via the Anthropic-compatible API)"), `dsh-web-fetch-http`, and `dsh-tool-web` (the `web_search`/`web_fetch` schemas). This dsh session itself exposes both tools plus a `skill` tool. |
| MCP servers / skills for search | free (DuckDuckGo-based) or keyed | **Exist and fit.** The bundle carries an `@modelcontextprotocol` client and a `SKILL.md` catalog. Free examples: [`mcp-web-engine`](https://pypi.org/project/mcp-web-engine/1.1.0/) (SearXNG with optional DuckDuckGo fallback), [`web-researcher-mcp`](https://pypi.org/project/web-researcher-mcp/1.37.1/) (DuckDuckGo zero-config, SearXNG, Brave, Tavily), [`free-search-mcp`](https://pypi.org/project/free-search-mcp/0.4.2/), and a DuckDuckGo `SKILL.md` skill ([openclaw-skill-freeUnlimited-websearch](https://github.com/lngu/openclaw-skill-freeUnlimited-websearch)). |

**Does a skill or tool close the gap? Yes.** The gap is only a search tool plus a
reader. dsh already has that pair; a free DuckDuckGo MCP server or `ddgs` skill is the
portable equivalent. What a free tool does not fix is search *quality*: DuckDuckGo
returns directories and aggregators first for many small churches, so the worker still
has to fetch candidate pages and decide which is the church's own site.

### Paid options, for the owner to decide

Prices per 1,000 queries, checked 2026-12-11 (no account created, no key used):

| Provider | Free tier | Price / 1k | Notes |
|---|---|---|---|
| [Serper](https://serper.dev/) | 2,500 queries | $1.00 (starter, $50/50k) → $0.30 at 12.5M scale | Google SERP; credits expire (reports differ: 6 months to 1 year) |
| [Brave Search API](https://brave.com/search/api/) | 1,000 queries/month ($5 credit) | $5.00 | Independent index; 50 QPS |
| [Exa](https://exa.ai/docs/reference/pricing) | — | $4.00 lite / $7.00 auto / $12.00 deep | neural search, page contents included |
| [Tavily](https://docs.tavily.com/documentation/api-credits) | 1,000 credits/month | $8.00 basic (1 credit) / $16.00 advanced (2 credits) at PAYG $0.008/credit; monthly plans $5–7.50/1k | LLM-ready results |

At 5.2 searches per church, Brave would add about **$0.026 per church**
(≈ $26 per 1,000 churches); Serper about **$0.0052 per church** (≈ $5 per 1,000).
Neither is needed at the observed yield.

## 2. Harness fixes (this follow-up)

On branch `deepseek-pilot-145`:

1. **JSON-convergence repair.** When the tool loop ends without parseable JSON, one
   fresh compact call sees the record plus the first 1,500 chars of up to eight
   fetched pages instead of the whole transcript, then a second, stricter retry.
   Result: **0/25 rows without JSON** in the final WP-0070 run, down from 4/25; 0/25
   in WP-0066.
2. **Excerpt hygiene.** Email addresses are replaced with `[removed]`; a fact with no
   source URL is dropped; an `address_excerpt` that does not state the full street
   (house number + street words, using the project's `excerpt_supports_street`) is
   repaired from the cited page text or the address is dropped.
   Result: the two validator errors from the first run (an email inside a phone
   excerpt; an address excerpt missing its house number) are **gone**.
3. **Status hygiene.** An `active` status with no source URL, no parseable date, or a
   copyright line is downgraded to `unresolved`.

Final WP-0070 validation: `validate_returns.py` → **0 errors, 25 warnings** (was 2
errors). The warnings are ZIP-table entries for the Los Angeles area and language
notes; none block acceptance.

## 3. First head-to-head — WP-0070 (Los Angeles, no-website records)

Package delivered by Muse and ingested with no `needs_fix` round. Sample: 25 rows,
stratified by what Muse managed (9 active, 8 unresolved-with-own-URL, 3
unresolved-with-facts, 5 unresolved-with-nothing). DeepSeek
`deepseek/deepseek-v4-flash` through OpenRouter, with `ddgs` search and the existing
ChurchMap robots-aware fetcher.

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
76% active agreement; the final run scored 91.4% and 60%. The sample is small (n=25),
the model samples at temperature 0.2, and the pages themselves change.

## 4. Second head-to-head — WP-0066 (worship location)

Different kind: confirming that a recorded street address is where Sunday worship
happens (output `worship_location.csv`). WP-0066 was delivered and ingested by Muse,
54 rows, 19 yes / 2 no / 33 unknown. Sample: 25 rows, stratified to keep that mix.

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
answer carries a verbatim excerpt on the cited page, and 24/25 rows have a source
(one more than Muse). Its recheck pass rate is 7.2 points below Muse's — just outside
the proposed "within 5" band — and answer agreement is low mainly because it fills in
`yes` where Muse said `unknown`. A 3-row worship-context guard (a bare footer or
copyright address is not a worship statement) was applied before scoring; without it
the answer rate was even more aggressive.

## 5. Go/no-go bar

Against the bar proposed in the issue, using the final runs:

| Clause | WP-0070 | WP-0066 | Verdict |
|---|---|---|---|
| Recheck within 5 points of Muse | +8.7 pts (better) | −7.2 pts | **pass / narrow miss** |
| Agreement ≥90% on address | 0 conflicts in 9 both-reported | n/a (worship address 1/1) | **pass** |
| Agreement ≥90% on active | 60% all-rows; 5+5 disagreements all recheck-verified | n/a | owner decided verified evidence beats unresolved; **literal fail, direction neutral** |
| `needs_fix` no worse than Muse | 0 validator errors; 5/25 dirty rows vs Muse 8/25 | 0 validator errors; 5/25 dirty rows vs Muse 3/25 | **pass / mixed** |

## 6. Recommendation

**Go.** Keep the free `ddgs` search; no paid search API is required. DeepSeek plus a
search tool and a robots-aware fetcher verified at or above Muse's rate on the
verification package, never contradicted Muse where both report the same fact, and
delivered a different-kind package with zero mechanical errors. It is cheaper
(cents per package) and faster (4–5 min per row wall time on 4 workers).

Before it takes real packages:

1. A human or a second reviewer should adjudicate definite worship-location answers
   before publishing; this package is where DeepSeek's decisiveness outruns Muse and
   the recheck only proves the quote, not that a `yes` is the worship site.
2. Keep the status guard and excerpt hygiene in the pipeline; they removed all
   validator errors and all JSON losses.
3. Keep Facebook out of scope (BRIEF v3.7 already does).
4. If the own-site rate must rise further, Serper (≈ $5 per 1,000 churches) or Brave
   (≈ $26 per 1,000) is the cheap paid lever; not needed at the observed yield.

This is not a production change: no rows were published, and the scratch returns stay
in gitignored storage.

## 7. Artifacts and reproduction

Code (branch `deepseek-pilot-145`):

- `scripts/deepseek_pilot/search_tools.py` — keyless multi-backend `ddgs` search.
- `scripts/deepseek_pilot/fetch_tools.py` — reuses the ChurchMap recheck fetcher.
- `scripts/deepseek_pilot/worker.py` — DeepSeek tool loop, BRIEF v3.7 prompt, both modes, guards.
- `scripts/deepseek_pilot/run_pilot.py` — sample selection, concurrent run, scratch
  package CSV / `run_log.md` / `DONE.md` / `cost_log.csv` / `traces/`.
- `scripts/deepseek_pilot/score.py` — validation + `recheck_sources.py` for both modes.
- `scripts/deepseek_pilot/trace_stats.py` — search/fetch/convergence counts.
- `scripts/deepseek_pilot/report_numbers.py` — recomputes the verification counts.

Run (from the repo root, analytics venv):

```bash
analytics/.venv/bin/pip install ddgs
analytics/.venv/bin/python scripts/deepseek_pilot/run_pilot.py --wp WP-0070 --kind verify --sample 25 --workers 4
analytics/.venv/bin/python scripts/deepseek_pilot/score.py --wp WP-0070 --kind verify \
    --ours muse_handoff/returns/pilot_deepseek/WP-0070/results.csv
analytics/.venv/bin/python scripts/deepseek_pilot/run_pilot.py --wp WP-0066 --kind worship --sample 25 --workers 4 --cost-cap 1.0
analytics/.venv/bin/python scripts/deepseek_pilot/score.py --wp WP-0066 --kind worship \
    --ours muse_handoff/returns/pilot_deepseek/WP-0066/worship_location.csv
PILOT_WP=WP-0070 analytics/.venv/bin/python scripts/deepseek_pilot/trace_stats.py
```

Scratch returns: `muse_handoff/returns/pilot_deepseek/WP-0070/` and `.../WP-0066/`
(gitignored; not the Drive returns, not published). Spend: **$0.09538** for the final
WP-0070 run and **$0.06939** for WP-0066 (cap $1). The first WP-0070 run spent
$0.13603. No keys are printed or committed.

## Limits

- Two 25-row samples, not population estimates; no confidence intervals at this n.
- "Agreement with Muse" is a proxy for correctness, not ground truth. The final
  WP-0070 active split is symmetric (5 verified each way), and the worship package is
  where the proxy and decisiveness diverge most.
- Recheck proves the quote exists on the page, not that a `yes` is the right worship
  location; that semantic step still needs review.
- Recheck fetched pages on 2026-12-12; a 403 or a JS-rendered page can fail for reasons
  unrelated to the claim.
- Muse's `minutes_spent` is self-reported; DeepSeek's time is measured row wall time in
  a 4-worker run, so the two are not the same unit.
- No Facebook evidence was used. A worker that needs Facebook-only records is not
  covered by this pilot.
