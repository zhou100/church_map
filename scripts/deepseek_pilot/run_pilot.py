"""Run the DeepSeek verifier head-to-head on a sample of a Muse package.

Usage (from the repo root, analytics venv so httpx/lxml/pypdf are present):

    analytics/.venv/bin/python scripts/deepseek_pilot/run_pilot.py \
        --wp WP-0070 --sample 25 --workers 4

Writes into ``muse_handoff/returns/pilot_deepseek/WP-0070/`` (gitignored, never
ingested): results.csv, run_log.md, DONE.md, cost_log.csv and traces/.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import queue
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))

from worker import Chat, DEFAULT_MODEL, COLUMNS, load_key, run_row  # noqa: E402
from fetch_tools import FetchSession  # noqa: E402


def read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def has_fact(r: dict) -> bool:
    return bool(r.get("street_address") or r.get("phone") or r.get("service_times_verbatim")
                or r.get("kids_program_verbatim") or r.get("official_url"))


def select_sample(inputs: list[dict], muse: dict[str, dict], n: int) -> list[dict]:
    """Stratified by what Muse managed, so easy and hard rows are both represented."""
    strata: dict[str, list[dict]] = {"active": [], "unresolved_with_url": [],
                                     "unresolved_facts_no_url": [], "unresolved_nothing": []}
    for r in inputs:
        m = muse.get(r["church_id"], {})
        if m.get("status") == "active":
            s = "active"
        elif m.get("official_url"):
            s = "unresolved_with_url"
        elif has_fact(m):
            s = "unresolved_facts_no_url"
        else:
            s = "unresolved_nothing"
        strata[s].append(r)
    for k in strata:
        strata[k].sort(key=lambda r: r["church_id"])
    quota = {"active": round(n * 0.36), "unresolved_with_url": round(n * 0.32),
             "unresolved_facts_no_url": round(n * 0.16), "unresolved_nothing": 0}
    quota["unresolved_nothing"] = n - sum(quota.values())
    picked, used = [], set()
    for k in ("active", "unresolved_with_url", "unresolved_facts_no_url", "unresolved_nothing"):
        for r in strata[k]:
            if len(picked) >= n:
                break
            if sum(1 for p in picked if _stratum(muse.get(p["church_id"], {})) == k) >= quota[k]:
                break
            picked.append(r)
            used.add(r["church_id"])
    # Fill any shortfall from the remaining rows, preserving the mixed pool.
    for r in sorted(inputs, key=lambda r: r["church_id"]):
        if len(picked) >= n:
            break
        if r["church_id"] not in used:
            picked.append(r)
            used.add(r["church_id"])
    return picked[:n]


def _stratum(m: dict) -> str:
    if m.get("status") == "active":
        return "active"
    if m.get("official_url"):
        return "unresolved_with_url"
    return "unresolved_facts_no_url" if has_fact(m) else "unresolved_nothing"


def run_worker(rows: list[dict], args, today: str, out_dir: Path) -> tuple[list[dict], list[dict], list[dict]]:
    q: queue.Queue = queue.Queue()
    for r in rows:
        q.put(r)
    results: list[dict] = []
    costs: list[dict] = []
    errors: list[dict] = []
    lock = threading.Lock()
    spent = {"usd": 0.0}

    def work() -> None:
        session = FetchSession()
        try:
            while True:
                try:
                    row = q.get_nowait()
                except queue.Empty:
                    return
                if spent["usd"] >= args.cost_cap:
                    with lock:
                        errors.append({"church_id": row["church_id"], "error": "cost cap reached"})
                    continue
                chat = Chat(args.api_key, args.model)
                try:
                    out = run_row(row, chat, session, today, max_steps=args.max_steps,
                                  trace_path=out_dir / "traces" / ("%s.json" % row["church_id"]))
                except Exception as e:  # keep the run alive; report honestly
                    with lock:
                        errors.append({"church_id": row["church_id"], "error": "%s: %s" % (type(e).__name__, e)})
                    q.task_done()
                    continue
                cost = {"church_id": row["church_id"], "model": args.model, "steps": out.pop("_steps", 0),
                        "seconds": out.pop("_seconds", 0), "prompt_tokens": chat.tokens["prompt"],
                        "completion_tokens": chat.tokens["completion"], "cost_usd": round(chat.cost, 6)}
                with lock:
                    results.append(out)
                    costs.append(cost)
                    spent["usd"] += chat.cost
                    print("  %-8s %-42s status=%-10s facts=%d/5 %.1fs $%.5f"
                          % (row["church_id"], (row.get("name") or "")[:40], out["status"],
                             sum(1 for k in ("street_address", "phone", "service_times_verbatim",
                                             "kids_program_verbatim", "status_source_url") if out[k]),
                             cost["seconds"], chat.cost), flush=True)
                q.task_done()
        finally:
            session.close()

    threads = [threading.Thread(target=work, daemon=True) for _ in range(max(1, args.workers))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    order = {r["church_id"]: i for i, r in enumerate(rows)}
    results.sort(key=lambda r: order.get(r["church_id"], 999))
    costs.sort(key=lambda r: order.get(r["church_id"], 999))
    return results, costs, errors


def write_deliverable(results: list[dict], costs: list[dict], errors: list[dict], rows: list[dict],
                      args, out_dir: Path, started: str) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    results_path = out_dir / "results.csv"
    with results_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        for r in results:
            w.writerow({c: r.get(c, "") for c in COLUMNS})

    cost_path = out_dir / "cost_log.csv"
    with cost_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["church_id", "model", "steps", "seconds", "prompt_tokens",
                                          "completion_tokens", "cost_usd"])
        w.writeheader()
        w.writerows(costs)

    total_cost = sum(c["cost_usd"] for c in costs)
    total_sec = sum(c["seconds"] for c in costs)
    n = len(results)
    status_counts: dict[str, int] = {}
    for r in results:
        status_counts[r["status"]] = status_counts.get(r["status"], 0) + 1
    with_facts = {
        "official_url": sum(1 for r in results if r["official_url"]),
        "street_address": sum(1 for r in results if r["street_address"]),
        "phone": sum(1 for r in results if r["phone"]),
        "service_times": sum(1 for r in results if r["service_times_verbatim"]),
        "kids": sum(1 for r in results if r["kids_program_verbatim"]),
        "active": sum(1 for r in results if r["status"] == "active"),
    }

    def sha(p: Path) -> str:
        return hashlib.sha256(p.read_bytes()).hexdigest()

    run_log = out_dir / "run_log.md"
    lines = [
        "# DeepSeek verifier pilot — %s" % args.wp,
        "",
        "Method: DeepSeek `%s` through OpenRouter, with free `ddgs` web search and the" % args.model,
        "ChurchMap re-check fetcher (robots-aware, 2 s per host). One church per call.",
        "Sample: %d rows, stratified by what Muse delivered (active / unresolved+URL / facts / nothing)." % n,
        "",
        "## D9 manifest",
        "",
        "| file | rows | sha256 |",
        "|---|---:|---|",
        "| results.csv | %d | `%s` |" % (n, sha(results_path)),
        "| cost_log.csv | %d | `%s` |" % (len(costs), sha(cost_path)),
        "| run_log.md | — | (this file) |",
        "",
        "## Counts",
        "",
        "- rows: %d" % n,
        "- status: %s" % json.dumps(status_counts, sort_keys=True),
        "- rows with: %s" % json.dumps(with_facts, sort_keys=True),
        "- total model cost: $%.5f (cap $%.2f)" % (total_cost, args.cost_cap),
        "- total model time: %.1f s; per church %.1f s; cost per church $%.5f"
        % (total_sec, total_sec / max(n, 1), total_cost / max(n, 1)),
        "- errors/skipped: %d" % len(errors),
        "",
        "## Access",
        "",
        "- Search: `ddgs` (DuckDuckGo result APIs, no key). Backends tried: html, lite, bing, yandex, duckduckgo, brave, google, yahoo.",
        "- Fetch: `analytics/scripts/recheck_sources.py` Fetcher (ChurchMapBot, robots.txt, per-host delay, public-IP check).",
        "- Facebook/Instagram/YouTube/Vimeo were never fetched; a Page is only a note.",
        "- Paid tools: OpenRouter only (DeepSeek inference). No paid search API was used.",
        "",
        "## Hard rows / uncertain rules",
        "",
        "- No-website records: several rows have no own site; the honest answer is `unresolved` with the activity line.",
        "- Facebook-only congregations cannot be verified by this worker because Facebook is not fetched.",
        "",
        "## Errors / skipped",
        "",
    ]
    for e in errors:
        lines.append("- %s: %s" % (e["church_id"], e["error"]))
    if not errors:
        lines.append("- none")
    lines += ["", "Started %s; finished %s (UTC)." % (started, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")), ""]
    run_log.write_text("\n".join(lines), encoding="utf-8")

    done = out_dir / "DONE.md"
    done.write_text(
        "results.csv  rows=%d  sha256=%s\n" % (n, sha(results_path))
        + "cost_log.csv rows=%d  sha256=%s\n" % (len(costs), sha(cost_path))
        + "run_log.md          sha256=%s\n" % sha(run_log)
        + ("partial: no\n" if len(results) == len(rows) else "partial: yes\n"),
        encoding="utf-8",
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--wp", default="WP-0070")
    ap.add_argument("--sample", type=int, default=25)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--max-steps", type=int, default=12)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--cost-cap", type=float, default=3.0)
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    args.api_key = load_key()
    if not args.api_key:
        raise SystemExit("No OpenRouter/DeepSeek key found (env OPENROUTER_API_KEY or env.local open_router_key).")

    os.chdir(ROOT)
    wp = args.wp
    inputs = read_csv(ROOT / "muse_handoff" / "outbox" / wp / "verify_input.csv")
    muse_rows = read_csv(ROOT / "muse_handoff" / "returns" / ("results_%s.csv" % wp.replace("-", "")))
    muse = {r["church_id"]: r for r in muse_rows}
    rows = select_sample(inputs, muse, args.sample)
    out_dir = Path(args.out) if args.out else (ROOT / "muse_handoff" / "returns" / "pilot_deepseek" / wp)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Save the sampling frame (counts + ids) for reproducibility; no private excerpts.
    (out_dir / "traces").mkdir(parents=True, exist_ok=True)
    (out_dir / "sample.json").write_text(json.dumps(
        {"wp": wp, "model": args.model, "n": len(rows),
         "ids": [r["church_id"] for r in rows],
         "strata": {sid: _stratum(muse.get(sid, {})) for sid in [r["church_id"] for r in rows]}},
        indent=1), encoding="utf-8")

    print("Running %d rows of %s with %s (%d workers)" % (len(rows), wp, args.model, args.workers))
    results, costs, errors = run_worker(rows, args, today, out_dir)
    write_deliverable(results, costs, errors, rows, args, out_dir, started)
    total = sum(c["cost_usd"] for c in costs)
    print("\nWrote %s (%d rows, $%.5f, %.0fs)" % (out_dir, len(results), total, sum(c["seconds"] for c in costs)))


if __name__ == "__main__":
    main()
