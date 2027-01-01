"""Refresh the Mac sidecar's published columns from production, read-only.

The Mac intake needs the current readiness label, its publish date and the
published columns the dbt rules compare with before every build. This uses the
publisher database URL the intake already has (``PUBLISH_DATABASE_URL``), opens
the production transaction read-only, and replaces ``raw.churches`` in the local
analytics sidecar from ``public.churches`` plus the label's own ``publish_log``
date. Missing sidecar columns are added automatically so an old sidecar works
on the first cycle.

On a production read failure the sidecar schema is still completed and
``raw.snapshot_meta.readiness_source_available`` is set false; the cycle may
build, but publishing skips every readiness_status change and records the
failure in its status. Output is counts/status only; rows and credentials are
never printed.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from analytics.scripts.load_snapshot import COLUMNS

DEFAULT_URL = "postgresql://analytics@localhost:5433/churchmap_analytics"
PROD_REQUIRED = (
    "church_id", "name", "address", "city", "state", "zip_code", "latitude",
    "longitude", "website", "phone", "source", "external_id", "denomination",
    "google_address", "readiness_status", "verified_at",
)


class RefreshError(RuntimeError):
    pass


def _write_schema(cur) -> None:
    cur.execute("CREATE SCHEMA IF NOT EXISTS raw")
    cur.execute(
        "CREATE TABLE IF NOT EXISTS raw.churches ("
        + ", ".join(f"{c} {t}" for c, t in COLUMNS)
        + ")"
    )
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


def _set_available(sidecar_url: str, available: bool, source: str, taken_at,
                   rows=()) -> None:
    with psycopg.connect(sidecar_url, connect_timeout=15, prepare_threshold=None) as con:
        with con.cursor() as cur:
            _write_schema(cur)
            if available:
                cur.execute("TRUNCATE raw.churches, raw.snapshot_meta")
                with cur.copy("COPY raw.churches (" + ", ".join(c for c, _ in COLUMNS)
                              + ") FROM STDIN") as cp:
                    for r in rows:
                        cp.write_row(list(r))
                cur.execute(
                    "INSERT INTO raw.snapshot_meta "
                    "(snapshot_source, snapshot_taken_at, loaded_at, readiness_source_available) "
                    "VALUES (%s, %s, now(), true)",
                    (source, taken_at),
                )
            else:
                cur.execute("SELECT count(*) FROM raw.snapshot_meta")
                if cur.fetchone()[0]:
                    cur.execute(
                        "UPDATE raw.snapshot_meta SET readiness_source_available = false, "
                        "loaded_at = now()"
                    )
                else:
                    cur.execute(
                        "INSERT INTO raw.snapshot_meta "
                        "(snapshot_source, snapshot_taken_at, loaded_at, readiness_source_available) "
                        "VALUES (%s, now(), now(), false)",
                        (source,),
                    )
        con.commit()


def _production_columns(con) -> set[str]:
    return {r[0] for r in con.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = 'churches'"
    )}


def refresh(prod_url: str | None = None, sidecar_url: str | None = None) -> int:
    prod_url = prod_url or os.environ.get("PUBLISH_DATABASE_URL", "").strip()
    sidecar_url = sidecar_url or os.environ.get("ANALYTICS_DATABASE_URL", DEFAULT_URL)
    if not prod_url:
        try:
            _set_available(sidecar_url, False, "unavailable", None)
        except Exception:
            pass
        print(json.dumps({"step": "refresh_published", "status": "failed",
                          "error_code": "publish_database_url_missing"}))
        return 1
    try:
        with psycopg.connect(prod_url, connect_timeout=15, prepare_threshold=None) as prod:
            prod.read_only = True
            prod.execute("SET LOCAL statement_timeout = '30s'")
            cols = _production_columns(prod)
            missing = [c for c in PROD_REQUIRED if c not in cols]
            if missing:
                raise RefreshError("production_shape")
            verified = ("COALESCE(c.readiness_verified_at, c.verified_at)"
                        if "readiness_verified_at" in cols else "c.verified_at")
            taken_at = prod.execute("SELECT transaction_timestamp()").fetchone()[0]
            rows = prod.execute(
                f"""
                WITH latest AS (
                    SELECT DISTINCT ON (church_id, new_value)
                           church_id, new_value, published_at
                      FROM public.publish_log
                     WHERE field = 'readiness_status'
                     ORDER BY church_id, new_value, published_at DESC
                )
                SELECT c.church_id, c.name, c.address, c.city, c.state, c.zip_code,
                       c.latitude, c.longitude, c.website, c.phone, c.source,
                       c.external_id, c.denomination,
                       COALESCE(btrim(c.google_address) <> '', false),
                       c.readiness_status,
                       to_char({verified} AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'),
                       to_char(l.published_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')
                  FROM public.churches c
                  LEFT JOIN latest l
                    ON l.church_id = c.church_id
                   AND l.new_value = c.readiness_status
                 ORDER BY c.church_id
                """
            ).fetchall()
        if not rows:
            raise RefreshError("production_empty")
        _set_available(sidecar_url, True, "readonly:public.churches", taken_at, rows)
    except Exception as error:
        try:
            _set_available(sidecar_url, False, "unavailable", None)
        except Exception:
            pass
        code = str(error) if isinstance(error, RefreshError) else type(error).__name__
        print(json.dumps({"step": "refresh_published", "status": "failed",
                          "error_code": code}))
        return 1
    print(json.dumps({"step": "refresh_published", "status": "ok", "rows": len(rows)}))
    return 0


def main(argv: list[str] | None = None) -> int:
    # Keep the same simple CLI contract as the other intake helpers.
    args = sys.argv[1:] if argv is None else argv
    if args:
        print(json.dumps({"step": "refresh_published", "status": "failed",
                          "error_code": "arguments"}))
        return 2
    return refresh()


if __name__ == "__main__":
    raise SystemExit(main())
