"""After-visit check-ins (#160 part 1, migration 0012): anonymous answers bound
to the exact listed value, abuse limits, and no personal data stored."""
from __future__ import annotations

import os

import psycopg
import pytest
from fastapi.testclient import TestClient

from backend.ratelimit import SlidingWindowLimiter

pg = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="DATABASE_URL not set; check-in SQL needs a real Postgres",
)


def test_sliding_window_limits_per_key_and_recovers():
    lim = SlidingWindowLimiter(limit=2, window_seconds=10)
    assert lim.hit("a", now=0) and lim.hit("a", now=1)
    assert not lim.hit("a", now=2)
    assert lim.hit("b", now=2)
    assert lim.hit("a", now=10.5)


def test_sliding_window_prunes_idle_keys_when_full():
    lim = SlidingWindowLimiter(limit=1, window_seconds=5, max_keys=2)
    assert lim.hit("a", now=0) and lim.hit("b", now=0)
    assert lim.hit("c", now=6)
    assert set(lim._hits) == {"c"}


@pytest.fixture
def db():
    con = psycopg.connect(os.environ["DATABASE_URL"], autocommit=True)
    made = []

    def church(**cols):
        cols = {"name": "Checkin Test", "city": "Testville", "state": "ZQ", **cols}
        cid = con.execute(
            f"INSERT INTO churches ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING church_id",
            list(cols.values())).fetchone()[0]
        made.append(cid)
        return cid

    yield con, church
    if made:
        con.execute("DELETE FROM churches WHERE church_id = ANY(%s)", (made,))
    con.close()


@pytest.fixture
def client():
    from backend.main import app
    from backend.routers import checkins
    checkins.client_limiter.reset()
    with TestClient(app) as c:
        yield c
    checkins.client_limiter.reset()


@pg
def test_checkin_binds_answers_to_the_listed_value(db, client):
    con, church = db
    cid = church(service_times="Sun 10:00 AM", address="1 Main St", service_languages="Mandarin;English")

    r = client.get(f"/api/churches/{cid}/checkins")
    assert r.status_code == 200
    facts = r.json()["facts"]
    assert set(facts) == {"service_time", "address", "language"}  # kids not listed: not asked
    assert facts["address"]["listed"] == "1 Main St, Testville, ZQ"
    assert facts["language"]["listed"] == "Mandarin, English"
    assert facts["service_time"] == {"listed": "Sun 10:00 AM", "yes": 0, "no": 0, "last_answered_at": None}

    r = client.post(f"/api/churches/{cid}/checkins", json={"service_time": "yes", "address": "no"})
    assert r.status_code == 201
    facts = r.json()["facts"]
    assert (facts["service_time"]["yes"], facts["service_time"]["no"]) == (1, 0)
    assert (facts["address"]["yes"], facts["address"]["no"]) == (0, 1)
    assert facts["language"]["last_answered_at"] is None

    # A changed claim starts again from zero; the old answer stays stored.
    con.execute("UPDATE churches SET service_times = 'Sun 11:00 AM' WHERE church_id = %s", (cid,))
    facts = client.get(f"/api/churches/{cid}/checkins").json()["facts"]
    assert facts["service_time"]["yes"] == 0
    stored = con.execute("SELECT service_time_shown FROM visit_checkins WHERE church_id = %s", (cid,)).fetchall()
    assert stored == [("Sun 10:00 AM",)]


