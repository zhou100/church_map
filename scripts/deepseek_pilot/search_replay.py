"""Replay the exact search queries of a pilot run through one backend.

Used to measure "searches per church" for ddgs without rerunning the full agent
loop: the Tavily run already produced the query workload; replaying it through
``ddgs_search`` shows whether the keyless backend can serve the same queries.

    analytics/.venv/bin/python scripts/deepseek_pilot/search_replay.py \
        --traces /tmp/measure_50/traces --backend ddgs
"""
from __future__ import annotations

import argparse
import glob
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import search_tools as st  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--traces", required=True)
    ap.add_argument("--backend", choices=("ddgs", "tavily"), default="ddgs")
    ap.add_argument("--delay", type=float, default=0.3)
    ap.add_argument("--limit-queries", type=int, default=0, help="0 = all")
    args = ap.parse_args()

    traces = sorted(glob.glob(str(Path(args.traces) / "*.json")))
    rows = 0
    queries = successes = empties = 0
    per_row = []
    started = time.time()
    for f in traces:
        d = json.load(open(f, encoding="utf-8"))
        qs = [t.get("query") for t in d.get("trace", []) if t.get("tool") == "search" and t.get("query")]
        rows += 1
        row_ok = 0
        for q in qs:
            if args.limit_queries and queries >= args.limit_queries:
                break
            queries += 1
            if args.backend == "ddgs":
                hits = st.ddgs_search(q, max_results=8)
            else:
                try:
                    hits = st.tavily_search(q, max_results=8)
                except Exception:
                    hits = []
            if hits:
                successes += 1
                row_ok += 1
            else:
                empties += 1
            time.sleep(args.delay)
        per_row.append({"row": Path(f).stem, "queries": len(qs), "served": row_ok})
    elapsed = max(time.time() - started, 0.001)
    print(json.dumps({
        "backend": args.backend,
        "rows": rows,
        "queries": queries,
        "queries_per_row": round(queries / max(rows, 1), 2),
        "successful": successes,
        "empty": empties,
        "success_rate": round(successes / max(queries, 1), 4),
        "elapsed_s": round(elapsed, 1),
        "queries_per_hour": round(successes / elapsed * 3600),
        "rows_with_all_queries_served": sum(1 for r in per_row if r["served"] == r["queries"]),
        "search_stats": st.stats_snapshot(),
    }, indent=2))


if __name__ == "__main__":
    main()
