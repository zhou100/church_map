# DeepSeek verifier pilot (issue #145, section 3)

A small worker that follows the same Drive protocol as Muse: one church per call,
BRIEF v3.7 fact-by-fact sourcing, `validate_returns.py` and `recheck_sources.py` as
the acceptance controls. It exists to test whether DeepSeek plus a search tool can
stand in for Muse (or Antigravity) on verification work.

The report is `docs/deepseek_pilot_2026-12-11.md`.

## Why this shape

DeepSeek's API cannot browse. The worker gives it two tools:

- `search_tools.search` — keyless `ddgs` (DuckDuckGo result APIs), trying several
  backends because each is flaky alone.
- `fetch_tools.FetchSession` — the existing ChurchMap recheck fetcher
  (`analytics/scripts/recheck_sources.py`), so the same robots.txt handling,
  public-address checks, per-host 2 s delay and HTML/PDF text extraction apply.

Facebook, Instagram, YouTube and Vimeo are never fetched. Directories and social
pages are locate-only, as BRIEF S5/F5 require.

## Run

Use the analytics venv; it already has `httpx`, `lxml`, `pypdf` and now `ddgs`:

```bash
analytics/.venv/bin/pip install ddgs

analytics/.venv/bin/python scripts/deepseek_pilot/run_pilot.py \
    --wp WP-0070 --sample 25 --workers 4 --max-steps 10

analytics/.venv/bin/python scripts/deepseek_pilot/score.py --wp WP-0070 \
    --ours muse_handoff/returns/pilot_deepseek/WP-0070/results.csv

PILOT_WP=WP-0070 analytics/.venv/bin/python scripts/deepseek_pilot/report_numbers.py
```

The model is `deepseek/deepseek-v4-flash` through OpenRouter. The key is read from
`OPENROUTER_API_KEY` or the repo's `env.local` (`open_router_key`); nothing prints or
stores it. `--cost-cap` stops new rows above a spend cap (default $3).

## Output (scratch, never ingested)

`muse_handoff/returns/pilot_deepseek/<WP>/`:

- `results.csv` — `results_TEMPLATE_v3.csv` columns, one row per sampled `church_id`.
- `run_log.md`, `DONE.md` — the Drive protocol's manifest and hashes.
- `cost_log.csv` — per-row steps, seconds, tokens and USD.
- `traces/<church_id>.json` — the tool calls and the final row (private excerpts;
  gitignored with the rest of `muse_handoff/returns/`).

`score.py` writes `_score/score.json` plus recheck output for DeepSeek and for the
same Muse rows, so both are judged by the same control.
