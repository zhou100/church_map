"""Demand ordering, backoff and freshness on a real Postgres (#104).

The old query ordered only by ``last_try``, so never-tried churches came back
in table order. The new one defers failure retries until after first-time
fetches and 30-day refreshes, then sorts the priority metros from
``backend/data/metro_demand.json`` by rank. The 48-hour failure backoff and
30-day freshness windows are unchanged. A mock cannot establish any of that, so
this runs against an isolated Postgres with the real migrations applied
(``DATABASE_URL``; CI provides one). Rows are rolled back afterwards.
"""
from __future__ import annotations

import asyncio
import os
from datetime import timedelta

import pytest
from psycopg import AsyncConnection

from backend.db.repository import CrawlRepository
from backend.demand_priority import order_for_due

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="DATABASE_URL not set; the due query needs a real Postgres",
)


class _MineRepo(CrawlRepository):
    """Run the real query, then keep only this test's rows."""

    def __init__(self, con, church_ids):
        super().__init__(con)
        self.church_ids = set(church_ids)

    async def churches_due_for_fetch(self, limit, fresh_days, **kwargs):
        # The SQL LIMIT is the one under test: do not widen it behind the test.
        targets = await super().churches_due_for_fetch(limit, fresh_days, **kwargs)
        return [t for t in targets if t["church_id"] in self.church_ids]


async def _new_church(con, name, city, state):
    cur = await con.execute(
        """
        INSERT INTO churches (name, city, state, website)
        VALUES (%s, %s, %s, %s)
        RETURNING church_id
        """,
        (name, city, state, f"https://demand-{name.replace(' ', '-')}.test/"),
    )
    return (await cur.fetchone())[0]


async def _artifact(con, church_id, status, fetched_at, seq=0):
    await con.execute(
        """
        INSERT INTO raw_crawl_artifacts
            (church_id, url, kind, http_status, content_hash, r2_key, fetched_at)
        VALUES (%s, %s, 'homepage', %s, %s, %s, %s)
        """,
        (church_id, f"https://demand-{church_id}-{seq}.test/", status,
         f"hash-{church_id}-{seq}", f"raw/demand/{church_id}-{seq}.html",
         fetched_at),
    )


async def _now(con):
    return (await (await con.execute("SELECT NOW()")).fetchone())[0]


async def _seed(con):
    """One church per rule under test. Returns (now, ids, plain rows)."""
    now = await _now(con)
    ids = {
        # Inserted first so the old nulls-first order starts outside the metros.
        "orderville": await _new_church(con, "demand orderville", "Orderville", "ZZ"),
        "seattle": await _new_church(con, "demand seattle never", "Seattle", "WA"),
        "brooklyn": await _new_church(con, "demand brooklyn never", "Brooklyn", "NY"),
        "stale_nyc": await _new_church(con, "demand brooklyn stale", "Brooklyn", "NY"),
        "fresh_nyc": await _new_church(con, "demand brooklyn fresh", "Brooklyn", "NY"),
        "backoff_sea": await _new_church(con, "demand seattle backoff", "Seattle", "WA"),
        "fresh_nyc2": await _new_church(con, "demand brooklyn fresh 2", "Brooklyn", "NY"),
        "old_attempt_sea": await _new_church(con, "demand seattle old", "Seattle", "WA"),
        "stale_ord": await _new_church(con, "demand orderville stale", "Orderville", "ZZ"),
    }

    # Homepage 200 older than 30 days: due, coverage counts it as covered/stale.
    await _artifact(con, ids["stale_nyc"], 200, now - timedelta(days=60))
    # Fresh: 5 and 10 days inside the 30-day window.
    await _artifact(con, ids["fresh_nyc"], 200, now - timedelta(days=5))
    await _artifact(con, ids["fresh_nyc2"], 200, now - timedelta(days=10))
    # Failed attempts: 2 hours inside the 48-hour backoff, 3 days outside it.
    await _artifact(con, ids["backoff_sea"], 500, now - timedelta(hours=2))
    await _artifact(con, ids["old_attempt_sea"], 500, now - timedelta(days=3))
    await _artifact(con, ids["stale_ord"], 200, now - timedelta(days=40))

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

            due = await repo.churches_due_for_fetch(100, 30)
            ordered = [t["church_id"] for t in due]

            # Tiered order: first-time fetches in priority metros (New York,
            # then Seattle), then New York's stale refresh, then the
            # non-priority first-time fetch, its stale refresh, and only then
            # the Seattle failure retry.
            assert ordered == [
                ids["brooklyn"], ids["seattle"], ids["stale_nyc"],
                ids["orderville"], ids["stale_ord"], ids["old_attempt_sea"],
            ]

            # The 30-day freshness window still excludes homepage 200s.
            assert ids["fresh_nyc"] not in ordered
            assert ids["fresh_nyc2"] not in ordered
            # The 48-hour failure backoff still excludes a recent failed attempt.
            assert ids["backoff_sea"] not in ordered

            # The Python mirror of the rules agrees with the SQL, so the report's
            # fixture mode is not proving a different rule.
            expected = [
                row["church_id"]
                for row in order_for_due(rows, now, fresh_days=30, backoff_hours=48)
            ]
            assert ordered == expected

            # The single slot goes to the top metro's first-time fetch.
            first = await repo.churches_due_for_fetch(1, 30)
            assert [t["church_id"] for t in first] == [ids["brooklyn"]]
        finally:
            await con.rollback()
            await con.close()

    asyncio.run(main())


