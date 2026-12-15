"""Route dbt's duplicate matches so a duplicate never stops intake.

Reads analytics.mart_new_congregation_directory_matches (built by dbt) and writes:

* exact pairs (same normalized name + verified/directory/published address) to
  ``<CHURCHMAP_SEEDS_DIR>/dedup_auto.csv``; build_seeds.py merges that file into
  CANDIDATE_DUPLICATES, so the next rebuild excludes them automatically;
* everything else (a weak Census-only match) to
  ``<CHURCHMAP_PRIVATE_DIR>/duplicate_review_queue.csv`` for a human, without
  failing the dbt build.

Matched candidates are set aside from mart_new_congregations and listed in
mart_new_congregation_directory_matches, so a duplicate never blocks a pull or
reaches publication. Run by drive_sync.rebuild() after every successful dbt build.
"""
from __future__ import annotations

import csv
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from muse_handoff.dataless_io import allow_dataless_materialization  # noqa: E402

allow_dataless_materialization()

SEEDS = Path(os.environ.get("CHURCHMAP_SEEDS_DIR", str(ROOT / "analytics/dbt/seeds")))
PRIVATE = Path(os.environ.get("CHURCHMAP_PRIVATE_DIR", str(Path.home() / "churchmap-private")))
EXACT = {"verified_address", "directory_address", "published_congregation"}
COLS = ["candidate_id", "church_id", "matched_on", "detected_at"]


def connect():
    import psycopg2  # noqa: PLC0415 (analytics venv only)

    return psycopg2.connect(
        host=os.environ.get("ANALYTICS_PGHOST", "localhost"),
        port=int(os.environ.get("ANALYTICS_PGPORT", "5433")),
        user=os.environ.get("ANALYTICS_PGUSER", "analytics"),
        dbname=os.environ.get("ANALYTICS_PGDATABASE", "churchmap_analytics"),
    )


def append(path: Path, rows: list[dict]) -> None:
    """Merge by candidate_id and replace the file atomically (temp + rename)."""
    existing: dict[str, dict] = {}
    if path.exists():
        with path.open(encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                key = (r.get("candidate_id") or "").strip()
                if key:
                    existing[key] = r
    for r in rows:
        existing[r["candidate_id"]] = r
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLS, extrasaction="ignore")
        w.writeheader()
        w.writerows(sorted(existing.values(), key=lambda r: r.get("candidate_id") or ""))
    tmp.replace(path)


def main() -> int:
    try:
        con = connect()
    except Exception as exc:  # no database means no mart: nothing to route
        print(f"dedup_review: no database ({exc}); skipped", file=sys.stderr)
        return 0
    try:
        with con.cursor() as cur:
            try:
                cur.execute(
                    "select candidate_id, church_id, matched_on "
                    "from analytics.mart_new_congregation_directory_matches")
                rows = cur.fetchall()
            except Exception as exc:  # first build has no mart yet
                con.rollback()
                print(f"dedup_review: mart not built ({exc}); skipped", file=sys.stderr)
                return 0
    finally:
        con.close()

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    exact = [dict(candidate_id=c, church_id=str(ch), matched_on=m, detected_at=now)
             for c, ch, m in rows if m in EXACT]
    review = [dict(candidate_id=c, church_id=str(ch), matched_on=m, detected_at=now)
              for c, ch, m in rows if m not in EXACT]
    if exact:
        append(SEEDS / "dedup_auto.csv", exact)
    if review:
        append(PRIVATE / "duplicate_review_queue.csv", review)
    print(f"dedup_review: {len(exact)} exact -> dedup_auto.csv, "
          f"{len(review)} review -> duplicate_review_queue.csv")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
