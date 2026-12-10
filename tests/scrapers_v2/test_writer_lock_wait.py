"""Writers no longer wait unbounded behind a fetch batch's row claim (#113).

A fetch batch holds ``FOR NO KEY UPDATE`` on its churches until it commits,
after minutes of network I/O. An ``UPDATE churches`` from another connection
takes the same lock mode, so extract, tag, enrichment and the publisher used to
queue behind the whole batch. ``backend/db/lock_retry.py`` bounds that wait:

* extract and tag claim rows with ``SKIP LOCKED`` and defer what a batch holds;
* ``write_extraction``, ``mark_church_extract_error``, enrichment and the
  publisher run under a transaction-local ``lock_timeout`` with a bounded retry
  and then raise ``ChurchRowBusy`` (enrichment logs it and serves the result).

The lock behaviour needs a real Postgres (``DATABASE_URL``, migrations applied).
"Fetch batch" below is a second connection holding the same claim the fetch
query takes. Seeded rows are committed (both connections must see them) and
removed again. The extract deferral test at the bottom needs no database.
"""
from __future__ import annotations

import asyncio
import functools
import os
import time

import psycopg
import pytest
from psycopg import AsyncConnection

from backend.db import lock_retry
from backend.db.lock_retry import ChurchRowBusy
from backend.db.repository import CrawlRepository

needs_db = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="DATABASE_URL not set; row-lock waits need a real Postgres",
)

FETCH_CLAIM = (
    "SELECT church_id FROM churches WHERE church_id = ANY(%s) "
    "FOR NO KEY UPDATE SKIP LOCKED"
)


def _sync() -> psycopg.Connection:
    return psycopg.connect(os.environ["DATABASE_URL"], prepare_threshold=None)


async def _async() -> AsyncConnection:
    return await AsyncConnection.connect(
        os.environ["DATABASE_URL"], prepare_threshold=None
    )


@pytest.fixture
def churches():
    """Two committed churches, never tagged, deleted afterwards."""
    with _sync() as con:
        ids = [
            con.execute(
                "INSERT INTO churches (name, city, state, website) "
                "VALUES (%s, 'Brooklyn', 'NY', %s) RETURNING church_id",
                (name, f"https://lock-wait-{i}.test/"),
            ).fetchone()[0]
            for i, name in enumerate(("Korean lock wait church", "Iglesia lock wait"))
        ]
        con.commit()
    yield ids
    with _sync() as con:
        con.execute("DELETE FROM publish_log WHERE church_id = ANY(%s)", (ids,))
        con.execute("DELETE FROM churches WHERE church_id = ANY(%s)", (ids,))
        con.commit()


@pytest.fixture
def fetch_batch():
    """A connection that claims churches the way a fetch batch does."""
    con = _sync()

    def claim(ids):
        got = [r[0] for r in con.execute(FETCH_CLAIM, (list(ids),)).fetchall()]
        assert sorted(got) == sorted(ids)
        return con

    yield claim
    con.rollback()
    con.close()


def _fast(fn):
    return functools.partial(fn, lock_timeout="100ms", attempts=2, backoff=(0.0,))


# ----- with_lock_retry -------------------------------------------------------


@needs_db
def test_sync_retry_gives_up_quickly_and_leaves_the_transaction_usable(
    churches, fetch_batch
):
    fetch_batch(churches[:1])
    with _sync() as con:
        before = con.execute("SELECT current_setting('lock_timeout')").fetchone()[0]
        started = time.monotonic()
        with pytest.raises(ChurchRowBusy, match="2 attempts"):
            _fast(lock_retry.with_lock_retry_sync)(
                con,
                lambda: con.execute(
                    "UPDATE churches SET phone = 'x' WHERE church_id = %s",
                    (churches[0],),
                ),
                what="test",
            )
        assert time.monotonic() - started < 5
        # The savepoint rolled back: the outer transaction still works and the
        # transaction-local timeout is back to what it was.
        assert con.execute("SELECT 1").fetchone()[0] == 1
        assert con.execute("SELECT current_setting('lock_timeout')").fetchone()[0] == before
        # An unclaimed row in the same transaction is still writable.
        lock_retry.with_lock_retry_sync(
            con,
            lambda: con.execute(
                "UPDATE churches SET phone = 'y' WHERE church_id = %s", (churches[1],)
            ),
            what="test",
        )
        assert con.execute("SELECT current_setting('lock_timeout')").fetchone()[0] == before
        con.rollback()


@needs_db
def test_sync_retry_succeeds_once_the_fetch_batch_commits(churches, fetch_batch):
    holder = fetch_batch(churches[:1])
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        holder.rollback()  # the fetch batch finishes between attempts

    with _sync() as con:
        lock_retry.with_lock_retry_sync(
            con,
            lambda: con.execute(
                "UPDATE churches SET phone = 'x' WHERE church_id = %s", (churches[0],)
            ),
            what="test",
            lock_timeout="100ms",
            attempts=3,
            backoff=(0.25,),
            sleep=sleep,
        )
        assert sleeps == [0.25]
        con.rollback()


@needs_db
def test_async_retry_and_claim(churches, fetch_batch):
    fetch_batch(churches[:1])

    async def main():
        con = await _async()
        try:
            repo = CrawlRepository(con)
            assert await repo.claim_church_for_write(churches[0]) is False
            assert await repo.claim_church_for_write(churches[1]) is True
            assert await lock_retry.claim_churches(con, churches) == {churches[1]}

            async def write():
                await con.execute(
                    "UPDATE churches SET phone = 'x' WHERE church_id = %s",
                    (churches[0],),
                )

            with pytest.raises(ChurchRowBusy):
                await _fast(lock_retry.with_lock_retry)(con, write, what="test")
            await con.execute("SELECT 1")  # still usable
        finally:
            await con.rollback()
            await con.close()

    asyncio.run(main())


