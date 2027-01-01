"""Behavior tests for the Mac intake's read-only published-column refresh (N1)."""
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from analytics.scripts import refresh_published as rp
from analytics.scripts.load_snapshot import COLUMNS


class _Result:
    def __init__(self, rows=None, row=None):
        self._rows = rows or []
        self._row = row

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._row


class _Copy:
    def __init__(self, rows):
        self.rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def write_row(self, row):
        self.rows.append(tuple(row))


class _SidecarCursor:
    def __init__(self, log, meta_rows):
        self.log = log
        self.meta_rows = meta_rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.log.append((sql, params))
        if "SELECT count(*) FROM raw.snapshot_meta" in sql:
            self._last = _Result(row=(self.meta_rows,))
        return self

    def fetchone(self):
        return self._last.fetchone()

    def copy(self, sql):
        self.log.append((sql, None))
        copied = []
        self.log.append(("COPY_ROWS", copied))
        return _Copy(copied)


class _Sidecar:
    def __init__(self, log, meta_rows=0):
        self.log = log
        self.meta_rows = meta_rows
        self.cursor_obj = _SidecarCursor(log, meta_rows)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self.cursor_obj

    def commit(self):
        self.log.append(("COMMIT", None))


class _Prod:
    def __init__(self, cols, rows, taken_at):
        self.cols = cols
        self.rows = rows
        self.taken_at = taken_at
        self.read_only = False
        self.log = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.log.append((sql, params))
        if "information_schema.columns" in sql:
            return [(c,) for c in self.cols]
        if "transaction_timestamp" in sql:
            return _Result(row=(self.taken_at,))
        if "WITH latest AS" in sql:
            return _Result(rows=self.rows)
        return _Result(row=(None,))


def _row(cid=1):
    return (cid, "Name", "1 Main St", "City", "CA", "90001", 37.0, -122.0,
            None, None, "osm", "ext-1", None, True, "visit_ready",
            "2026-12-20T00:00:00Z", "2026-12-21T00:00:00Z")


def _install_fakes(monkeypatch, prod, sidecar):
    state = {"calls": []}

    def connect(url, **kw):
        state["calls"].append(url)
        if url == "prod":
            if isinstance(prod, Exception):
                raise prod
            return prod
        return sidecar
    monkeypatch.setattr(rp.psycopg, "connect", connect)
    return state


def test_refresh_replaces_rows_adds_old_sidecar_columns_and_marks_available(monkeypatch, capsys):
    sidecar_log = []
    sidecar = _Sidecar(sidecar_log)
    taken = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
    prod = _Prod(list(rp.PROD_REQUIRED), [_row()], taken)
    _install_fakes(monkeypatch, prod, sidecar)
    assert rp.refresh("prod", "sidecar") == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"step": "refresh_published", "status": "ok", "rows": 1}
    sqls = [sql for sql, _ in sidecar_log]
    assert any("ALTER TABLE raw.churches ADD COLUMN IF NOT EXISTS verified_at" in s for s in sqls)
    assert any("ALTER TABLE raw.churches ADD COLUMN IF NOT EXISTS label_verified_at" in s for s in sqls)
    assert any("ALTER TABLE raw.churches ADD COLUMN IF NOT EXISTS readiness_status" in s for s in sqls)
    assert any("ALTER TABLE raw.churches ADD COLUMN IF NOT EXISTS church_id" in s for s in sqls)
    assert any("TRUNCATE raw.churches, raw.snapshot_meta" == s for s in sqls)
    copy_rows = next(rows for sql, rows in sidecar_log if sql == "COPY_ROWS")
    assert copy_rows == [_row()]
    meta_insert = [params for sql, params in sidecar_log if "INSERT INTO raw.snapshot_meta" in sql]
    assert meta_insert and meta_insert[0][0] == "readonly:public.churches"
    # Production without the new stored column falls back to verified_at.
    prod_sql = "\n".join(sql for sql, _ in prod.log)
    assert "COALESCE(c.readiness_verified_at, c.verified_at)" not in prod_sql
    assert "WHERE field = 'readiness_status'" in prod_sql


def test_refresh_read_failure_keeps_rows_completes_schema_and_marks_unavailable(monkeypatch, capsys):
    sidecar_log = []
    sidecar = _Sidecar(sidecar_log, meta_rows=1)
    _install_fakes(monkeypatch, RuntimeError("private production detail"), sidecar)
    assert rp.refresh("prod", "sidecar") == 1
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert out["status"] == "failed"
    assert "private production detail" not in captured.out
    sqls = [sql for sql, _ in sidecar_log]
    assert any("ALTER TABLE raw.churches ADD COLUMN IF NOT EXISTS verified_at" in s for s in sqls)
    assert any("ALTER TABLE raw.churches ADD COLUMN IF NOT EXISTS label_verified_at" in s for s in sqls)
    assert not any("TRUNCATE" in s for s in sqls)
    updates = [p for sql, p in sidecar_log if "UPDATE raw.snapshot_meta" in sql]
    assert updates and "readiness_source_available = false" in [
        sql for sql, _ in sidecar_log if "UPDATE raw.snapshot_meta" in sql][0]


def test_refresh_uses_stored_verified_fallback_when_production_has_it(monkeypatch, capsys):
    sidecar_log = []
    prod = _Prod(list(rp.PROD_REQUIRED) + ["readiness_verified_at"], [_row()],
                 datetime.now(timezone.utc))
    _install_fakes(monkeypatch, prod, _Sidecar(sidecar_log))
    assert rp.refresh("prod", "sidecar") == 0
    assert any("COALESCE(c.readiness_verified_at, c.verified_at)" in sql for sql, _ in prod.log)
