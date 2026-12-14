"""Signed-in visitor ratings (#160 part 2): an average only from three
visitors, each rating shown below that, one rating per visitor per day."""
from __future__ import annotations

import os

import psycopg
import pytest
from fastapi.testclient import TestClient

from backend.routers.churches import _row_to_church, _visitor_rating
from backend.routers.reviews import summarize

pg = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="DATABASE_URL not set; rating SQL needs a real Postgres",
)


def test_average_only_from_three_visitors():
    assert _visitor_rating({"review_count": 0}) == {"avg_rating": None, "few_ratings": None}
    assert _visitor_rating({"review_count": 1, "avg_rating": 4.0, "few_ratings": [4.0]}) == \
        {"avg_rating": None, "few_ratings": [4.0]}
    assert _visitor_rating({"review_count": 2, "avg_rating": 4.5, "few_ratings": [5.0, None, 4.0]}) == \
        {"avg_rating": None, "few_ratings": [5.0, 4.0]}
    assert _visitor_rating({"review_count": 3, "avg_rating": 4.3, "few_ratings": None}) == \
        {"avg_rating": 4.3, "few_ratings": None}


def test_detail_dimensions_hidden_under_three_visitors():
    row = {"id": 1, "name": "A", "review_count": 2, "avg_community_warmth": 4.5}
    assert _row_to_church(row, include_dims=True)["dimensions"]["community_warmth"] is None
    row["review_count"] = 3
    assert _row_to_church(row, include_dims=True)["dimensions"]["community_warmth"] == 4.5


def test_summarize_counts_each_dimension_and_averages_from_three():
    reviews = [{"community_warmth": 5}, {"community_warmth": 4, "worship_energy": 3}, {"community_warmth": 3}]
    out = summarize(reviews)
    assert out["dimension_counts"]["community_warmth"] == 3
    assert out["dimensions"]["community_warmth"] == 4.0
    assert out["dimension_counts"]["worship_energy"] == 1
    assert out["dimensions"]["worship_energy"] is None
    assert out["dimension_counts"]["facilities"] == 0


@pytest.fixture
def env():
    con = psycopg.connect(os.environ["DATABASE_URL"], autocommit=True)
    made = []

    def church(**cols):
        cols = {"name": "Rating Test", "city": "Testville", "state": "ZR", **cols}
        cid = con.execute(
            f"INSERT INTO churches ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING church_id",
            list(cols.values())).fetchone()[0]
        made.append(cid)
        return cid

    from backend.auth import get_current_user
    from backend.main import app
    current = {}
    app.dependency_overrides[get_current_user] = lambda: dict(current)

    def as_user(n):
        current.update(google_id=f"rating-test-{n}", name=f"Visitor {n}", avatar_url="", email="")

    with TestClient(app) as client:
        yield con, church, client, as_user
    app.dependency_overrides.pop(get_current_user, None)
    if made:
        con.execute("DELETE FROM reviews WHERE church_id = ANY(%s)", (made,))
        con.execute("DELETE FROM churches WHERE church_id = ANY(%s)", (made,))
    con.execute("DELETE FROM users WHERE google_id LIKE 'rating-test-%%'")
    con.close()


@pg
def test_individual_ratings_until_three_visitors(env):
    con, church, client, as_user = env
    cid = church()
    for n, (rating, warmth) in enumerate([(4, 5), (2, 3)], start=1):
        as_user(n)
        r = client.post("/api/reviews", json={"church_id": cid, "rating": rating, "community_warmth": warmth})
        assert r.status_code == 201, r.text
    con.execute("UPDATE reviews SET created_at = created_at - interval '1 hour' * review_id WHERE church_id = %s", (cid,))

    detail = client.get(f"/api/churches/{cid}").json()
    assert detail["review_count"] == 2 and detail["avg_rating"] is None
    assert sorted(detail["few_ratings"]) == [2.0, 4.0]
    body = client.get(f"/api/reviews/{cid}").json()
    assert body["visitor_count"] == 2
    assert body["dimension_counts"]["community_warmth"] == 2
    assert body["dimensions"]["community_warmth"] is None

    as_user(3)
    assert client.post("/api/reviews", json={"church_id": cid, "rating": 3, "community_warmth": 4}).status_code == 201
    detail = client.get(f"/api/churches/{cid}").json()
    assert detail["avg_rating"] == 3.0 and detail["few_ratings"] is None
    assert client.get(f"/api/reviews/{cid}").json()["dimensions"]["community_warmth"] == 4.0


