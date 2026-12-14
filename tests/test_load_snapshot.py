"""Reloading raw tables must keep the dbt view layer that depends on them.

The second `rebuild_sidecar.sh` run on an already-built sidecar failed with
`psycopg.errors.DependentObjectsStillExist: cannot drop table raw.churches`
because dbt's stg_churches / mart_coverage_snapshot views still referenced the
raw tables. #182 dropped those dependents with the raw tables, which left a
window: if the dbt build after the load failed, the previous views were gone.
The loader refreshes both raw tables in place inside one transaction instead,
so the existing views stay available until dbt replaces them.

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
        assert con.execute(
            "select snapshot_source from raw.snapshot_meta"
        ).fetchone() == ("sqlite:holyhub.db",)
        # The reload kept the dependent views, and they read the new rows.
        assert con.execute(
            "select count(*) from dbt_views.stg_churches"
        ).fetchone() == (2,)
        assert con.execute(
            "select snapshot_source from dbt_views.mart_coverage_snapshot"
        ).fetchone() == ("sqlite:holyhub.db",)


def test_failed_dbt_build_after_reload_keeps_previous_views_readable(
    disposable_db, tmp_path
):
    _, database_url = disposable_db
    db = tmp_path / "holyhub.db"
    _write_sqlite(
        db,
        [(1, "First fixture", None, "Testville", "CA", None, 1.0, 2.0,
          None, None, "fixture", None, None, None)],
    )
    first = _load(database_url, db)
    assert first.returncode == 0, first.stderr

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
        before = dict(
            con.execute(
                "select c.relname, c.oid from pg_class c "
                "join pg_namespace n on n.oid = c.relnamespace "
                "where n.nspname = 'dbt_views'"
            ).fetchall()
        )

    _write_sqlite(
        db,
        [
            (1, "First fixture", None, "Testville", "CA", None, 1.0, 2.0,
             None, None, "fixture", None, None, None),
            (2, "Second fixture", None, "Testville", "CA", None, 3.0, 4.0,
             None, None, "fixture", None, None, None),
        ],
    )
    reload = _load(database_url, db)
    assert reload.returncode == 0, reload.stderr

    # rebuild_sidecar.sh runs dbt as a separate step after the loader; inject
    # a failing build and read the view layer over a second connection.
    dbt_fails = tmp_path / "dbt-fails"
    dbt_fails.write_text(
        "#!/bin/sh\necho 'injected dbt build failure' >&2\nexit 1\n",
        encoding="utf-8",
    )
    dbt_fails.chmod(0o755)
    failed = subprocess.run([str(dbt_fails)], capture_output=True, text=True)
    assert failed.returncode != 0

    with psycopg.connect(database_url) as reader:
        after = dict(
            reader.execute(
                "select c.relname, c.oid from pg_class c "
                "join pg_namespace n on n.oid = c.relnamespace "
                "where n.nspname = 'dbt_views'"
            ).fetchall()
        )
        assert after == before, "the reload dropped or recreated dependent views"
        assert reader.execute(
            "select count(*) from dbt_views.stg_churches"
        ).fetchone() == (2,)
        assert reader.execute(
            "select name from dbt_views.stg_churches where church_id = 2"
        ).fetchone() == ("Second fixture",)
        assert reader.execute(
            "select snapshot_source from dbt_views.mart_coverage_snapshot"
        ).fetchone() == ("sqlite:holyhub.db",)