def test_whitespace_and_abbreviation_variants_still_find_their_metro():
    """#113: a tab, NBSP, inner runs or a St./Saint spelling must not lose a metro.

    The Python side folds the same characters (``demand_priority.normalize_*``);
    before #113 ``BTRIM`` only removed ASCII spaces, so these rows fell outside
    their metro and the coverage report counted them as a seed gap.
    """
    async def main():
        con = await AsyncConnection.connect(
            os.environ["DATABASE_URL"], prepare_threshold=None
        )
        try:
            ids = {
                # Rank 1 (New York): tab and NBSP respellings.
                "tab_nyc": await _new_church(con, "variant tab nyc", "\tbrooklyn ", "ny"),
                "nbsp_mount": await _new_church(
                    con, "variant nbsp mount", "Mt.\u00a0 Vernon", "NY"
                ),
                # Rank 3 (Chicago): St./Saint spellings and inner runs.
                "saint_charles": await _new_church(
                    con, "variant saint charles", "Saint   Charles", "IL"
                ),
                "st_charles": await _new_church(con, "variant st charles", "St Charles", "il"),
                "mt_prospect": await _new_church(
                    con, "variant mt prospect", "Mt.  Prospect", "IL"
                ),
                # Rank 4 (Dallas): Ft. and a whitespace-wrapped Fort.
                "ft_worth": await _new_church(con, "variant ft worth", "Ft. Worth", "TX"),
                "fort_worth": await _new_church(
                    con, "variant fort worth", "\u00a0Fort\t Worth\n", "TX"
                ),
                # Outside every priority metro, with the same noise.
                "orderville": await _new_church(
                    con, "variant orderville", "  Orderville\t", "ZZ"
                ),
            }

            repo = _MineRepo(con, ids.values())
            due = await repo.churches_due_for_fetch(100, 30)

            # Same tier order as #104: priority first by rank and church_id,
            # then the non-metro row. Only the normalized match changed.
            assert [t["church_id"] for t in due] == [
                ids["tab_nyc"], ids["nbsp_mount"],
                ids["saint_charles"], ids["st_charles"], ids["mt_prospect"],
                ids["ft_worth"], ids["fort_worth"],
                ids["orderville"],
            ]
            # The same rows carry the rank the fetch batch counts, which is
            # what makes priority_metro_count meaningful.
            assert [t["metro_rank"] for t in due] == [1, 1, 3, 3, 3, 4, 4, None]
        finally:
            await con.rollback()
            await con.close()

    asyncio.run(main())


def test_failure_retry_in_rank_1_does_not_take_the_batch_from_never_tried_metros():
    """Regression: a dead rank-1 site must not jump never-tried rank-2/15 sites.

    Before the tier fix, ``d.metro_rank`` came first, so a rank-1 church whose
    only attempt failed 49 hours ago sorted ahead of every never-tried church.
    With ~22% failing sites that could spend most of a day's quota on dead links
    every 48 hours.
    """
    async def main():
        con = await AsyncConnection.connect(
            os.environ["DATABASE_URL"], prepare_threshold=None
        )
        try:
            now = await _now(con)
            failed_nyc = await _new_church(con, "dead nyc rank 1", "Brooklyn", "NY")
            await _artifact(con, failed_nyc, 500, now - timedelta(hours=49))
            never_la = await _new_church(con, "never la rank 2", "Los Angeles", "CA")
            never_sea = await _new_church(con, "never seattle rank 15", "Seattle", "WA")

            repo = _MineRepo(con, [failed_nyc, never_la, never_sea])

            # LIMIT 2: the two never-tried churches take the batch, and the
            # rank-1 retry is left out entirely.
            top = await repo.churches_due_for_fetch(2, 30)
            assert [t["church_id"] for t in top] == [never_la, never_sea]

            # Full order: failure retry is last, after both first-time fetches.
            all_due = await repo.churches_due_for_fetch(100, 30)
            assert [t["church_id"] for t in all_due] == [
                never_la, never_sea, failed_nyc
            ]
        finally:
            await con.rollback()
            await con.close()

    asyncio.run(main())