@pg
def test_one_rating_per_visitor_per_day_and_unknown_church(env):
    con, church, client, as_user = env
    cid = church()
    as_user(1)
    assert client.post("/api/reviews", json={"church_id": cid, "rating": 5}).status_code == 201
    r = client.post("/api/reviews", json={"church_id": cid, "rating": 1})
    assert r.status_code == 429
    con.execute("UPDATE reviews SET created_at = now() - interval '25 hours' WHERE church_id = %s", (cid,))
    assert client.post("/api/reviews", json={"church_id": cid, "rating": 4}).status_code == 201

    assert client.post("/api/reviews", json={"church_id": 999999999, "rating": 5}).status_code == 404
    hidden = church(scope_status="duplicate")
    assert client.post("/api/reviews", json={"church_id": hidden, "rating": 5}).status_code == 404
    assert client.post("/api/reviews", json={"church_id": cid, "rating": 5, "comment": "x" * 1001}).status_code == 422


def test_rating_requires_sign_in():
    from backend.main import app
    with TestClient(app) as client:
        assert client.post("/api/reviews", json={"church_id": 1, "rating": 5}).status_code == 401


@pg
def test_one_visitor_multiple_days_counts_once(env):
    con, church, client, as_user = env
    cid = church()
    as_user(1)
    for rating in (5, 5, 4):
        r = client.post("/api/reviews", json={
            "church_id": cid, "rating": rating,
            "community_warmth": 5, "childrens_programs": 5,
        })
        assert r.status_code == 201, r.text
        # Legitimate cross-day ratings by the same signed-in visitor.
        con.execute(
            "UPDATE reviews SET created_at = created_at - interval '25 hours' WHERE church_id = %s",
            (cid,),
        )

    detail = client.get(f"/api/churches/{cid}").json()
    assert detail["review_count"] == 1
    assert detail["avg_rating"] is None
    assert detail["few_ratings"] == [4.0]
    assert detail["tags"] == []

    body = client.get(f"/api/reviews/{cid}").json()
    assert body["visitor_count"] == 1
    assert body["dimension_counts"]["community_warmth"] == 1
    assert body["dimension_counts"]["childrens_programs"] == 1
    assert body["dimensions"]["community_warmth"] is None
    assert body["dimension_values"]["community_warmth"] == [5.0]


@pg
def test_duplicate_visitor_with_missing_dimensions_counts_visitors_not_rows(env):
    con, church, client, as_user = env
    cid = church()
    as_user(1)
    assert client.post("/api/reviews", json={
        "church_id": cid, "rating": 5,
        "community_warmth": 5, "worship_energy": 1, "childrens_programs": 5,
    }).status_code == 201
    con.execute("UPDATE reviews SET created_at = now() - interval '25 hours' WHERE church_id = %s", (cid,))
    as_user(1)
    assert client.post("/api/reviews", json={
        "church_id": cid, "rating": 4, "community_warmth": 4,
    }).status_code == 201
    as_user(2)
    assert client.post("/api/reviews", json={
        "church_id": cid, "rating": 5, "community_warmth": 3, "worship_energy": 4,
    }).status_code == 201
    as_user(3)
    assert client.post("/api/reviews", json={
        "church_id": cid, "rating": 4, "worship_energy": 5,
    }).status_code == 201

    detail = client.get(f"/api/churches/{cid}").json()
    assert detail["review_count"] == 3
    assert detail["avg_rating"] == 4.3
    assert detail["dimensions"]["worship_energy"] == 3.33
    assert detail["dimensions"]["community_warmth"] is None
    assert detail["dimensions"]["childrens_programs"] is None
    assert detail["tags"] == []

    body = client.get(f"/api/reviews/{cid}").json()
    assert body["visitor_count"] == 3
    assert body["dimension_counts"] == {
        "worship_energy": 3, "community_warmth": 2, "sermon_depth": 0,
        "childrens_programs": 1, "theological_openness": 0, "facilities": 0,
    }
    assert body["dimensions"]["worship_energy"] == 3.33
    assert body["dimensions"]["community_warmth"] is None
    assert sorted(body["dimension_values"]["community_warmth"]) == [3.0, 4.0]
    assert body["dimension_values"]["childrens_programs"] == [5.0]


