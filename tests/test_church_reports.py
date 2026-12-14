"""Wrong-info reports (#160, migration 0013): anonymous, minimal, rate
limited, and readable only with the crawl admin token."""
from __future__ import annotations

import os

import psycopg
import pytest
from fastapi.testclient import TestClient

pg = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="DATABASE_URL not set; report SQL needs a real Postgres",
)
TOKEN = "test-crawl-token"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("CRAWL_TOKEN", TOKEN)
    con = psycopg.connect(os.environ["DATABASE_URL"], autocommit=True)
    made = []

    def church(**cols):
        cols = {"name": "Report Test", "city": "Testville", "state": "ZT", **cols}
        cid = con.execute(
            f"INSERT INTO churches ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING church_id",
            list(cols.values())).fetchone()[0]
        made.append(cid)
        return cid

    from backend.main import app
    from backend.routers import reports
    reports.client_limiter.reset()
    with TestClient(app) as client:
        yield con, church, client
    reports.client_limiter.reset()
    if made:
        con.execute("DELETE FROM churches WHERE church_id = ANY(%s)", (made,))
    con.close()


def admin(client, **params):
    return client.get("/api/admin/reports", params=params, headers={"X-Crawl-Token": TOKEN})


@pg
def test_report_lands_in_the_admin_queue_without_client_data(env):
    con, church, client = env
    cid = church()
    r = client.post(f"/api/churches/{cid}/reports",
                    json={"field": "service_time", "reason": "out_of_date", "note": "  Now 11 AM  "},
                    headers={"X-Forwarded-For": "203.0.113.7", "User-Agent": "probe-agent"})
    assert r.status_code == 201
    body = admin(client).json()
    mine = [x for x in body["reports"] if x["church_id"] == cid]
    assert len(mine) == 1
    assert {k: mine[0][k] for k in ("field", "reason", "note", "status", "church_name")} == \
        {"field": "service_time", "reason": "out_of_date", "note": "Now 11 AM", "status": "open",
         "church_name": "Report Test"}
    assert body["total"] >= 1
    cols = {row[0] for row in con.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'church_reports'")}
    assert cols == {"id", "church_id", "field", "reason", "note", "status", "created_at"}
    row = con.execute("SELECT row_to_json(r)::text FROM church_reports r WHERE church_id = %s", (cid,)).fetchone()[0]
    assert "203.0.113.7" not in row and "probe-agent" not in row
    # Reports never touch the church or the public profile.
    assert client.get(f"/api/churches/{cid}").json()["service_times"] is None


@pg
def test_admin_queue_needs_the_crawl_token(env):
    _, _, client = env
    assert client.get("/api/admin/reports").status_code == 403
    assert client.get("/api/admin/reports", headers={"X-Crawl-Token": "nope"}).status_code == 403
    assert client.get("/api/admin/reports", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 403
    assert admin(client, status="bogus").status_code == 400
    assert admin(client, status="resolved").status_code == 200


def test_admin_queue_closed_when_no_token_configured(monkeypatch):
    monkeypatch.delenv("CRAWL_TOKEN", raising=False)
    from backend.main import app
    with TestClient(app) as client:
        assert client.get("/api/admin/reports", headers={"X-Crawl-Token": ""}).status_code == 503


@pg
def test_report_validation(env):
    con, church, client = env
    cid = church()
    post = lambda body: client.post(f"/api/churches/{cid}/reports", json=body).status_code  # noqa: E731
    assert post({"field": "service_time"}) == 422
    assert post({"field": "nope", "reason": "wrong"}) == 422
    assert post({"field": "address", "reason": "wrong", "note": "x" * 281}) == 422
    assert post({"field": "address", "reason": "wrong", "email": "a@b.c"}) == 422
    assert post({"field": "other", "reason": "other"}) == 422
    assert post({"field": "other", "reason": "other", "note": "   "}) == 422
    assert client.post("/api/churches/999999999/reports", json={"field": "listing", "reason": "closed_or_moved"}).status_code == 404
    hidden = church(scope_status="out_of_scope")
    assert client.post(f"/api/churches/{hidden}/reports", json={"field": "listing", "reason": "duplicate"}).status_code == 404
    assert con.execute("SELECT COUNT(*) FROM church_reports WHERE church_id = %s", (cid,)).fetchone()[0] == 0


@pg
def test_honeypot_and_limits(env):
    from backend.routers import reports
    con, church, client = env
    cid = church()
    body = {"field": "phone", "reason": "wrong"}
    assert client.post(f"/api/churches/{cid}/reports", json={**body, "website": "x"}).status_code == 201
    assert con.execute("SELECT COUNT(*) FROM church_reports WHERE church_id = %s", (cid,)).fetchone()[0] == 0

    ip = {"X-Forwarded-For": "198.51.100.3"}
    for _ in range(reports.client_limiter.limit):
        assert client.post(f"/api/churches/{cid}/reports", json=body, headers=ip).status_code == 201
    assert client.post(f"/api/churches/{cid}/reports", json=body, headers=ip).status_code == 429

    con.execute("INSERT INTO church_reports (church_id, field, reason)"
                " SELECT %s, 'phone', 'wrong' FROM generate_series(1, %s)",
                (cid, reports.CHURCH_DAILY_CAP - reports.client_limiter.limit))
    r = client.post(f"/api/churches/{cid}/reports", json=body, headers={"X-Forwarded-For": "198.51.100.4"})
    assert r.status_code == 429
    assert con.execute("SELECT COUNT(*) FROM church_reports WHERE church_id = %s",
                       (cid,)).fetchone()[0] == reports.CHURCH_DAILY_CAP
