"""Reloading raw tables must survive the dbt view layer that depends on them.

The second `rebuild_sidecar.sh` run on an already-built sidecar failed with
`psycopg.errors.DependentObjectsStillExist: cannot drop table raw.churches`
because dbt's stg_churches / mart_coverage_snapshot views still referenced the
raw tables. The loader now drops those dependents with the raw tables, and the
dbt build that follows recreates them.

The test needs an explicitly identified loopback test database; it creates and
drops a disposable database on it, like the other real-SQL tests.
"""
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import uuid

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
import pytest

ROOT = Path(__file__).resolve().parents[1]
LOAD_SNAPSHOT = ROOT / "analytics" / "scripts" / "load_snapshot.py"


def _write_sqlite(path, rows):
    con = sqlite3.connect(path)
    con.execute("DROP TABLE IF EXISTS Churches")
    con.execute(
        """CREATE TABLE Churches (
               church_id INTEGER PRIMARY KEY, name TEXT, address TEXT, city TEXT,
               state TEXT, zip_code TEXT, latitude REAL, longitude REAL,
               website TEXT, phone TEXT, source TEXT, external_id TEXT,
               denomination TEXT, google_address TEXT)"""
    )
    con.executemany(
        "INSERT INTO Churches VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows
    )
    con.commit()
    con.close()


def _load(database_url, sqlite_path):
    env = dict(os.environ)
    env["ANALYTICS_DATABASE_URL"] = database_url
    return subprocess.run(
        [sys.executable, str(LOAD_SNAPSHOT), "--sqlite", str(sqlite_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )


@pytest.fixture
def disposable_db():
    url = os.environ.get("DATABASE_URL")
    if not url:
        pytest.skip("isolated Postgres DATABASE_URL required")
    info = conninfo_to_dict(url)
    dbname = info.get("dbname", "")
    if info.get("host") not in {"127.0.0.1", "localhost", "::1"} or not (
        dbname.endswith("_test") or dbname == "churchmap_test"
    ):
        pytest.fail("refusing non-loopback/non-test database")
    admin = psycopg.connect(url, autocommit=True)
    assert admin.execute("select current_database()").fetchone()[0] == dbname
    name = "churchmap_load_" + uuid.uuid4().hex[:16]
    admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    target = make_conninfo(url, dbname=name)
    try:
        yield admin, target
    finally:
        admin.execute(
            sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
        )
        admin.close()


def test_reload_succeeds_with_dbt_views_on_the_raw_tables(disposable_db, tmp_path):
    _, database_url = disposable_db
    db = tmp_path / "holyhub.db"
    _write_sqlite(
        db,
        [(1, "First fixture", None, "Testville", "CA", None, 1.0, 2.0,
          None, None, "fixture", None, None, None)],
    )
    first = _load(database_url, db)
    assert first.returncode == 0, first.stderr

    # What dbt leaves behind after a build: views over both raw tables.
    with psycopg.connect(database_url) as con:
        con.execute("CREATE SCHEMA dbt_views")
        con.execute(
            "CREATE VIEW dbt_views.stg_churches AS "
            "SELECT church_id, name FROM raw.churches"
        )
        con.execute(
            "CREATE VIEW dbt_views.mart_coverage_snapshot AS "
            "SELECT snapshot_source FROM raw.snapshot_meta"
        )
        con.commit()

    _write_sqlite(
        db,
        [
            (1, "First fixture", None, "Testville", "CA", None, 1.0, 2.0,
             None, None, "fixture", None, None, None),
            (2, "Second fixture", None, "Testville", "CA", None, 3.0, 4.0,
             None, None, "fixture", None, None, None),
        ],
    )
    second = _load(database_url, db)
    assert second.returncode == 0, second.stderr

    with psycopg.connect(database_url) as con:
        assert con.execute("select count(*) from raw.churches").fetchone() == (2,)
        # The dependents go with the dropped tables; dbt recreates them after
        # the load, so none of the old view layer may survive.
        assert con.execute(
            "select count(*) from pg_class c "
            "join pg_namespace n on n.oid = c.relnamespace "
            "where n.nspname = 'dbt_views'"
        ).fetchone() == (0,)
        assert con.execute(
            "select snapshot_source from raw.snapshot_meta"
        ).fetchone() == ("sqlite:holyhub.db",)
