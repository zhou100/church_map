"""Bounded waits for writers that update ``churches`` rows a fetch batch claims.

A fetch batch claims its churches with ``FOR NO KEY UPDATE OF c SKIP LOCKED``
and keeps the row locks until ``_run_stage`` commits, after all of its network
I/O (minutes, #122). An ``UPDATE churches`` from another connection takes the
same lock mode, so before this module it simply waited, with no bound, for the
whole batch (#113).

Two tools, chosen per writer:

* :func:`claim_church` / :func:`claim_churches` take the row lock up front with
  ``SKIP LOCKED``. A stage that would otherwise spend money or time on a church
  and then block on its write (extract: one paid LLM call per church; tag) asks
  first, and defers a church a fetch batch holds to its next run. The lock is
  kept until the caller's transaction ends, exactly like the fetch claim, so the
  later UPDATE cannot wait and a fetch batch skips the row meanwhile.
* :func:`with_lock_retry` / :func:`with_lock_retry_sync` run a unit of work in a
  savepoint with ``lock_timeout`` set for that savepoint only, and retry a
  bounded number of times when the lock is not granted. When the attempts run
  out they raise :class:`ChurchRowBusy`; the savepoint has rolled the unit back,
  so the caller's outer transaction stays usable.

Why not a lease column instead of row locks held across network I/O? That needs
a migration, a new eligibility rule in ``churches_due_for_fetch`` and expiry
handling for a crashed batch, i.e. a second claim mechanism next to the row
lock that already works. Bounding the waiters is the smaller change and keeps
the fetch claim's semantics (and its tests) untouched.

``lock_timeout`` is set with ``set_config(..., true)``, which is transaction
local (safe under Supabase's transaction pooler; a session ``SET`` would leak
to the next client of the pooled connection). Postgres keeps a transaction-local
setting after ``RELEASE SAVEPOINT``, so a successful attempt restores the value
it found; a failed attempt is rolled back, which restores it automatically.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable, Iterable, TypeVar

import psycopg
from psycopg import errors

log = logging.getLogger(__name__)

T = TypeVar("T")

# Short enough that a run never stalls behind a multi-minute fetch batch, long
# enough to ride out a normal single-row write by another stage.
DEFAULT_LOCK_TIMEOUT = "3s"
DEFAULT_ATTEMPTS = 3
# Sleep between attempts (seconds); the last entry repeats if attempts > len+1.
DEFAULT_BACKOFF = (1.0, 3.0)

_SET_TIMEOUT = "SELECT current_setting('lock_timeout'), set_config('lock_timeout', %s, true)"
_RESTORE_TIMEOUT = "SELECT set_config('lock_timeout', %s, true)"

_CLAIM_ONE = (
    "SELECT church_id FROM churches WHERE church_id = %s "
    "FOR NO KEY UPDATE SKIP LOCKED"
)
_CLAIM_MANY = (
    "SELECT church_id FROM churches WHERE church_id = ANY(%s) "
    "FOR NO KEY UPDATE SKIP LOCKED"
)


def _settings(lock_timeout, attempts, backoff):
    """Fill unset arguments from the module defaults, read at call time."""
    lock_timeout = DEFAULT_LOCK_TIMEOUT if lock_timeout is None else lock_timeout
    attempts = DEFAULT_ATTEMPTS if attempts is None else attempts
    backoff = DEFAULT_BACKOFF if backoff is None else backoff
    if attempts < 1:
        raise ValueError("attempts must be >= 1")
    return lock_timeout, attempts, backoff


class ChurchRowBusy(RuntimeError):
    """A ``churches`` row stayed locked through every bounded attempt."""


def _delay(backoff: tuple[float, ...], attempt: int) -> float:
    if not backoff:
        return 0.0
    return backoff[min(attempt - 1, len(backoff) - 1)]


async def with_lock_retry(
    con: psycopg.AsyncConnection,
    work: Callable[[], Awaitable[T]],
    *,
    what: str,
    lock_timeout: str | None = None,
    attempts: int | None = None,
    backoff: tuple[float, ...] | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> T:
    """Run ``work()`` in a savepoint with a bounded lock wait; retry, then raise.

    ``work`` must only touch the database through ``con`` and must be safe to
    run again (each failed attempt is rolled back to the savepoint). ``what``
    names the write in logs and in the :class:`ChurchRowBusy` message; it must
    not carry private data (a church_id is fine, a URL or phone is not).
    """
    lock_timeout, attempts, backoff = _settings(lock_timeout, attempts, backoff)
    for attempt in range(1, attempts + 1):
        try:
            async with con.transaction():
                async with con.cursor() as cur:
                    await cur.execute(_SET_TIMEOUT, (lock_timeout,))
                    previous = (await cur.fetchone())[0]
                result = await work()
                async with con.cursor() as cur:
                    await cur.execute(_RESTORE_TIMEOUT, (previous,))
            return result
        except errors.LockNotAvailable:
            if attempt == attempts:
                break
            delay = _delay(backoff, attempt)
            log.info("%s: row locked (attempt %d/%d), retrying in %.1fs",
                     what, attempt, attempts, delay)
            await sleep(delay)
    raise ChurchRowBusy(
        f"{what}: churches row still locked after {attempts} attempts "
        f"(lock_timeout {lock_timeout}); a fetch batch probably holds it"
    )


def with_lock_retry_sync(
    con: psycopg.Connection,
    work: Callable[[], T],
    *,
    what: str,
    lock_timeout: str | None = None,
    attempts: int | None = None,
    backoff: tuple[float, ...] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """Synchronous twin of :func:`with_lock_retry` (enrichment, publisher)."""
    lock_timeout, attempts, backoff = _settings(lock_timeout, attempts, backoff)
    for attempt in range(1, attempts + 1):
        try:
            with con.transaction():
                with con.cursor() as cur:
                    cur.execute(_SET_TIMEOUT, (lock_timeout,))
                    previous = cur.fetchone()[0]
                result = work()
                with con.cursor() as cur:
                    cur.execute(_RESTORE_TIMEOUT, (previous,))
            return result
        except errors.LockNotAvailable:
            if attempt == attempts:
                break
            delay = _delay(backoff, attempt)
            log.info("%s: row locked (attempt %d/%d), retrying in %.1fs",
                     what, attempt, attempts, delay)
            sleep(delay)
    raise ChurchRowBusy(
        f"{what}: churches row still locked after {attempts} attempts "
        f"(lock_timeout {lock_timeout}); a fetch batch probably holds it"
    )


async def claim_church(con: psycopg.AsyncConnection, church_id: int) -> bool:
    """Lock one church for this transaction unless another one holds it.

    True: this transaction now holds the row lock (kept until it ends), so
    later UPDATEs of the row cannot wait. False: another transaction (usually a
    fetch batch) holds it, or the row does not exist; nothing was locked.
    """
    async with con.cursor() as cur:
        await cur.execute(_CLAIM_ONE, (church_id,))
        return await cur.fetchone() is not None


async def claim_churches(
    con: psycopg.AsyncConnection, church_ids: Iterable[int]
) -> set[int]:
    """Lock every listed church that no other transaction holds; return those."""
    ids = list(church_ids)
    if not ids:
        return set()
    async with con.cursor() as cur:
        await cur.execute(_CLAIM_MANY, (ids,))
        return {row[0] for row in await cur.fetchall()}
