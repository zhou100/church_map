"""dbt seed --full-refresh keeps dependent views unless the seed schema changed.

dbt's default seed refresh drops each seed table CASCADE, which removes the
view layer that depends on it; a later failure then leaves intake without
analytics.int_location_readiness. The project macro truncates matching seeds
in place and only falls back to drop/recreate for a schema change.
"""

import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
import pytest

ROOT = Path(__file__).resolve().parents[1]
MACRO = ROOT / "analytics" / "dbt" / "macros" / "reset_csv_table.sql"


def _dbt_binary():
    beside_python = Path(sys.executable).with_name("dbt")
    if beside_python.is_file():
        return str(beside_python)
    return shutil.which("dbt")


@pytest.fixture
def seed_test_db():
    url = os.environ.get("DATABASE_URL")
    if not url:
        pytest.skip("isolated Postgres DATABASE_URL required")
    dbt = _dbt_binary()
    if not dbt:
        pytest.skip("dbt binary not installed")
    info = conninfo_to_dict(url)
    dbname = info.get("dbname", "")
    if info.get("host") not in {"127.0.0.1", "localhost", "::1"} or not (
        dbname.endswith("_test") or dbname == "churchmap_test"
    ):
        pytest.fail("refusing non-loopback/non-test database")
    admin = psycopg.connect(url, autocommit=True)
    name = "churchmap_seed_refresh_" + uuid.uuid4().hex[:12]
    admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    target = make_conninfo(url, dbname=name)
    try:
        yield dbt, info, name
    finally:
        admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
        admin.close()


def _write_project(tmp_path, label_type):
    project = tmp_path / "project"
    (project / "macros").mkdir(parents=True, exist_ok=True)
    (project / "models").mkdir(exist_ok=True)
    (project / "seeds").mkdir(exist_ok=True)
    shutil.copy2(MACRO, project / "macros" / "reset_csv_table.sql")
    (project / "seeds" / "sample.csv").write_text(
        "id,label,at\n1,10,2026-01-01 00:00:00+00\n2,20,2026-01-02 00:00:00+00\n",
        encoding="utf-8",
    )
    (project / "dbt_project.yml").write_text(
        "name: seed_refresh_test\n"
        "version: '1.0'\n"
        "config-version: 2\n"
        "profile: seed_refresh_test\n"
        'seed-paths: ["seeds"]\n'
        'macro-paths: ["macros"]\n'
        "target-path: target\n"
        "seeds:\n"
        "  seed_refresh_test:\n"
        "    +schema: seeds\n"
        "    sample:\n"
        f"      +column_types: {{id: int8, label: {label_type}, at: timestamptz}}\n",
        encoding="utf-8",
    )
    (project / "profiles.yml").write_text(
        "seed_refresh_test:\n"
        "  target: test\n"
        "  outputs:\n"
        "    test:\n"
        "      type: postgres\n"
        "      host: \"{{ env_var('SEED_TEST_HOST') }}\"\n"
        "      port: \"{{ env_var('SEED_TEST_PORT') | int }}\"\n"
        "      user: \"{{ env_var('SEED_TEST_USER') }}\"\n"
        "      password: \"{{ env_var('SEED_TEST_PASSWORD') }}\"\n"
        "      dbname: \"{{ env_var('SEED_TEST_DB') }}\"\n"
        "      schema: analytics\n"
        "      threads: 4\n",
        encoding="utf-8",
    )
    return project


def _seed(project, dbt, info, dbname):
    env = dict(os.environ)
    env.update({
        "SEED_TEST_HOST": str(info.get("host", "localhost")),
        "SEED_TEST_PORT": str(info.get("port", 5432)),
        "SEED_TEST_USER": str(info.get("user", "postgres")),
        "SEED_TEST_PASSWORD": str(info.get("password", "") or ""),
        "SEED_TEST_DB": dbname,
        "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
    })
    return subprocess.run(
        [dbt, "seed", "--project-dir", str(project), "--profiles-dir", str(project),
         "--full-refresh", "--quiet", "--no-partial-parse"],
        capture_output=True, text=True, env=env, timeout=120,
    )


def _db_url(info, dbname):
    base = {key: value for key, value in info.items() if value is not None and key != "dbname"}
    return make_conninfo("", dbname=dbname, **base)


def test_matching_seed_schema_truncates_and_keeps_dependent_views(seed_test_db, tmp_path):
    dbt, info, dbname = seed_test_db
    project = _write_project(tmp_path, "text")
    first = _seed(project, dbt, info, dbname)
    assert first.returncode == 0, first.stdout + first.stderr

    with psycopg.connect(_db_url(info, dbname), autocommit=True) as con:
        con.execute(
            "CREATE VIEW analytics_seeds.sample_view AS "
            "SELECT id, label, at FROM analytics_seeds.sample"
        )

    second = _seed(project, dbt, info, dbname)
    assert second.returncode == 0, second.stdout + second.stderr
    with psycopg.connect(_db_url(info, dbname)) as con:
        assert con.execute(
            "select to_regclass('analytics_seeds.sample_view')"
        ).fetchone()[0] is not None
        assert con.execute("select count(*) from analytics_seeds.sample_view").fetchone() == (2,)


def test_changed_seed_type_recreates_seed_and_its_dependent_view(seed_test_db, tmp_path):
    dbt, info, dbname = seed_test_db
    project = _write_project(tmp_path, "text")
    first = _seed(project, dbt, info, dbname)
    assert first.returncode == 0, first.stdout + first.stderr
    with psycopg.connect(_db_url(info, dbname), autocommit=True) as con:
        con.execute(
            "CREATE VIEW analytics_seeds.sample_view AS "
            "SELECT id, label, at FROM analytics_seeds.sample"
        )

    _write_project(tmp_path, "integer")
    second = _seed(project, dbt, info, dbname)
    assert second.returncode == 0, second.stdout + second.stderr
    with psycopg.connect(_db_url(info, dbname)) as con:
        # The schema change takes the drop/recreate path, so CASCADE removed
        # the stale view and the new column type is in place.
        assert con.execute(
            "select to_regclass('analytics_seeds.sample_view')"
        ).fetchone()[0] is None
        column_type = con.execute(
            "select data_type from information_schema.columns "
            "where table_schema='analytics_seeds' and table_name='sample' and column_name='label'"
        ).fetchone()[0]
        assert column_type == "integer"
