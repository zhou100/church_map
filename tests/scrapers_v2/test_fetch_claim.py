"""Concurrent fetch batches claim disjoint churches (#113).

Two crawl runs that overlap in time must never select the same church: without a
claim both would fetch it, and two failed fetches would each write a
``content_hash IS NULL`` error row, which the unique index does not deduplicate
(NULLs are distinct). ``churches_due_for_fetch`` now ends in
``FOR UPDATE OF c SKIP LOCKED``, so the first uncommitted batch owns its rows and
the second skips them and takes the next ones in the same (unchanged) priority
order.

These tests need a real Postgres (``DATABASE_URL``, migrations applied) because
the behavior is a database lock, not application logic. They assume the test
database has no other crawl-due church, which is true of CI's fresh database;
rows are committed here (two connections must see the seed) and removed again.
"""
from __future__ import annotations

import asyncio
import os

import pytest
from psycopg import AsyncConnection

from backend.db.repository import CrawlRepository
from backend.scrapers_v2 import fetch as fetch_mod

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="DATABASE_URL not set; concurrent claims need a real Postgres",
)


async def _connect() -> AsyncConnection:
    return await AsyncConnection.connect(
        os.environ["DATABASE_URL"], prepare_threshold=None
    )


async def _seed(n: int) -> list[int]:
    """Insert n never-tried churches and commit so both connections see them."""
    con = await _connect()
    try:
        ids = []
        for i in range(n):
            cur = await con.execute(
                """
                INSERT INTO churches (name, city, state, website)
                VALUES (%s, 'Claimville', 'ZZ', %s)
                RETURNING church_id
                """,
                (f"claim concurrent {i}", f"https://claim-{i}.test/"),
            )
            ids.append((await cur.fetchone())[0])
        await con.commit()
        return ids
    finally:
        await con.close()


async def _cleanup(ids: list[int]) -> None:
    con = await _connect()
    try:
        await con.execute(
            "DELETE FROM raw_crawl_artifacts WHERE church_id = ANY(%s)", (ids,)
        )
        await con.execute("DELETE FROM churches WHERE church_id = ANY(%s)", (ids,))
        await con.commit()
    finally:
        await con.close()


async def _error_artifact(repo: CrawlRepository, target: dict) -> None:
    """What run_fetch_batch writes when a church raises before any body."""
    await repo.insert_artifact(
        church_id=target["church_id"],
        url=target["website"],
        kind="homepage",
        http_status=0,
        fetch_error="exception:TimeoutError",
        robots_allowed=True,
        content_hash=None,
        r2_key=None,
        bytes_raw=None,
        bytes_text=None,
        crawl_run_id=None,
    )


def test_two_overlapping_claims_return_disjoint_churches():
    async def main():
        ids = await _seed(6)
        con_a = await _connect()
        con_b = await _connect()
        con_c = await _connect()
        try:
            repo_a = CrawlRepository(con_a)
            repo_b = CrawlRepository(con_b)
            repo_c = CrawlRepository(con_c)

            first = await repo_a.churches_due_for_fetch(2, 30)
            second = await repo_b.churches_due_for_fetch(2, 30)
            third = await repo_c.churches_due_for_fetch(2, 30)

            claimed_a = [t["church_id"] for t in first]
            claimed_b = [t["church_id"] for t in second]
            claimed_c = [t["church_id"] for t in third]

            # The ORDER BY is unchanged, so the first batch still gets the two
            # highest-priority rows; the later batches get the next ones instead
            # of re-selecting (and re-fetching) the same churches.
            assert claimed_a == ids[:2]
            assert claimed_b == ids[2:4]
            assert claimed_c == ids[4:6]
            assert set(claimed_a).isdisjoint(claimed_b)
            assert set(claimed_a).isdisjoint(claimed_c)
            assert set(claimed_b).isdisjoint(claimed_c)
            assert len({*claimed_a, *claimed_b, *claimed_c}) == 6
        finally:
            await con_a.rollback()
            await con_b.rollback()
            await con_c.rollback()
            await con_a.close()
            await con_b.close()
            await con_c.close()
            await _cleanup(ids)

    asyncio.run(main())


