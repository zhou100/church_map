"""Demand ordering, backoff and freshness on a real Postgres (#104).

The old query ordered only by ``last_try``, so never-tried churches came back
in table order. The new one puts priority metros first (seed in
``backend/data/metro_demand.json``) and keeps the 48-hour failure backoff and
30-day freshness windows unchanged. A mock cannot establish any of that, so
this runs against an isolated Postgres with the real migrations applied
(``DATABASE_URL``; CI provides one). Rows are rolled back afterwards.
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta

import pytest
from psycopg import AsyncConnection

from backend.db.repository import CrawlRepository
from backend.demand_priority import order_for_due

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="DATABASE_URL not set; the due query needs a real Postgres",
)


class _MineRepo(CrawlRepository):
    """Keep the query's ORDER BY, but only this test's rows."""

    def __init__(self, con, church_ids):
        super().__init__(con)
        self.church_ids = set(church_ids)

    async def churches_due_for_fetch(self, limit, fresh_days, **kwargs):
        targets = await super().churches_due_for_fetch(
            10_000, fresh_days, **kwargs
        )
        mine = [t for t in targets if t["church_id"] in self.church_ids]
        return mine[:limit]


async def _seed(con):
    """One church per rule under test. Returns (now, ids, plain rows)."""
    now = (await (await con.execute("SELECT NOW()")).fetchone())[0]

    async def church(name, city, state):
        cur = await con.execute(
            """
            INSERT INTO churches (name, city, state, website)
            VALUES (%s, %s, %s, %s)
            RETURNING church_id
            """,
            (name, city, state, f"https://demand-{name.replace(' ', '-')}.test/"),
        )
        return (await cur.fetchone())[0]

    async def artifact(church_id, status, fetched_at):
        await con.execute(
            """
            INSERT INTO raw_crawl_artifacts
                (church_id, url, kind, http_status, content_hash, r2_key, fetched_at)
            VALUES (%s, %s, 'homepage', %s, %s, %s, %s)
            """,
            (church_id, f"https://demand-{church_id}.test/", status,
             f"hash-{church_id}", f"raw/demand/{church_id}.html", fetched_at),
        )

    ids = {
        # Inserted first so the old nulls-first order starts outside the metros.
        "orderville": await church("demand orderville", "Orderville", "ZZ"),
        "seattle": await church("demand seattle never", "Seattle", "WA"),
        "brooklyn": await church("demand brooklyn never", "Brooklyn", "NY"),
        "stale_nyc": await church("demand brooklyn stale", "Brooklyn", "NY"),
        "fresh_nyc": await church("demand brooklyn fresh", "Brooklyn", "NY"),
        "backoff_sea": await church("demand seattle backoff", "Seattle", "WA"),
        "fresh_nyc2": await church("demand brooklyn fresh 2", "Brooklyn", "NY"),
        "old_attempt_sea": await church("demand seattle old", "Seattle", "WA"),
        "stale_ord": await church("demand orderville stale", "Orderville", "ZZ"),
    }

    # Homepage 200 older than 30 days: due, coverage counts it as covered/stale.
    await artifact(ids["stale_nyc"], 200, now - timedelta(days=60))
    # Fresh: 5 and 10 days inside the 30-day window.
    await artifact(ids["fresh_nyc"], 200, now - timedelta(days=5))
    await artifact(ids["fresh_nyc2"], 200, now - timedelta(days=10))
    # Failed attempts: 2 hours inside the 48-hour backoff, 3 days outside it.
    await artifact(ids["backoff_sea"], 500, now - timedelta(hours=2))
    await artifact(ids["old_attempt_sea"], 500, now - timedelta(days=3))
    await artifact(ids["stale_ord"], 200, now - timedelta(days=40))

    place = {
        "orderville": ("Orderville", "ZZ"),
        "seattle": ("Seattle", "WA"),
        "brooklyn": ("Brooklyn", "NY"),
        "stale_nyc": ("Brooklyn", "NY"),
        "fresh_nyc": ("Brooklyn", "NY"),
        "backoff_sea": ("Seattle", "WA"),
        "fresh_nyc2": ("Brooklyn", "NY"),
        "old_attempt_sea": ("Seattle", "WA"),
        "stale_ord": ("Orderville", "ZZ"),
    }
    attempts = {
        "stale_nyc": (now - timedelta(days=60), now - timedelta(days=60)),
        "fresh_nyc": (now - timedelta(days=5), now - timedelta(days=5)),
        "fresh_nyc2": (now - timedelta(days=10), now - timedelta(days=10)),
        "backoff_sea": (None, now - timedelta(hours=2)),
        "old_attempt_sea": (None, now - timedelta(days=3)),
        "stale_ord": (now - timedelta(days=40), now - timedelta(days=40)),
    }
    rows = []
    for label, church_id in ids.items():
        city, state = place[label]
        last_ok, last_try = attempts.get(label, (None, None))
        rows.append({
            "church_id": church_id, "city": city, "state": state,
            "website": f"https://demand-{church_id}.test/",
            "last_ok": last_ok, "last_try": last_try,
        })
    return now, ids, rows


def test_demand_order_prefers_priority_metros_and_keeps_backoff_and_freshness():
    async def main():
        con = await AsyncConnection.connect(
            os.environ["DATABASE_URL"], prepare_threshold=None
        )
        try:
            now, ids, rows = await _seed(con)
            repo = _MineRepo(con, ids.values())

            due = await repo.churches_due_for_fetch(10_000, 30)
            ordered = [t["church_id"] for t in due]

            # New York (rank 1) before Seattle (rank 15) before the non-metro
            # city; inside a metro, never-tried before the older attempt.
            assert ordered[:2] == [ids["brooklyn"], ids["stale_nyc"]]
            assert ordered[2:4] == [ids["seattle"], ids["old_attempt_sea"]]
            assert ordered[4] == ids["orderville"]
            assert set(ordered[4:]) == {ids["orderville"], ids["stale_ord"]}

            # The 30-day freshness window still excludes homepage 200s.
            assert ids["fresh_nyc"] not in ordered
            assert ids["fresh_nyc2"] not in ordered
            # The 48-hour failure backoff still excludes a recent failed attempt.
            assert ids["backoff_sea"] not in ordered
            # An old failed attempt is due again.
            assert ids["old_attempt_sea"] in ordered
            # A stale success is due again.
            assert ids["stale_ord"] in ordered

            # The Python mirror of the rules agrees with the SQL, so the report's
            # fixture mode is not proving a different rule.
            expected = [
                row["church_id"]
                for row in order_for_due(rows, now, fresh_days=30, backoff_hours=48)
            ]
            assert ordered == expected

            # The single slot goes to the top metro, not to table order.
            first = await repo.churches_due_for_fetch(1, 30)
            assert [t["church_id"] for t in first] == [ids["brooklyn"]]
        finally:
            await con.rollback()
            await con.close()

    asyncio.run(main())


def test_database_report_reads_the_test_database_read_only():
    """The report's SQL path (coverage + due count) runs on a real database.

    CI's database is empty apart from the migrations, which is enough to verify
    the statements parse and the read-only transaction opens; the before/after
    numbers themselves come from the same query the test above pins.
    """
    from scripts import metro_coverage

    report = metro_coverage.build_database_report(
        os.environ["DATABASE_URL"], limit=5
    )

    assert len(report["metros"]) == 20
    assert report["metros"][0]["rank"] == 1
    assert report["before_total"] == report["after_total"]
    assert report["due"] >= report["after_total"]
    assert report["source"].startswith("database ")
    assert "://" in report["source"]


def test_legacy_order_still_reaches_non_metro_never_tried_churches_first():
    async def main():
        con = await AsyncConnection.connect(
            os.environ["DATABASE_URL"], prepare_threshold=None
        )
        try:
            _, ids, _ = await _seed(con)
            repo = _MineRepo(con, ids.values())

            due = await repo.churches_due_for_fetch(10_000, 30, by_demand=False)
            ordered = [t["church_id"] for t in due]

            # Pre-#104 order: never-tried first in church_id order, then the
            # oldest attempt (60d, 40d, 3d), regardless of metro. This is the
            # "before" side of the coverage report.
            assert ordered[:3] == [
                ids["orderville"], ids["seattle"], ids["brooklyn"]
            ]
            assert ordered[3:] == [
                ids["stale_nyc"], ids["stale_ord"], ids["old_attempt_sea"]
            ]
        finally:
            await con.rollback()
            await con.close()

    asyncio.run(main())