@pg
def test_legacy_reviews_without_user_id_are_still_distinct_visitors(env):
    con, church, client, as_user = env
    cid = church()
    as_user(1)
    assert client.post("/api/reviews", json={
        "church_id": cid, "rating": 5, "community_warmth": 5,
    }).status_code == 201
    con.execute("UPDATE reviews SET created_at = now() - interval '25 hours' WHERE church_id = %s", (cid,))
    as_user(1)
    assert client.post("/api/reviews", json={
        "church_id": cid, "rating": 4, "community_warmth": 4,
    }).status_code == 201
    con.execute(
        "INSERT INTO reviews (church_id, rating, community_warmth, created_at, reviewer_name) "
        "VALUES (%s, 5, 5, now() - interval '2 hours', 'Legacy one'), "
        "       (%s, 4, NULL, now() - interval '1 hour', 'Legacy two')",
        (cid, cid),
    )

    detail = client.get(f"/api/churches/{cid}").json()
    assert detail["review_count"] == 3
    assert detail["avg_rating"] == 4.3
    body = client.get(f"/api/reviews/{cid}").json()
    assert body["visitor_count"] == 3
    assert body["dimension_counts"]["community_warmth"] == 2
    assert body["dimensions"]["community_warmth"] is None


@pg
def test_duplicate_ratings_do_not_distort_city_or_name_ranking(env):
    con, church, client, as_user = env
    dup = church(name="Rkdup A one visitor", city="Rankdupeville", state="ZR",
                 website_summary="A parish.")
    many = church(name="Rkdup B two visitors", city="Rankdupeville", state="ZR",
                  website_summary="A parish.")
    as_user(1)
    for _ in range(3):
        assert client.post("/api/reviews", json={"church_id": dup, "rating": 5}).status_code == 201
        con.execute(
            "UPDATE reviews SET created_at = created_at - interval '25 hours' WHERE church_id = %s",
            (dup,),
        )
    for n in (2, 3):
        as_user(n)
        assert client.post("/api/reviews", json={"church_id": many, "rating": 4}).status_code == 201

    city_rows = client.get(
        "/api/churches", params={"city": "Rankdupeville", "state": "ZR", "limit": 10}
    ).json()
    assert [r["id"] for r in city_rows] == [many, dup]
    assert [r["review_count"] for r in city_rows] == [2, 1]
    name_rows = client.get(
        "/api/churches", params={"name": "Rkdup", "limit": 10}
    ).json()
    assert [r["id"] for r in name_rows] == [many, dup]


@pg
def test_kids_review_fallback_needs_three_independent_visitors(env):
    con, church, client, as_user = env
    dup = church(name="Rkz dup kids", city="Rankdupeville", state="ZR",
                 website_summary="A parish.", latitude=0.2, longitude=-140.0)
    none = church(name="Rkz no reviews", city="Rankdupeville", state="ZR",
                  website_summary="A parish.", latitude=0.05, longitude=-140.0)
    as_user(1)
    for _ in range(3):
        assert client.post("/api/reviews", json={
            "church_id": dup, "rating": 5, "childrens_programs": 5,
        }).status_code == 201
        con.execute(
            "UPDATE reviews SET created_at = created_at - interval '25 hours' WHERE church_id = %s",
            (dup,),
        )

    rows = client.get("/api/churches", params={
        "city": "Rankdupeville", "state": "ZR", "lat": 0.0, "lon": -140.0,
        "radius_miles": 50, "sort": "for_you", "prefer_kids_need": "kids_ministry",
        "limit": 10,
    }).json()
    assert [r["id"] for r in rows[:2]] == [none, dup]