def test_two_overlapping_run_fetch_batches_never_fetch_the_same_church(monkeypatch):
    """The real batch flow keeps its claim until the caller commits.

    ``run_fetch_batch`` does not commit: ``_run_stage`` does, after the batch
    finishes. That is what lets ``SKIP LOCKED`` protect the whole batch, not
    just the SELECT, so this runs the real function on two connections.
    """
    async def main():
        ids = await _seed(4)
        con_a = await _connect()
        con_b = await _connect()
        seen_a: list[int] = []
        seen_b: list[int] = []

        def _fetch(seen):
            async def fetch(client, repo, r2, church_id, website, crawl_run_id, **kw):
                seen.append(church_id)
                return 1
            return fetch

        try:
            monkeypatch.setattr(fetch_mod, "fetch_church", _fetch(seen_a))
            out_a = await fetch_mod.run_fetch_batch(
                CrawlRepository(con_a), None,
                batch_size=2, fresh_days=30, crawl_run_id=None,
            )
            monkeypatch.setattr(fetch_mod, "fetch_church", _fetch(seen_b))
            out_b = await fetch_mod.run_fetch_batch(
                CrawlRepository(con_b), None,
                batch_size=2, fresh_days=30, crawl_run_id=None,
            )

            assert (out_a["rows_processed"], out_b["rows_processed"]) == (2, 2)
            assert seen_a == ids[:2]
            assert seen_b == ids[2:4]
            assert set(seen_a).isdisjoint(seen_b)
        finally:
            await con_a.rollback()
            await con_b.rollback()
            await con_a.close()
            await con_b.close()
            await _cleanup(ids)

    asyncio.run(main())


def test_without_the_claim_overlapping_selections_see_the_same_churches():
    """Contrast: the report's read-only path (claim=False) takes no locks.

    Without the claim both batches would select the same two churches, which is
    exactly the duplicate-fetch situation the claim closes. This also proves the
    disjoint result above comes from the row locks, not from the seed data.
    """
    async def main():
        ids = await _seed(4)
        con_a = await _connect()
        con_b = await _connect()
        try:
            first = await CrawlRepository(con_a).churches_due_for_fetch(
                2, 30, claim=False
            )
            second = await CrawlRepository(con_b).churches_due_for_fetch(
                2, 30, claim=False
            )
            assert [t["church_id"] for t in first] == ids[:2]
            assert [t["church_id"] for t in second] == ids[:2]
        finally:
            await con_a.rollback()
            await con_b.rollback()
            await con_a.close()
            await con_b.close()
            await _cleanup(ids)

    asyncio.run(main())


def test_disjoint_claims_write_no_duplicate_error_rows():
    """A failed fetch from each batch records one error row per church, not two."""
    async def main():
        ids = await _seed(4)
        con_a = await _connect()
        con_b = await _connect()
        try:
            repo_a = CrawlRepository(con_a)
            repo_b = CrawlRepository(con_b)
            first = await repo_a.churches_due_for_fetch(2, 30)
            second = await repo_b.churches_due_for_fetch(2, 30)
            claimed = [t["church_id"] for t in first] + [
                t["church_id"] for t in second
            ]
            assert len(claimed) == len(set(claimed)) == 4

            for target in first:
                await _error_artifact(repo_a, target)
            for target in second:
                await _error_artifact(repo_b, target)
            await con_a.commit()
            await con_b.commit()

            con = await _connect()
            try:
                cur = await con.execute(
                    """
                    SELECT church_id, COUNT(*)
                      FROM raw_crawl_artifacts
                     WHERE church_id = ANY(%s) AND content_hash IS NULL
                     GROUP BY church_id
                     ORDER BY church_id
                    """,
                    (claimed,),
                )
                rows = await cur.fetchall()
            finally:
                await con.rollback()
                await con.close()

            assert {church_id for church_id, _ in rows} == set(claimed)
            assert all(count == 1 for _, count in rows)
        finally:
            await con_a.rollback()
            await con_b.rollback()
            await con_a.close()
            await con_b.close()
            await _cleanup(ids)

    asyncio.run(main())
