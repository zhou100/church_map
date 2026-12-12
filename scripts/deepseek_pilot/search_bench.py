"""Measure the ddgs rate-limit ceiling per hour (the free search backend).

Runs real church queries from a package input at a fixed pace with the production
``ddgs_search`` path and stops at the first sustained run of empty results, which
is how DuckDuckGo rate-limiting shows up here. Prints counts only.

    analytics/.venv/bin/python scripts/deepseek_pilot/search_bench.py \
        --wp WP-0070 --max-queries 150 --delay 0.6 --max-seconds 900
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import search_tools as st  # noqa: E402


def load_queries(wp: str) -> list[str]:
    path = ROOT / "muse_handoff" / "outbox" / wp / "verify_input.csv"
    queries = []
    if path.exists():
        for r in csv.DictReader(path.open(encoding="utf-8-sig")):
            name = (r.get("name") or "").strip()
            city = (r.get("city") or "").strip()
            state = (r.get("state") or "").strip()
            if name:
                queries.append("%s %s %s church" % (name, city, state))
    if not queries:
        queries = ["First Baptist Church Los Angeles CA", "Saint Ann Catholic Church Kaufman TX"]
    return queries


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--wp", default="WP-0070")
    ap.add_argument("--max-queries", type=int, default=150)
    ap.add_argument("--delay", type=float, default=0.6)
    ap.add_argument("--max-seconds", type=float, default=900)
    ap.add_argument("--fail-streak", type=int, default=3)
    args = ap.parse_args()

    queries = load_queries(args.wp)
    started = time.time()
    attempted = successes = empties = 0
    first_fail_at = None
    streak = 0
    stop_reason = "max queries"
    for i in range(args.max_queries):
        if time.time() - started > args.max_seconds:
            stop_reason = "max seconds"
            break
        q = queries[i % len(queries)]
        hits = st.ddgs_search(q, max_results=8)
        attempted += 1
        if hits:
            successes += 1
            streak = 0
        else:
            empties += 1
            if first_fail_at is None:
                first_fail_at = time.time() - started
            streak += 1
            if streak >= args.fail_streak:
                stop_reason = "rate limit: %d consecutive empty results" % streak
                break
        time.sleep(args.delay)
    elapsed = max(time.time() - started, 0.001)
    rate = successes / elapsed
    print(json.dumps({
        "wp": args.wp,
        "attempted": attempted,
        "successful": successes,
        "empty": empties,
        "delay_s": args.delay,
        "elapsed_s": round(elapsed, 1),
        "success_per_hour_observed": round(rate * 3600),
        "attempts_per_hour_observed": round(attempted / elapsed * 3600),
        "first_empty_at_s": round(first_fail_at, 1) if first_fail_at is not None else None,
        "stopped": stop_reason,
        "ceiling_reached": stop_reason.startswith("rate limit"),
        "search_stats": st.stats_snapshot(),
    }, indent=2))


if __name__ == "__main__":
    main()
