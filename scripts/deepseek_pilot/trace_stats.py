"""Counts from the pilot traces (searches, fetches, agent convergence), no excerpts.

    PILOT_WP=WP-0070 analytics/.venv/bin/python scripts/deepseek_pilot/trace_stats.py
"""
from __future__ import annotations

import collections
import glob
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from search_tools import classify  # noqa: E402

WP = os.environ.get("PILOT_WP", "WP-0070")
BASE = ROOT / "muse_handoff" / "returns" / "pilot_deepseek" / WP


def main() -> None:
    files = sorted(glob.glob(str(BASE / "traces" / "*.json")))
    searches = fetches = zero_searches = rows_any_hit = rows_own = no_json = no_json_own = 0
    verdicts: collections.Counter = collections.Counter()
    step_counts = []
    backends: collections.Counter = collections.Counter()
    for f in files:
        d = json.load(open(f, encoding="utf-8"))
        tr = d.get("trace", [])
        s = [t for t in tr if t.get("tool") == "search"]
        ft = [t for t in tr if t.get("tool") == "fetch"]
        searches += len(s)
        fetches += len(ft)
        zero_searches += sum(1 for t in s if t.get("n", 0) == 0)
        backends.update(t.get("backend") or "unknown" for t in s)
        rows_any_hit += 1 if any(t.get("n", 0) > 0 for t in s) else 0
        for t in ft:
            verdicts[t.get("verdict")] += 1
        own = [t for t in ft if t.get("verdict") == "fetched"
               and classify(t.get("final_url") or t.get("url")) == "other"]
        rows_own += 1 if own else 0
        step_counts.append(d.get("steps", 0))
        if "no parseable" in (d.get("out", {}).get("notes") or ""):
            no_json += 1
            no_json_own += 1 if own else 0
    n = len(files)
    print(json.dumps({
        "traces": n,
        "searches": searches, "searches_per_row": round(searches / max(n, 1), 1),
        "zero_result_searches": zero_searches,
        "searches_by_backend": dict(backends),
        "rows_with_any_hit": rows_any_hit,
        "rows_with_non_directory_fetch": rows_own,
        "fetches": fetches, "fetch_verdicts": dict(verdicts),
        "rows_without_json": no_json, "rows_without_json_but_candidate": no_json_own,
        "steps_avg": round(sum(step_counts) / max(n, 1), 1),
    }, indent=2))


if __name__ == "__main__":
    main()
