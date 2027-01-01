"""Load a sanitized churches snapshot into the analytics sidecar's `raw` schema.

Week one reads the local SQLite snapshot (`holyhub.db`). A production read-only
export can replace it later, with separate approval. Only map-relevant columns
are copied: no Google reviews, editorial, photos or hours, and no users or reviews.
`google_address` is reduced to a boolean until the Google terms check is done.

    analytics/.venv/bin/python analytics/scripts/load_snapshot.py [--sqlite holyhub.db]

Connection: ANALYTICS_DATABASE_URL (default: local sidecar on port 5433).
"""
from __future__ import annotations

import argparse
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import psycopg

DEFAULT_URL = "postgresql://analytics@localhost:5433/churchmap_analytics"
COLUMNS = [
    ("church_id", "bigint primary key"),
    ("name", "text"),
    ("address", "text"),
    ("city", "text"),
    ("state", "text"),
    ("zip_code", "text"),
    ("latitude", "double precision"),
    ("longitude", "double precision"),
    ("website", "text"),
    ("phone", "text"),
    ("source", "text"),
    ("external_id", "text"),
    ("denomination", "text"),
    ("has_google_address", "boolean"),
    ("readiness_status", "text"),
    ("verified_at", "text"),
    ("label_verified_at", "text"),
]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sqlite", default="holyhub.db")
    args = ap.parse_args()
    path = Path(args.sqlite)
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    available = {r[1] for r in src.execute("PRAGMA table_info(Churches)")}

    def pick(name: str) -> str:
        return name if name in available else "NULL"

    rows = src.execute(
        f"""SELECT church_id, name, address, city, state, zip_code, latitude, longitude,
               website, phone, source, external_id, denomination,
               TRIM(COALESCE(google_address, '')) != '',
               {pick('readiness_status')},
               {pick('verified_at')},
               {pick('label_verified_at')}
           FROM Churches"""
    ).fetchall()
    taken_at = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)

    with psycopg.connect(os.environ.get("ANALYTICS_DATABASE_URL", DEFAULT_URL), autocommit=False) as con:
        cur = con.cursor()
        cur.execute("CREATE SCHEMA IF NOT EXISTS raw")
        # dbt materializes a view layer over both raw tables (stg_churches and
        # mart_coverage_snapshot, plus their dependents). Refresh the rows in
        # place instead of dropping the tables: CASCADE would remove that view
        # layer, and a dbt build that later failed would leave the dependents
        # missing. One transaction also keeps the old rows visible on other
        # connections until the new snapshot is complete.
        cur.execute(
            "CREATE TABLE IF NOT EXISTS raw.churches ("
            + ", ".join(f"{c} {t}" for c, t in COLUMNS)
            + ")"
        )
        # Additive columns for sidecars created before readiness fields were
        # captured; existing views and grants stay untouched.
        for col, typ in COLUMNS:
            plain_type = typ.replace(" primary key", "")
            cur.execute(f"ALTER TABLE raw.churches ADD COLUMN IF NOT EXISTS {col} {plain_type}")
        cur.execute(
            "CREATE TABLE IF NOT EXISTS raw.snapshot_meta ("
            "snapshot_source text, snapshot_taken_at timestamptz, loaded_at timestamptz, "
            "readiness_source_available boolean)"
        )
        cur.execute(
            "ALTER TABLE raw.snapshot_meta ADD COLUMN IF NOT EXISTS "
            "readiness_source_available boolean"
        )
        cur.execute("TRUNCATE raw.churches, raw.snapshot_meta")
        with cur.copy("COPY raw.churches (" + ", ".join(c for c, _ in COLUMNS) + ") FROM STDIN") as cp:
            for r in rows:
                cp.write_row(list(r[:-4]) + [bool(r[-4]), r[-3], r[-2], r[-1]])
        ready = {"readiness_status", "verified_at", "label_verified_at"} <= available
        cur.execute(
            "INSERT INTO raw.snapshot_meta "
            "(snapshot_source, snapshot_taken_at, loaded_at, readiness_source_available) "
            "VALUES (%s, %s, now(), %s)",
            (f"sqlite:{path.name}", taken_at, ready),
        )
        con.commit()
    print(f"loaded {len(rows)} churches from {path} (snapshot {taken_at:%Y-%m-%d})")


if __name__ == "__main__":
    main()
