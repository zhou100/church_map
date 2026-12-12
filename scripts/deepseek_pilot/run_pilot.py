"""Run the DeepSeek verifier head-to-head on a sample of a Muse package.

Usage (from the repo root, analytics venv so httpx/lxml/pypdf are present):

    analytics/.venv/bin/python scripts/deepseek_pilot/run_pilot.py \
        --wp WP-0070 --kind verify --sample 25 --workers 4
    analytics/.venv/bin/python scripts/deepseek_pilot/run_pilot.py \
        --wp WP-0066 --kind worship --sample 25 --workers 4

Writes into ``muse_handoff/returns/pilot_deepseek/<WP>/`` (gitignored, never
ingested): the package-format CSV, run_log.md, DONE.md, cost_log.csv and traces/.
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

from worker import Chat, COLUMNS, WORSHIP_COLUMNS, DEFAULT_MODEL, load_key, run_row  # noqa: E402
from fetch_tools import FetchSession  # noqa: E402
from search_tools import stats_snapshot  # noqa: E402


def read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def has_fact(r: dict) -> bool:
    return bool(r.get("street_address") or r.get("phone") or r.get("service_times_verbatim")
                or r.get("kids_program_verbatim") or r.get("official_url"))


def _stratum_verify(m: dict) -> str:
    if m.get("status") == "active":
        return "active"
    if m.get("official_url"):
        return "unresolved_with_url"
    return "unresolved_facts_no_url" if has_fact(m) else "unresolved_nothing"


def select_sample(inputs: list[dict], muse: dict[str, dict], n: int) -> list[dict]:
    """Stratified by what Muse managed, so easy and hard rows are both represented."""
    strata: dict[str, list[dict]] = {"active": [], "unresolved_with_url": [],
                                     "unresolved_facts_no_url": [], "unresolved_nothing": []}
    for r in inputs:
        strata[_stratum_verify(muse.get(r["church_id"], {}))].append(r)
    for k in strata:
        strata[k].sort(key=lambda r: r["church_id"])
    quota = {"active": round(n * 0.36), "unresolved_with_url": round(n * 0.32),
             "unresolved_facts_no_url": round(n * 0.16)}
    quota["unresolved_nothing"] = n - sum(quota.values())
    picked, used = [], set()
    for k in ("active", "unresolved_with_url", "unresolved_facts_no_url", "unresolved_nothing"):
        for r in strata[k]:
            if len(picked) >= n or sum(1 for p in picked if _stratum_verify(muse.get(p["church_id"], {})) == k) >= quota[k]:
                break
            picked.append(r)
            used.add(r["church_id"])
    for r in sorted(inputs, key=lambda r: r["church_id"]):
        if len(picked) >= n:
            break
        if r["church_id"] not in used:
            picked.append(r)
            used.add(r["church_id"])
    return picked[:n]


def select_sample_worship(inputs: list[dict], muse: dict[str, dict], n: int) -> list[dict]:
    """Keep the Muse mix of yes / no / unknown worship-location answers."""
    strata: dict[str, list[dict]] = {"yes": [], "no": [], "unknown": []}
    for r in inputs:
        ans = (muse.get(r["subject_id"], {}).get("address_is_worship_location") or "unknown").lower()
        strata[ans if ans in strata else "unknown"].append(r)
    for k in strata:
        strata[k].sort(key=lambda r: r["subject_id"])
    total = max(len(inputs), 1)
    quota = {k: round(n * len(strata[k]) / total) for k in strata}
    picked, used = [], set()
    for k in ("yes", "no", "unknown"):
        for r in strata[k]:
            if len(picked) >= n or sum(1 for p in picked if _ans(muse, p["subject_id"]) == k) >= max(quota[k], 0):
                break
            picked.append(r)
            used.add(r["subject_id"])
    for r in sorted(inputs, key=lambda r: r["subject_id"]):
        if len(picked) >= n:
            break
        if r["subject_id"] not in used:
            picked.append(r)
            used.add(r["subject_id"])
    return picked[:n]


def _ans(muse: dict, sid: str) -> str:
    v = (muse.get(sid, {}).get("address_is_worship_location") or "unknown").lower()
    return v if v in ("yes", "no", "unknown") else "unknown"


def run_worker(rows: list[dict], args, today: str, out_dir: Path, mode: str) -> tuple[list[dict], list[dict], list[dict]]:
    q: queue.Queue = queue.Queue()
    for r in rows:
        q.put(r)
    results, costs, errors = [], [], []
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
                        errors.append({"id": row_id(row), "error": "cost cap reached"})
                    continue
                chat = Chat(args.api_key, args.model)
                try:
                    out = run_row(row, chat, session, today, max_steps=args.max_steps,
                                  trace_path=out_dir / "traces" / ("%s.json" % row_id(row)), mode=mode)
                except Exception as e:  # keep the run alive; report honestly
                    with lock:
                        errors.append({"id": row_id(row), "error": "%s: %s" % (type(e).__name__, e)})
                    continue
                cost = {"row_id": row_id(row), "model": args.model, "steps": out.pop("_steps", 0),
                        "seconds": out.pop("_seconds", 0), "prompt_tokens": chat.tokens["prompt"],
                        "completion_tokens": chat.tokens["completion"], "cost_usd": round(chat.cost, 6)}
                with lock:
                    results.append(out)
                    costs.append(cost)
                    spent["usd"] += chat.cost
                    answer = out["status"] if mode == "verify" else out["address_is_worship_location"]
                    print("  %-14s %-40s answer=%-9s %.1fs $%.5f"
                          % (row_id(row), (row.get("name") or "")[:38], answer, cost["seconds"], chat.cost), flush=True)
        finally:
            session.close()

    threads = [threading.Thread(target=work, daemon=True) for _ in range(max(1, args.workers))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    order = {row_id(r): i for i, r in enumerate(rows)}
    results.sort(key=lambda r: order.get(row_id(r), 999))
    costs.sort(key=lambda r: order.get(r["row_id"], 999))
    return results, costs, errors


def row_id(r: dict) -> str:
    return r.get("church_id") or r.get("subject_id") or ""


def write_deliverable(results: list[dict], costs: list[dict], errors: list[dict], rows: list[dict],
                      args, out_dir: Path, started: str, mode: str) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    fname = "results.csv" if mode == "verify" else "worship_location.csv"
    cols = COLUMNS if mode == "verify" else WORSHIP_COLUMNS
    out_csv = out_dir / fname
    with out_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in results:
            w.writerow({c: r.get(c, "") for c in cols})

    cost_path = out_dir / "cost_log.csv"
    with cost_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["row_id", "model", "steps", "seconds", "prompt_tokens",
                                          "completion_tokens", "cost_usd"])
        w.writeheader()
        w.writerows(costs)

    total_cost = sum(c["cost_usd"] for c in costs)
    total_sec = sum(c["seconds"] for c in costs)
    n = len(results)
    if mode == "verify":
        summary = {
            "status": {s: sum(1 for r in results if r["status"] == s) for s in sorted({r["status"] for r in results})},
            "with_address": sum(1 for r in results if r["street_address"]),
            "with_service": sum(1 for r in results if r["service_times_verbatim"]),
            "with_official_url": sum(1 for r in results if r["official_url"]),
        }
    else:
        summary = {
            "answers": {a: sum(1 for r in results if r["address_is_worship_location"] == a)
                        for a in ("yes", "no", "unknown")},
            "with_worship_address": sum(1 for r in results if r["worship_street_address"]),
            "with_source": sum(1 for r in results if r["source_url"]),
            "no_json": sum(1 for r in results if "no parseable" in r["notes"]),
        }

    def sha(p: Path) -> str:
        return hashlib.sha256(p.read_bytes()).hexdigest()

    run_log = out_dir / "run_log.md"
    lines = [
        "# DeepSeek verifier pilot — %s (%s)" % (args.wp, mode),
        "",
        "Method: DeepSeek `%s` through OpenRouter, with free `ddgs` web search and the" % args.model,
        "ChurchMap re-check fetcher (robots-aware, 2 s per host). One congregation per call.",
        "Sample: %d rows, stratified by what Muse delivered." % n,
        "",
        "## D9 manifest",
        "",
        "| file | rows | sha256 |",
        "|---|---:|---|",
        "| %s | %d | `%s` |" % (fname, n, sha(out_csv)),
        "| cost_log.csv | %d | `%s` |" % (len(costs), sha(cost_path)),
        "| run_log.md | — | (this file) |",
        "",
        "## Counts",
        "",
        "- rows: %d" % n,
        "- %s" % json.dumps(summary, sort_keys=True),
        "- total model cost: $%.5f (cap $%.2f)" % (total_cost, args.cost_cap),
        "- total model time: %.1f s; per church %.1f s; cost per church $%.5f"
        % (total_sec, total_sec / max(n, 1), total_cost / max(n, 1)),
        "- errors/skipped: %d" % len(errors),
        "",
        "## Access",
        "",
        "- Search: `ddgs` (DuckDuckGo result APIs, no key). Backends tried: html, lite, bing, yandex, duckduckgo, brave, google, yahoo.",
        "- Fetch: `analytics/scripts/recheck_sources.py` Fetcher (ChurchMapBot, robots.txt, per-host delay, public-IP check).",
        "- Facebook/Instagram/YouTube/Vimeo were never fetched.",
        "- Paid tools: OpenRouter only (DeepSeek inference). No paid search API was used.",
        "",
        "## Search backends",
        "",
        "- `%s`" % json.dumps(stats_snapshot(), sort_keys=True),
        "",
        "## Errors / skipped",
        "",
    ]
    for e in errors:
        lines.append("- %s: %s" % (e["id"], e["error"]))
    if not errors:
        lines.append("- none")
    lines += ["", "Started %s; finished %s (UTC)." % (started, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")), ""]
    run_log.write_text("\n".join(lines), encoding="utf-8")

    done = out_dir / "DONE.md"
    done.write_text(
        "%s  rows=%d  sha256=%s\n" % (fname, n, sha(out_csv))
        + "cost_log.csv rows=%d  sha256=%s\n" % (len(costs), sha(cost_path))
        + "run_log.md          sha256=%s\n" % sha(run_log)
        + ("partial: no\n" if len(results) == len(rows) else "partial: yes\n"),
        encoding="utf-8",
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--wp", default="WP-0070")
    ap.add_argument("--kind", choices=("verify", "worship"), default="verify")
    ap.add_argument("--sample", type=int, default=25)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--max-steps", type=int, default=10)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--cost-cap", type=float, default=3.0)
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    args.api_key = load_key()
    if not args.api_key:
        raise SystemExit("No OpenRouter/DeepSeek key found (env OPENROUTER_API_KEY or env.local open_router_key).")

    os.chdir(ROOT)
    wp, mode = args.wp, args.kind
    if mode == "verify":
        inputs = read_csv(ROOT / "muse_handoff" / "outbox" / wp / "verify_input.csv")
        muse_rows = read_csv(ROOT / "muse_handoff" / "returns" / ("results_%s.csv" % wp.replace("-", "")))
        muse = {r["church_id"]: r for r in muse_rows}
        rows = select_sample(inputs, muse, args.sample)
        id_key = "church_id"
    else:
        inputs = read_csv(ROOT / "muse_handoff" / "outbox" / wp / "worship_location_input.csv")
        muse_rows = read_csv(ROOT / "muse_handoff" / "returns" / ("worship_location_%s.csv" % wp.replace("-", "")))
        muse = {r["subject_id"]: r for r in muse_rows}
        rows = select_sample_worship(inputs, muse, args.sample)
        id_key = "subject_id"

    out_dir = Path(args.out) if args.out else (ROOT / "muse_handoff" / "returns" / "pilot_deepseek" / wp)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (out_dir / "traces").mkdir(parents=True, exist_ok=True)
    (out_dir / "sample.json").write_text(json.dumps(
        {"wp": wp, "kind": mode, "model": args.model, "n": len(rows),
         "ids": [r[id_key] for r in rows]}, indent=1), encoding="utf-8")

    print("Running %d rows of %s (%s) with %s (%d workers)" % (len(rows), wp, mode, args.model, args.workers))
    results, costs, errors = run_worker(rows, args, today, out_dir, mode)
    write_deliverable(results, costs, errors, rows, args, out_dir, started, mode)
    total = sum(c["cost_usd"] for c in costs)
    print("\nWrote %s (%d rows, $%.5f, %.0fs)" % (out_dir, len(results), total, sum(c["seconds"] for c in costs)))
    print("search backends:", json.dumps(stats_snapshot(), sort_keys=True))


if __name__ == "__main__":
    main()
