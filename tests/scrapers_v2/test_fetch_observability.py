"""Priority-metro counts in the fetch summary and crawl_runs (#113).

The count exists so a broken demand order shows up in an ops surface instead of
only in a hand-run ``scripts.metro_coverage``: if a batch stops drawing from the
priority metros, ``priority_metro_count`` drops next to ``batch_total``.

Two properties matter and are pinned here:

* the count is over the SELECTED batch (what the ordering returned), and the
  summary carries counts only — no church_id, URL or other per-row detail;
* ``crawl_runs.metadata`` keeps the counts without a migration: the column
  already exists (migrations/0004) and ``finish_run`` merges into it.

The real database half needs ``DATABASE_URL``; CI provides an isolated Postgres
with the migrations applied.
"""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from backend.db.repository import CrawlRepository
from backend.scrapers_v2 import fetch as fetch_mod


class _BatchRepo:
    """Minimal repository: the targets, and a no-op savepoint."""

    con = SimpleNamespace(transaction=nullcontext)

    def __init__(self, targets):
        self.targets = targets
        self.inserts = []

    async def churches_due_for_fetch(self, limit, fresh_days):
        return self.targets

    async def insert_artifact(self, **kw):
        self.inserts.append(kw)


def _targets(*metro_ranks):
    return [
        {"church_id": index, "website": f"https://count-{index}.test/",
         "metro_rank": rank}
        for index, rank in enumerate(metro_ranks, start=1)
    ]


def test_batch_summary_counts_selected_priority_metro_targets(monkeypatch, caplog):
    async def ok(*_args, **_kwargs):
        return 1

    monkeypatch.setattr(fetch_mod, "fetch_church", ok)
    repo = _BatchRepo(_targets(1, 3, None, 4))
    with caplog.at_level(logging.INFO, logger="backend.scrapers_v2.fetch"):
        out = asyncio.run(
            fetch_mod.run_fetch_batch(
                repo, None, batch_size=50, fresh_days=30, crawl_run_id=7
            )
        )

    assert out["batch_total"] == 4
    assert out["priority_metro_count"] == 3
    assert out["rows_processed"] == 4
    # Counts only: the metro numbers are ints, not ids or URLs.
    assert isinstance(out["batch_total"], int)
    assert isinstance(out["priority_metro_count"], int)
    assert "3 of 4" in caplog.text


def test_batch_summary_counts_the_selected_batch_even_when_work_is_deferred(monkeypatch):
    """A deadline defers churches; the count still describes the SELECTED batch.

    The order is what #104 changed, so the count has to describe what the query
    returned, not what happened to finish before the deadline. A zero budget
    defers every target, and the counts stay the same.
    """
    async def ok(*_args, **_kwargs):
        raise AssertionError("no church fits a zero budget")

    monkeypatch.setattr(fetch_mod, "fetch_church", ok)
    repo = _BatchRepo(_targets(1, 2, None))
    out = asyncio.run(
        fetch_mod.run_fetch_batch(
            repo, None, batch_size=50, fresh_days=30, crawl_run_id=1,
            time_budget_s=0.0,
        )
    )

    assert out["rows_processed"] == 0
    assert out["deferred"] == 3
    assert out["batch_total"] == 3
    assert out["priority_metro_count"] == 2


def test_targets_without_a_rank_count_as_outside_the_metros(monkeypatch):
    """Older fakes and the legacy query have no metro_rank: count them as 0."""
    async def ok(*_args, **_kwargs):
        return 1

    monkeypatch.setattr(fetch_mod, "fetch_church", ok)
    repo = _BatchRepo([
        {"church_id": 1, "website": "https://a.test/"},
        {"church_id": 2, "website": "https://b.test/"},
    ])
    out = asyncio.run(
        fetch_mod.run_fetch_batch(repo, None, batch_size=50, fresh_days=30, crawl_run_id=None)
    )

    assert out["batch_total"] == 2
    assert out["priority_metro_count"] == 0


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="DATABASE_URL not set; crawl_runs.metadata needs a real Postgres",
)
def test_finish_run_records_only_the_priority_counts_and_merges_them():
    from psycopg import AsyncConnection

    async def main():
        con = await AsyncConnection.connect(
            os.environ["DATABASE_URL"], prepare_threshold=None
        )
        try:
            repo = CrawlRepository(con)
            run_id = await repo.start_run("fetch", 50, "pytest")
            await repo.finish_run(
                run_id,
                status="ok",
                rows_processed=3,
                rows_ok=3,
                rows_error=0,
                metadata={"batch_total": 3, "priority_metro_count": 2},
            )

            runs = {r["id"]: r for r in await repo.recent_runs(1000)}
            run = runs[run_id]
            assert run["status"] == "ok"
            assert run["metadata"] == {"batch_total": 3, "priority_metro_count": 2}

            # A later finish merges instead of replacing what the row already
            # has: losing an earlier count would make the signal unreliable.
            await repo.finish_run(
                run_id,
                status="partial",
                rows_processed=0,
                rows_ok=0,
                rows_error=1,
                metadata={"priority_metro_count": 5},
            )
            runs = {r["id"]: r for r in await repo.recent_runs(1000)}
            assert runs[run_id]["metadata"] == {
                "batch_total": 3,
                "priority_metro_count": 5,
            }
        finally:
            await con.rollback()
            await con.close()

    asyncio.run(main())