@pg
def test_checkin_stores_no_client_data(db, client):
    con, church = db
    cid = church(service_times="Sun 9 AM")
    r = client.post(f"/api/churches/{cid}/checkins", json={"service_time": "yes"},
                    headers={"X-Forwarded-For": "203.0.113.9", "User-Agent": "probe-agent"})
    assert r.status_code == 201
    cols = {row[0] for row in con.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'visit_checkins'")}
    assert not cols & {"ip", "ip_address", "user_agent", "user_id", "email", "comment"}
    row = con.execute("SELECT row_to_json(v)::text FROM visit_checkins v WHERE church_id = %s", (cid,)).fetchone()[0]
    assert "203.0.113.9" not in row and "probe-agent" not in row


@pg
def test_checkin_rejects_empty_unlisted_and_unknown(db, client):
    con, church = db
    cid = church(service_times="Sun 9 AM")
    assert client.post(f"/api/churches/{cid}/checkins", json={}).status_code == 422
    assert client.post(f"/api/churches/{cid}/checkins", json={"kids_program": "yes"}).status_code == 422
    assert client.post(f"/api/churches/{cid}/checkins", json={"service_time": "maybe"}).status_code == 422
    assert client.post(f"/api/churches/{cid}/checkins", json={"service_time": "yes", "name": "x"}).status_code == 422
    assert client.post("/api/churches/999999999/checkins", json={"service_time": "yes"}).status_code == 404
    hidden = church(service_times="Sun 9 AM", scope_status="duplicate")
    assert client.get(f"/api/churches/{hidden}/checkins").status_code == 404
    assert con.execute("SELECT COUNT(*) FROM visit_checkins WHERE church_id = %s", (cid,)).fetchone()[0] == 0


@pg
def test_kids_claim_falls_back_to_the_sites_childrens_programs(db, client):
    con, church = db
    cid = church()
    con.execute(
        "INSERT INTO church_programs (church_id, program_type, age_bands, name_stated, excerpt, source_url,"
        " excerpt_start, excerpt_end, raw_sha256, text_sha256, page_fetched_at, extractor_version)"
        " VALUES (%s, 'during_service', '{children}', 'KidZone', 'KidZone during service',"
        " 'https://example.org', 0, 22, 'x', 'x', now(), 't')", (cid,))
    facts = client.get(f"/api/churches/{cid}/checkins").json()["facts"]
    assert facts == {"kids_program": {"listed": "KidZone", "yes": 0, "no": 0, "last_answered_at": None}}
    con.execute("UPDATE churches SET kids_program = 'Sunday school' WHERE church_id = %s", (cid,))
    assert client.get(f"/api/churches/{cid}/checkins").json()["facts"]["kids_program"]["listed"] == "Sunday school"


@pg
def test_honeypot_and_limits(db, client):
    from backend.routers import checkins
    con, church = db
    cid = church(service_times="Sun 9 AM")
    r = client.post(f"/api/churches/{cid}/checkins", json={"service_time": "yes", "website": "http://spam"})
    assert r.status_code == 201
    assert con.execute("SELECT COUNT(*) FROM visit_checkins WHERE church_id = %s", (cid,)).fetchone()[0] == 0

    # Per connection: five an hour.
    for _ in range(checkins.client_limiter.limit):
        assert client.post(f"/api/churches/{cid}/checkins", json={"service_time": "yes"},
                           headers={"X-Forwarded-For": "198.51.100.1"}).status_code == 201
    r = client.post(f"/api/churches/{cid}/checkins", json={"service_time": "yes"},
                    headers={"X-Forwarded-For": "198.51.100.1"})
    assert r.status_code == 429 and r.headers["retry-after"]

    # Per church, across connections: the daily cap in the database.
    con.execute("INSERT INTO visit_checkins (church_id, service_time_ok, service_time_shown)"
                " SELECT %s, true, 'Sun 9 AM' FROM generate_series(1, %s)",
                (cid, checkins.CHURCH_DAILY_CAP - checkins.client_limiter.limit))
    r = client.post(f"/api/churches/{cid}/checkins", json={"service_time": "yes"},
                    headers={"X-Forwarded-For": "198.51.100.2"})
    assert r.status_code == 429
    assert con.execute("SELECT COUNT(*) FROM visit_checkins WHERE church_id = %s",
                       (cid,)).fetchone()[0] == checkins.CHURCH_DAILY_CAP


@pg
def test_checkins_are_separate_from_ratings(db, client):
    con, church = db
    cid = church(service_times="Sun 9 AM")
    assert client.post(f"/api/churches/{cid}/checkins", json={"service_time": "yes"}).status_code == 201
    detail = client.get(f"/api/churches/{cid}").json()
    assert detail["review_count"] == 0 and detail["avg_rating"] is None
    assert client.get(f"/api/reviews/{cid}").json()["reviews"] == []
