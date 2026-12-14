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
    assert cols == {"id", "church_id", "field", "reason", "note", "status", "created_at",
                    "resolution_note", "closed_at"}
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
        assert client.patch("/api/admin/reports/1", json={"status": "resolved"},
                            headers={"X-Crawl-Token": ""}).status_code == 503


def close(client, rid, body, token=TOKEN):
    return client.patch(f"/api/admin/reports/{rid}", json=body, headers={"X-Crawl-Token": token})


def report(con, cid, field="phone"):
    return con.execute("INSERT INTO church_reports (church_id, field, reason, note)"
                       " VALUES (%s, %s, 'wrong', 'visitor words') RETURNING id", (cid, field)).fetchone()[0]


def ids(client, **params):
    return {x["id"] for x in admin(client, limit=200, **params).json()["reports"]}


@pg
def test_closing_a_report_moves_it_between_status_queues(env):
    con, church, client = env
    cid = church()
    fixed, ignored, still_open = report(con, cid), report(con, cid), report(con, cid)
    before = con.execute("SELECT row_to_json(c)::text FROM churches c WHERE church_id = %s", (cid,)).fetchone()[0]

    r = close(client, fixed, {"status": "resolved", "note": "  Phone updated from site  "})
    assert r.status_code == 200
    body = r.json()
    assert {k: body[k] for k in ("id", "status", "note", "resolution_note")} == \
        {"id": fixed, "status": "resolved", "note": "visitor words",
         "resolution_note": "Phone updated from site"}
    assert body["closed_at"] is not None
    r = close(client, ignored, {"status": "dismissed", "note": "   "})
    assert r.status_code == 200 and r.json()["resolution_note"] is None

    # Default list is open only; each closed report appears under its status.
    assert still_open in ids(client) and not {fixed, ignored} & ids(client)
    assert fixed in ids(client, status="resolved") and ignored not in ids(client, status="resolved")
    assert ignored in ids(client, status="dismissed") and fixed not in ids(client, status="dismissed")
    listed = next(x for x in admin(client, status="resolved", limit=200).json()["reports"] if x["id"] == fixed)
    assert listed["resolution_note"] == "Phone updated from site" and listed["closed_at"] == body["closed_at"]
    assert next(x for x in admin(client, limit=200).json()["reports"]
                if x["id"] == still_open)["closed_at"] is None

    # Closing a report never edits the church.
    assert con.execute("SELECT row_to_json(c)::text FROM churches c WHERE church_id = %s",
                       (cid,)).fetchone()[0] == before


@pg
def test_a_closed_report_keeps_its_first_decision(env):
    con, church, client = env
    rid = report(con, church())
    first = close(client, rid, {"status": "resolved", "note": "done"}).json()
    r = close(client, rid, {"status": "dismissed", "note": "changed my mind"})
    assert r.status_code == 409 and "resolved" in r.json()["detail"]
    row = con.execute("SELECT status, resolution_note, closed_at FROM church_reports WHERE id = %s",
                      (rid,)).fetchone()
    assert (row[0], row[1], row[2].isoformat()) == ("resolved", "done", first["closed_at"])


@pg
def test_close_report_auth_and_validation(env):
    con, church, client = env
    rid = report(con, church())
    assert client.patch(f"/api/admin/reports/{rid}", json={"status": "resolved"}).status_code == 403
    assert close(client, rid, {"status": "resolved"}, token="nope").status_code == 403
    assert client.patch(f"/api/admin/reports/{rid}", json={"status": "resolved"},
                        headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 403
    assert close(client, rid, {"status": "open"}).status_code == 422
    assert close(client, rid, {"status": "bogus"}).status_code == 422
    assert close(client, rid, {}).status_code == 422
    assert close(client, rid, {"status": "resolved", "note": "x" * 281}).status_code == 422
    assert close(client, rid, {"status": "resolved", "church_id": 1}).status_code == 422
    assert close(client, 999999999999, {"status": "resolved"}).status_code == 404
    assert con.execute("SELECT status FROM church_reports WHERE id = %s", (rid,)).fetchone()[0] == "open"
    # The database refuses a closed status without its time, whatever the writer.
    with pytest.raises(psycopg.errors.CheckViolation):
        con.execute("UPDATE church_reports SET status = 'resolved' WHERE id = %s", (rid,))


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