def test_eligibility_boundaries_and_a_stale_success_with_a_recent_failure():
    async def main():
        con = await AsyncConnection.connect(
            os.environ["DATABASE_URL"], prepare_threshold=None
        )
        try:
            now = await _now(con)
            ids = {
                "fresh_29d": await _new_church(con, "boundary fresh 29d", "Brooklyn", "NY"),
                "stale_31d": await _new_church(con, "boundary stale 31d", "Brooklyn", "NY"),
                "backoff_47h": await _new_church(con, "boundary backoff 47h", "Brooklyn", "NY"),
                "due_49h": await _new_church(con, "boundary due 49h", "Brooklyn", "NY"),
                "ok60_fail2h": await _new_church(con, "boundary ok60 fail2h", "Brooklyn", "NY"),
            }
            await _artifact(con, ids["fresh_29d"], 200, now - timedelta(days=29))
            await _artifact(con, ids["stale_31d"], 200, now - timedelta(days=31))
            await _artifact(con, ids["backoff_47h"], 0, now - timedelta(hours=47))
            await _artifact(con, ids["due_49h"], 0, now - timedelta(hours=49))
            # A successful homepage 60 days ago plus a failed attempt 2 hours
            # ago: the 48-hour backoff still protects the batch.
            await _artifact(con, ids["ok60_fail2h"], 200,
                            now - timedelta(days=60), seq=1)
            await _artifact(con, ids["ok60_fail2h"], 500,
                            now - timedelta(hours=2), seq=2)

            repo = _MineRepo(con, ids.values())
            due = {t["church_id"] for t in await repo.churches_due_for_fetch(100, 30)}

            assert ids["fresh_29d"] not in due      # inside 30-day freshness
            assert ids["stale_31d"] in due          # outside freshness
            assert ids["backoff_47h"] not in due    # inside 48-hour backoff
            assert ids["due_49h"] in due            # outside backoff
            assert ids["ok60_fail2h"] not in due    # latest attempt is too recent
        finally:
            await con.rollback()
            await con.close()

    asyncio.run(main())


def test_dirty_city_and_state_still_match_the_seed_and_one_city_maps_per_state():
    """Trim/case-insensitive matching, same city in different states, NULLs."""
    async def main():
        con = await AsyncConnection.connect(
            os.environ["DATABASE_URL"], prepare_threshold=None
        )
        try:
            ids = {
                # Rank 1 through whitespace + lowercase state.
                "dirty_nyc": await _new_church(con, "dirty nyc", "  brooklyn  ", "ny"),
                "lakewood_nj": await _new_church(con, "lakewood nj", "LAKEWOOD", "NJ"),
                # Same city name, one per state, different metro ranks:
                # NJ rank 1, CA rank 2, WA rank 15, CO rank 19.
                "lakewood_ca": await _new_church(con, "lakewood ca", "lakewood", "ca"),
                "lakewood_wa": await _new_church(con, "lakewood wa", " Lakewood ", "wa"),
                "lakewood_co": await _new_church(con, "lakewood co", "Lakewood", "CO"),
                # Missing city or state: no metro match, so not priority.
                "null_city": await _new_church(con, "null city", None, "NY"),
                "null_state": await _new_church(con, "null state", "Brooklyn", None),
            }

            repo = _MineRepo(con, ids.values())
            ordered = [
                t["church_id"] for t in await repo.churches_due_for_fetch(100, 30)
            ]

            assert ordered == [
                ids["dirty_nyc"], ids["lakewood_nj"],  # rank 1, by church_id
                ids["lakewood_ca"],                    # rank 2
                ids["lakewood_wa"],                    # rank 15
                ids["lakewood_co"],                    # rank 19
                ids["null_city"], ids["null_state"],   # no metro, by church_id
            ]
        finally:
            await con.rollback()
            await con.close()

    asyncio.run(main())


def test_database_report_reads_the_test_database_read_only():
    """The report's SQL path (coverage + due count) runs on a real database.

    CI's database is empty apart from the migrations, which is enough to verify
    the statements parse and the read-only transaction opens; the before/after
    numbers themselves come from the same query the tests above pin.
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

            due = await repo.churches_due_for_fetch(100, 30, by_demand=False)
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
