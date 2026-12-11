# DeepSeek as a second verifier — pilot, 2026-12-11

Issue: [zhou100/church_map#145](https://github.com/zhou100/church_map/issues/145), section 3.
Status: pilot run, scored, not published. Counts only; the scratch returns and traces
(excerpts, names, addresses) are gitignored and were not committed.

## Verdict in one line

**Go, on free search, conditional on a repair pass and owner adjudication.** On the
same 25 rows, DeepSeek's recheck pass rate beat Muse's (94.6% vs 82.7%), it never
contradicted a Muse address and found every service-time row Muse found plus five
more, at $0.0054 and 3.6 min per church. The literal "≥90% active agreement over all
rows" clause was missed (76%), but five of the six disagreements are DeepSeek finding
recheck-verified dated evidence Muse left `unresolved`; the sixth favours Muse. A
free search tool closes the browsing gap; no paid search key is required.

## 1. Search: what fills the gap

All tests were run from WSL on this desktop, no signups, no paid key.

| Option | Free / key | Result from this host |
|---|---|---|
| `ddgs` 9.16.1 (DuckDuckGo result APIs) | free, no key | **Used.** Installed in `analytics/.venv`. Across the pilot: 141 searches, 2 returned zero results; backends flaky individually, so the worker tries html → lite → bing → yandex → duckduckgo → brave → google → yahoo. Real URLs (not `/go/` redirects). |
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

At the pilot's 5.6 searches per church, Brave would add about **$0.028 per church**
(≈ $28 per 1,000 churches); Serper about **$0.0056 per church** (≈ $6 per 1,000).
Either is small next to the inference cost.

## 2. Head-to-head

**Package:** `WP-0070` (Los Angeles metro, 50 no-website directory records), delivered
by Muse and ingested with no `needs_fix` round. **Sample:** 25 rows, stratified by what
Muse managed: 9 active, 8 unresolved-with-own-URL, 3 unresolved-with-facts, 5
unresolved-with-nothing.

**Method:** DeepSeek `deepseek/deepseek-v4-flash` through OpenRouter (the repo's
existing key), with a tool loop over `ddgs` search and the existing ChurchMap
robots-aware fetcher (`analytics/scripts/recheck_sources.py`: ChurchMapBot, robots.txt,
2 s per host). One church per call, BRIEF v3.7 fact-by-fact sourcing, no Facebook
fetching. Scored with the project's own `validate_returns.py` and `recheck_sources.py`;
the recheck output was redirected to the pilot scratch folder.

| Metric | Muse (same 25 rows) | DeepSeek | Reading |
|---|---:|---:|---|
| Recheck pass rate (facts) | 82.7% (43/52) | **94.6% (70/74)** | +11.9 pts; bar was "within 5" → **pass** |
| Rows with ≥1 recheck-verified fact | 14/25 | **18/25** | more rows carry a verifiable fact |
| Rows with any recheck failure | 8/25 | **4/25** | fewer dirty rows |
| Search yield: own website found | 17/25 | 15/25 | 2 fewer; directories were the main noise |
| Search yield: any candidate page fetched | — | 25/25 | every row had a candidate |
| Rows with any sourced fact | 17/25 | 18/25 | similar |
| Active rows | 9 | 13 | 5 extra active claims, 4 recheck-verified |
| Address: both report | — | 13 rows, **0 conflicts** | 100% agreement where both report |
| Address: one side only | — | 5 DeepSeek-only, 3 Muse-only | DeepSeek slightly more complete |
| Service times: both report | — | 10 rows, **0 no-overlap**; 4 DeepSeek supersets | never contradicts, often lists more services |
| Service times: one side only | — | 5 DeepSeek-only, 0 Muse-only | DeepSeek more complete |
| Validator (`validate_returns.py`) | package accepted, 0 `needs_fix` rounds | 2 errors / 30 warnings on 25 rows | one mechanical fix round needed |
| Cost per church | n/a (human/browser worker) | **$0.0054** | total $0.136 for 25 rows |
| Time per church | 6.7 min (Muse's own `minutes_spent`) | **3.6 min** row wall time; 141 searches + 241 fetches for 25 rows | 4 workers would raise throughput |
| Rows with no parseable answer | — | 4/25 (16%) | step-limit convergence failure; all 4 had fetched candidate pages |

**Active agreement (literal, all 25 rows): 19/25 = 76%.** Direction of the six
disagreements:

- 5 rows: DeepSeek `active`, Muse `unresolved`. DeepSeek's dated evidence rechecked
  verified on 4 of the 5 (the fifth partial).
- 1 row: Muse `active`, DeepSeek `unresolved`; Muse's status rechecked verified, so
  DeepSeek missed evidence there.

So the 76% is not "DeepSeek is wrong 24% of the time"; it is mostly DeepSeek finding
activity Muse left unresolved. It is still below the proposed 90%, and needs owner
adjudication before that clause can be called passed.

**Search quality notes.** 25/25 rows got a non-directory candidate page, but only 15/25
yielded the congregation's own website (Muse: 17/25). Search snippets were often
directories (`thechurchmap`, `chamberofcommerce`, `mapquest`, `yellowpages`) or social
pages; the worker correctly refused them as sources. Facebook-only congregations remain
out of reach by design (BRIEF v3.7 makes Facebook optional and this worker never fetches
it).

**Failure detail (4 non-verified facts of 74):** 2 `not_found` (a third-party event page
and a JS-heavy homepage), 1 `fetch_failed` (403 on a bulletin host at recheck time),
1 `partial` (event page). No fabricated address, phone or time survived to delivery;
where the worker cited a page it had not fetched, it blanked the fact.

## 3. Go/no-go bar

| Proposed clause | Result | Verdict |
|---|---|---|
| Recheck pass within 5 points of Muse's | 94.6% vs 82.7% | **pass** |
| Agreement ≥90% on address | 100% where both report (0/13 conflicts) | **pass** |
| Agreement ≥90% on active | 76% all rows; 5/6 diffs are DeepSeek extras, 4 recheck-verified | **literal fail; direction favourable — needs adjudication** |
| `needs_fix` no worse than Muse | Muse 0 rounds; DeepSeek needs 1 mechanical fix round (2 rows: email inside a phone excerpt; address excerpt missing the house number) | **literal fail; row-level recheck failures better (4/25 vs 8/25)** |

## 4. Recommendation

**Go — keep the free `ddgs` search; no paid search API yet.** DeepSeek with a search +
fetch tool is good enough at this job: it verified at a higher rate than Muse on the
same rows, it never contradicted a Muse address, and it was cheaper and faster. Do not
switch to Antigravity on this evidence.

Before it takes real packages:

1. Add a convergence repair: 4/25 rows hit the step limit with no JSON; re-ask with a
   compact transcript or one repair call. This is a harness fix, not a model change.
2. Mechanical excerpt hygiene: strip email addresses, require the full street including
   the house number in `address_excerpt`; then the two validator errors disappear.
3. Owner adjudicates the six active disagreements before accepting the literal 90%
   active-agreement clause.
4. Keep Facebook out of scope (BRIEF v3.7 already does); if Facebook-only records matter,
   that is an argument for a browsing worker, not for a search API.

If, after (3), the owner keeps the literal all-rows 90% active agreement as binding,
this pilot is a **no-go on that clause** and the verifier role should go to Antigravity
(the issue's fallback). The address and recheck bars are met.

If the own-website rate needs to rise above Muse's, the cheapest lever is a paid search
API: **Serper** at about **$6 per 1,000 churches** (5.6 searches × $1/1k) or **Brave**
at about **$28 per 1,000 churches**. Neither is needed at the observed yield.

## 5. Artifacts and reproduction

Code (branch `deepseek-pilot-145`):

- `scripts/deepseek_pilot/search_tools.py` — keyless multi-backend `ddgs` search.
- `scripts/deepseek_pilot/fetch_tools.py` — reuses the ChurchMap recheck fetcher.
- `scripts/deepseek_pilot/worker.py` — DeepSeek tool loop and BRIEF v3.7 prompt.
- `scripts/deepseek_pilot/run_pilot.py` — sample selection, concurrent run, scratch
  `results.csv` / `run_log.md` / `DONE.md` / `cost_log.csv` / `traces/`.
- `scripts/deepseek_pilot/score.py` — `validate_returns.py` + `recheck_sources.py` on
  DeepSeek and on the same Muse rows.
- `scripts/deepseek_pilot/report_numbers.py` — recomputes every count above.

Run (from the repo root):

```bash
analytics/.venv/bin/python scripts/deepseek_pilot/run_pilot.py --wp WP-0070 --sample 25 --workers 4 --max-steps 10
analytics/.venv/bin/python scripts/deepseek_pilot/score.py --wp WP-0070 \
    --ours muse_handoff/returns/pilot_deepseek/WP-0070/results.csv
PILOT_WP=WP-0070 analytics/.venv/bin/python scripts/deepseek_pilot/report_numbers.py
```

Scratch returns: `muse_handoff/returns/pilot_deepseek/WP-0070/` (gitignored; not the
Drive returns, not published). Total DeepSeek spend: **$0.13603** (cap was $3).

## Limits

- One 25-row sample of one package (Los Angeles no-website records), not a population
  estimate. No confidence intervals at this n.
- "Agreement with Muse" is a proxy for correctness, not ground truth; the six active
  disagreements are where that proxy breaks.
- Recheck fetched pages on 2026-12-11; a 403 or a JS-rendered page can fail for reasons
  unrelated to the claim.
- Muse's `minutes_spent` is self-reported; DeepSeek's time is measured row wall time in
  a 4-worker run, so the two are not the same unit.
- No Facebook evidence was used. A worker that needs Facebook-only records is not
  covered by this pilot.
