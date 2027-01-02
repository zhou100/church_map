#!/usr/bin/env python3
"""Readiness-label recheck list for the Muse package builder (B3).

    analytics/.venv/bin/python analytics/scripts/readiness_recheck.py --out recheck_list.csv
    analytics/.venv/bin/python analytics/scripts/readiness_recheck.py --run-free

The list comes from analytics.mart_readiness_recheck: kept visit_ready/call_first
labels from 21 days before their 60-day expiry (day 39 onward), with expired rows
in their own list_status='expired' list. Labels stay until a check passes or an
R7 removal reason is confirmed; age never clears them.

The free same-site recheck we already have (recheck_sources.py) runs first: --run-free
passes the current list's subjects to recheck_sources.py over the existing raw
return files, updating only those subjects' facts. Rebuild dbt after it; remaining
due rows are then the package-builder list for Muse.
"""
from __future__ import annotations

import argparse
import csv
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COLUMNS = ("subject_type", "subject_id", "church_id", "current_label", "keep_reason",
           "keep_started_at", "grace_until", "recheck_due_at", "days_until_expiry",
           "list_status", "as_of_date")


def fetch_rows(url: str) -> list[dict]:
    import psycopg
    from psycopg.rows import dict_row
    with psycopg.connect(url, row_factory=dict_row) as con:
        return con.execute(
            "select " + ", ".join(COLUMNS) +
            " from analytics.mart_readiness_recheck order by grace_until, subject_type, subject_id"
        ).fetchall()


def write_list(rows: list[dict], out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def run_free(rows: list[dict]) -> int:
    subjects = sorted({str(r["subject_id"]) for r in rows if r.get("subject_id")})
    if not subjects:
        print("no due labels for free same-site recheck")
        return 0
    files = sorted(set((ROOT / "muse_handoff" / "returns").glob("results*.csv")) |
                   set((ROOT / "muse_handoff" / "returns").glob("new_candidates*.csv")))
    if not files:
        print(f"free same-site recheck: {len(subjects)} subject(s), no raw return files")
        return 0
    fd, tmp_name = tempfile.mkstemp(prefix="readiness_recheck_", suffix=".csv")
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["subject_id"])
            writer.writerows((s,) for s in subjects)
        proc = subprocess.run(
            [sys.executable, str(ROOT / "analytics" / "scripts" / "recheck_sources.py"),
             "--subjects-from", tmp_name, *[str(f) for f in files]],
            cwd=str(ROOT),
        )
        return proc.returncode
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", type=Path, default=None, help="write the recheck list CSV")
    ap.add_argument("--run-free", action="store_true",
                    help="run the free same-site recheck for the due subjects first")
    args = ap.parse_args(argv)
    url = os.environ.get("ANALYTICS_DATABASE_URL", "").strip()
    if not url:
        print("ANALYTICS_DATABASE_URL is not set", file=sys.stderr)
        return 2
    rows = fetch_rows(url)
    if args.run_free:
        return run_free(rows)
    if args.out:
        write_list(rows, args.out)
        print(f"recheck list: {len(rows)} row(s) -> {args.out}")
        return 0
    for row in rows:
        print(",".join("" if row.get(c) is None else str(row.get(c)) for c in COLUMNS))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