@needs_db
def test_extract_writes_are_bounded(churches, fetch_batch, monkeypatch):
    """write_extraction / mark_church_extract_error use the module defaults."""
    monkeypatch.setattr(lock_retry, "DEFAULT_LOCK_TIMEOUT", "100ms")
    monkeypatch.setattr(lock_retry, "DEFAULT_BACKOFF", (0.0,))
    fetch_batch(churches[:1])

    async def main():
        con = await _async()
        try:
            repo = CrawlRepository(con)
            started = time.monotonic()
            with pytest.raises(ChurchRowBusy, match="mark_church_extract_error"):
                await repo.mark_church_extract_error(churches[0], "error")
            with pytest.raises(ChurchRowBusy, match="write_extraction"):
                await repo.write_extraction(
                    churches[0], website_summary="s", extracted_tags={},
                    extracted_denomination=None, prompt_version="v", model="m",
                    confidence={}, source_snippets={},
                )
            assert time.monotonic() - started < 5
            # The unclaimed church in the same transaction is written.
            await repo.mark_church_extract_error(churches[1], "error")
        finally:
            await con.rollback()
            await con.close()

    asyncio.run(main())


# ----- tag -------------------------------------------------------------------


@needs_db
def test_tag_skips_a_claimed_church_instead_of_waiting(churches, fetch_batch):
    from backend.scrapers_v2.tag import run_tag_batch

    fetch_batch(churches[:1])

    async def main():
        con = await _async()
        try:
            counts = await asyncio.wait_for(
                run_tag_batch(CrawlRepository(con), batch_size=1_000_000), timeout=30
            )
            cur = await con.execute(
                "SELECT church_id, name_tagged_at IS NOT NULL FROM churches "
                "WHERE church_id = ANY(%s)",
                (churches,),
            )
            stamped = dict(await cur.fetchall())
            assert stamped == {churches[0]: False, churches[1]: True}
            assert counts["rows_error"] == 0
        finally:
            await con.rollback()  # leave every other row as it was
            await con.close()

    asyncio.run(main())


# ----- enrichment ------------------------------------------------------------


@needs_db
def test_enrichment_write_gives_up_and_reports_not_cached(
    churches, fetch_batch, monkeypatch
):
    from backend import enrichment

    monkeypatch.setattr(enrichment, "_WRITE_LOCK_TIMEOUT", "100ms")
    monkeypatch.setattr(enrichment, "_WRITE_BACKOFF", (0.0,))
    fetch_batch(churches[:1])
    with _sync() as con:
        started = time.monotonic()
        sql = "UPDATE churches SET google_enriched_at = NOW() WHERE church_id = %s"
        assert enrichment._write_church(con, churches[0], sql, (churches[0],)) is False
        assert time.monotonic() - started < 5
        assert enrichment._write_church(con, churches[1], sql, (churches[1],)) is True
        written = con.execute(
            "SELECT church_id FROM churches WHERE church_id = ANY(%s) "
            "AND google_enriched_at IS NOT NULL",
            (churches,),
        ).fetchall()
        assert written == [(churches[1],)]


# ----- publisher -------------------------------------------------------------


@needs_db
def test_publisher_stops_the_batch_when_a_row_stays_claimed(
    churches, fetch_batch, monkeypatch
):
    from scripts import publish_verified as publisher

    monkeypatch.setattr(
        publisher, "with_lock_retry_sync", _fast(lock_retry.with_lock_retry_sync)
    )
    fetch_batch(churches[1:])
    plan = [
        {"kind": "update", "church_id": cid, "row": {},
         "changes": [("phone", "fill", None, "(212) 555-0100")]}
        for cid in churches
    ]
    with psycopg.connect(
        os.environ["DATABASE_URL"], autocommit=True, prepare_threshold=None
    ) as prod:
        with pytest.raises(ChurchRowBusy):
            publisher.apply(prod, plan, "pub-test-lock-wait")
        # The whole 50-row batch rolled back, including the unclaimed church.
        rows = prod.execute(
            "SELECT count(*) FROM churches WHERE church_id = ANY(%s) AND phone IS NOT NULL",
            (churches,),
        ).fetchone()[0]
        logged = prod.execute(
            "SELECT count(*) FROM publish_log WHERE run_id = 'pub-test-lock-wait'"
        ).fetchone()[0]
        assert (rows, logged) == (0, 0)


# ----- extract (no database) -------------------------------------------------


class _FakeRepo:
    def __init__(self, held):
        self.held = set(held)

    async def pending_extract_targets(self, limit):
        return [
            {"church_id": cid, "artifact_ids": [], "kinds": [], "r2_keys": []}
            for cid in (1, 2)
        ]

    async def claim_church_for_write(self, church_id):
        return church_id not in self.held


def test_extract_defers_a_claimed_church_before_the_paid_call(monkeypatch):
    from backend.scrapers_v2 import extract

    called = []

    async def fake_extract(repo, r2, *, church_id, **kwargs):
        called.append(church_id)
        return True

    monkeypatch.setattr(extract, "extract_for_church", fake_extract)
    counts = asyncio.run(
        extract.run_extract_batch(_FakeRepo(held={1}), r2=None, batch_size=10)
    )
    assert called == [2]  # no LLM call for the church the fetch batch holds
    assert counts == {
        "rows_processed": 1, "rows_ok": 1, "rows_error": 0, "deferred_locked": 1,
    }
