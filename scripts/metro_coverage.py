"""Coverage by metro, before and after demand-driven crawl priority (#104).

``churches_due_for_fetch`` used to order only by the last homepage attempt, so
the next batch was effectively table order (see TODOS.md, "Now — data
coverage"). It now sorts priority metros first (backend/data/metro_demand.json).
This report makes the difference visible on the SAME due set:

* which metros the next batch of ``--limit`` churches would fill, under the old
  order ("before") and the demand order ("after");
* coverage per metro: crawl-eligible churches (a website is recorded), how many
  have a homepage 200 ever ("covered"), and how many inside the 30-day
  freshness window ("fresh");
* the cities outside the priority list, so the seed's gaps are visible instead
  of hidden inside a total.

Two modes:

    DATABASE_URL read-only:  DATABASE_URL=postgresql://... python -m scripts.metro_coverage
    fixture replay:          python -m scripts.metro_coverage \\
                                 --fixture tests/fixtures/metro_demand_sample.json

The database mode opens a READ ONLY transaction and only SELECTs; it never
writes, never runs the crawler, and never calls a paid service. The fixture mode
applies the same rules from ``backend.demand_priority`` to a JSON snapshot, so
the comparison can be reviewed without a database. Option ``--json`` prints the
report as JSON; ``--limit`` defaults to the production fetch batch (50).

Fixture format::

    {
      "now": "2026-12-10T00:00:00Z",
      "_note": "where this snapshot came from (shown in the report)",
      "churches": [
        {"church_id": 1, "city": "Brooklyn", "state": "NY",
         "website": "https://example.test/",
         "last_ok": "2026-11-01T00:00:00Z" | null,   // latest homepage 200
         "last_try": "2026-12-09T00:00:00Z" | null}   // latest attempt, any status
      ]
    }
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from backend.demand_priority import (
    DEFAULT_BACKOFF_HOURS,
    DEFAULT_FRESH_DAYS,
    Metro,
    city_key_sql,
    load_metros,
    normalize_city,
    normalize_state,
    order_for_due,
    priority_index,
    state_key_sql,
)

DEFAULT_BATCH = 50
TOP_UNMATCHED = 10


# ----- shared building blocks ------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_time(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _redact_dsn(dsn: str) -> str:
    return re.sub(r"(://[^:/@]+:)[^@]*@", r"\1***@", dsn)


def _place_label(city: Any, state: Any) -> str:
    """Readable city/state, with missing values called out instead of ', '."""
    city_key = normalize_city(city)
    state_key = normalize_state(state)
    if not city_key or not state_key:
        return "(missing city/state)"
    return f"{city_key.title()}, {state_key}"


def _eligible_rows(rows: Iterable[Mapping[str, Any]]) -> Iterable[Mapping[str, Any]]:
    return [row for row in rows if (row.get("website") or "").strip()]


def _aggregate(rows: Iterable[Mapping[str, Any]], now: datetime, fresh_days: int):
    """Per (state, city): eligible / covered / fresh counts."""
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for row in _eligible_rows(rows):
        state = normalize_state(row.get("state"))
        city = normalize_city(row.get("city"))
        group = groups.setdefault(
            (state, city),
            {"state": state, "city": city, "eligible": 0, "covered": 0, "fresh": 0},
        )
        group["eligible"] += 1
        last_ok = _parse_time(row.get("last_ok"))
        if last_ok is not None:
            group["covered"] += 1
            if last_ok >= now - timedelta(days=fresh_days):
                group["fresh"] += 1
    return list(groups.values())


def _coverage_by_metro(
    aggregates: Iterable[Mapping[str, Any]], metros: Sequence[Metro]
):
    index = priority_index(metros)
    stats = {
        metro.rank: {
            "rank": metro.rank,
            "name": metro.name,
            "eligible": 0,
            "covered": 0,
            "fresh": 0,
        }
        for metro in metros
    }
    other = {"rank": None, "name": "(outside the priority metros)", "eligible": 0,
             "covered": 0, "fresh": 0}
    unmatched: dict[str, int] = {}
    for group in aggregates:
        state = normalize_state(group.get("state"))
        city = normalize_city(group.get("city"))
        rank = index.get((state, city))
        target = stats[rank] if rank is not None else other
        for field in ("eligible", "covered", "fresh"):
            target[field] += int(group.get(field) or 0)
        if rank is None:
            place = _place_label(city, state)
            unmatched[place] = unmatched.get(place, 0) + int(group.get("eligible") or 0)
    ordered = [stats[metro.rank] for metro in metros]
    top_unmatched = [
        {"place": place, "eligible": count}
        for place, count in sorted(
            unmatched.items(), key=lambda item: (-item[1], item[0])
        )[:TOP_UNMATCHED]
    ]
    return ordered, other, top_unmatched


def _batch_counts(
    rows: Iterable[Mapping[str, Any]], metros: Sequence[Metro]
) -> tuple[dict[int, int], int]:
    index = priority_index(metros)
    counts = {metro.rank: 0 for metro in metros}
    other = 0
    for row in rows:
        rank = index.get(
            (normalize_state(row.get("state")), normalize_city(row.get("city")))
        )
        if rank is None:
            other += 1
        else:
            counts[rank] += 1
    return counts, other


def _report(
    *,
    source: str,
    now: datetime,
    limit: int,
    fresh_days: int,
    backoff_hours: int,
    due_total: int,
    before: Sequence[Mapping[str, Any]],
    after: Sequence[Mapping[str, Any]],
    aggregates: Iterable[Mapping[str, Any]],
    metros: Sequence[Metro],
) -> dict[str, Any]:
    coverage, other, top_unmatched = _coverage_by_metro(aggregates, metros)
    before_counts, before_other = _batch_counts(before, metros)
    after_counts, after_other = _batch_counts(after, metros)
    rows = [
        {
            "rank": metro.rank,
            "name": metro.name,
            "before": before_counts[metro.rank],
            "after": after_counts[metro.rank],
            "eligible": coverage[i]["eligible"],
            "covered": coverage[i]["covered"],
            "fresh": coverage[i]["fresh"],
        }
        for i, metro in enumerate(metros)
    ]
    before_priority = sum(before_counts.values())
    after_priority = sum(after_counts.values())
    return {
        "source": source,
        "now": _iso(now),
        "limit": limit,
        "fresh_days": fresh_days,
        "backoff_hours": backoff_hours,
        "due": due_total,
        "metros": rows,
        "other": {
            "name": other["name"],
            "before": before_other,
            "after": after_other,
            "eligible": other["eligible"],
            "covered": other["covered"],
            "fresh": other["fresh"],
        },
        "before_total": len(before),
        "after_total": len(after),
        "before_priority": before_priority,
        "after_priority": after_priority,
        "unmatched_cities": top_unmatched,
    }


# ----- fixture mode ----------------------------------------------------------


def build_fixture_report(
    path: str | Path,
    *,
    limit: int = DEFAULT_BATCH,
    fresh_days: int = DEFAULT_FRESH_DAYS,
    backoff_hours: int = DEFAULT_BACKOFF_HOURS,
    metros: Sequence[Metro] | None = None,
) -> dict[str, Any]:
    """Replay the fetch rules on a JSON snapshot (no database)."""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("churches"), list):
        raise ValueError(f"{path}: expected an object with a 'churches' list")
    now = _parse_time(payload.get("now"))
    if now is None:
        raise ValueError(f"{path}: 'now' is required so the replay is deterministic")
    metros = tuple(metros) if metros is not None else load_metros()
    rows = [
        {**row,
         "last_ok": _parse_time(row.get("last_ok")),
         "last_try": _parse_time(row.get("last_try"))}
        for row in payload["churches"]
    ]
    due = order_for_due(
        rows, now, fresh_days=fresh_days, backoff_hours=backoff_hours, metros=metros
    )
    before = order_for_due(
        rows, now, fresh_days=fresh_days, backoff_hours=backoff_hours,
        by_demand=False, limit=limit, metros=metros,
    )
    source = f"fixture {Path(path).as_posix()}"
    note = payload.get("_note")
    if note:
        source += f" ({note})"
    return _report(
        source=source,
        now=now,
        limit=limit,
        fresh_days=fresh_days,
        backoff_hours=backoff_hours,
        due_total=len(due),
        before=before,
        after=due[:limit],
        aggregates=_aggregate(rows, now, fresh_days),
        metros=metros,
    )


# ----- database mode ---------------------------------------------------------

_COVERAGE_SQL = f"""
    WITH latest_ok AS (
        SELECT church_id, MAX(fetched_at) AS last_ok
          FROM raw_crawl_artifacts
         WHERE kind = 'homepage' AND http_status = 200
         GROUP BY church_id
    )
    SELECT {state_key_sql("c.state")}, {city_key_sql("c.city")},
           COUNT(*), COUNT(l.last_ok),
           COUNT(*) FILTER (
               WHERE l.last_ok >= NOW() - (%s || ' days')::interval
           )
      FROM churches c
      LEFT JOIN latest_ok l ON l.church_id = c.church_id
     WHERE c.website IS NOT NULL AND c.website <> ''
     GROUP BY 1, 2
"""

# Same eligibility gate as churches_due_for_fetch, counted instead of listed.
_DUE_COUNT_SQL = """
    WITH latest_ok AS (
        SELECT church_id, MAX(fetched_at) AS last_ok
          FROM raw_crawl_artifacts
         WHERE kind = 'homepage' AND http_status = 200
         GROUP BY church_id
    ),
    latest_attempt AS (
        SELECT church_id, MAX(fetched_at) AS last_try
          FROM raw_crawl_artifacts
         WHERE kind = 'homepage'
         GROUP BY church_id
    )
    SELECT COUNT(*), NOW()
      FROM churches c
      LEFT JOIN latest_ok      l ON l.church_id = c.church_id
      LEFT JOIN latest_attempt a ON a.church_id = c.church_id
     WHERE c.website IS NOT NULL AND c.website <> ''
       AND (l.last_ok IS NULL OR l.last_ok < NOW() - (%s || ' days')::interval)
       AND (a.last_try IS NULL OR a.last_try < NOW() - (%s || ' hours')::interval)
"""


async def _collect_database(dsn: str, *, limit: int, fresh_days: int, backoff_hours: int):
    from psycopg import AsyncConnection

    from backend.db.repository import CrawlRepository

    con = await AsyncConnection.connect(dsn, prepare_threshold=None)
    try:
        # psycopg3 has already started a transaction by the first statement, so
        # BEGIN here would only make Postgres warn. REPEATABLE READ makes the
        # four queries below read one snapshot; READ ONLY keeps the report from
        # writing to whatever DATABASE_URL names.
        await con.execute(
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
        )
        repo = CrawlRepository(con)
        before = await repo.churches_due_for_fetch(
            limit, fresh_days, failure_backoff_hours=backoff_hours, by_demand=False
        )
        after = await repo.churches_due_for_fetch(
            limit, fresh_days, failure_backoff_hours=backoff_hours
        )
        ids = sorted({int(t["church_id"]) for t in (*before, *after)})
        places: dict[int, tuple[str | None, str | None]] = {}
        if ids:
            cur = await con.execute(
                "SELECT church_id, city, state FROM churches WHERE church_id = ANY(%s)",
                (ids,),
            )
            for church_id, city, state in await cur.fetchall():
                places[int(church_id)] = (city, state)
        for target in (*before, *after):
            target["city"], target["state"] = places.get(
                int(target["church_id"]), (None, None)
            )
        cur = await con.execute(_COVERAGE_SQL, (str(fresh_days),))
        aggregates = [
            {"state": state, "city": city, "eligible": eligible,
             "covered": covered, "fresh": fresh}
            for state, city, eligible, covered, fresh in await cur.fetchall()
        ]
        cur = await con.execute(
            _DUE_COUNT_SQL, (str(fresh_days), str(backoff_hours))
        )
        due_total, now = await cur.fetchone()
    finally:
        await con.rollback()
        await con.close()
    return now, int(due_total), before, after, aggregates


def build_database_report(
    dsn: str,
    *,
    limit: int = DEFAULT_BATCH,
    fresh_days: int = DEFAULT_FRESH_DAYS,
    backoff_hours: int = DEFAULT_BACKOFF_HOURS,
) -> dict[str, Any]:
    # The query and the report columns must use the same seed, so both come
    # from load_metros() rather than an overridable argument.
    metros = load_metros()
    now, due_total, before, after, aggregates = asyncio.run(
        _collect_database(
            dsn, limit=limit, fresh_days=fresh_days, backoff_hours=backoff_hours
        )
    )
    return _report(
        source=f"database {_redact_dsn(dsn)}",
        now=now,
        limit=limit,
        fresh_days=fresh_days,
        backoff_hours=backoff_hours,
        due_total=due_total,
        before=before,
        after=after,
        aggregates=aggregates,
        metros=metros,
    )


# ----- rendering -------------------------------------------------------------


def _pct(part: int, whole: int) -> str:
    return "   n/a" if not whole else f"{100.0 * part / whole:5.1f}%"


def render(report: Mapping[str, Any]) -> str:
    lines: list[str] = []
    add = lines.append
    add("Demand-driven crawl fetch priority - coverage by metro (#104)")
    add(f"source: {report['source']}")
    add(f"evaluated at: {report['now']}")
    add(
        f"batch limit {report['limit']}; freshness {report['fresh_days']} days; "
        f"failure backoff {report['backoff_hours']} hours; "
        f"{len(report['metros'])} priority metros"
    )
    add(f"due churches (same WHERE clause for before and after): {report['due']}")
    add("")
    add("Next fetch batch - the same due set, ordered two ways")
    add(f"{'rank':>4}  {'metro':<58}  {'before':>6}  {'after':>6}")
    add("-" * 82)
    for metro in report["metros"]:
        add(
            f"{metro['rank']:>4}  {metro['name'][:58]:<58}  "
            f"{metro['before']:>6}  {metro['after']:>6}"
        )
    other = report["other"]
    add(
        f"{'--':>4}  {other['name'][:58]:<58}  "
        f"{other['before']:>6}  {other['after']:>6}"
    )
    add("-" * 82)
    add(
        f"{'':>4}  {'priority-metro share of the batch':<58}  "
        f"{_pct(report['before_priority'], report['before_total']):>7}  "
        f"{_pct(report['after_priority'], report['after_total']):>7}"
    )
    add("")
    add("Coverage of crawl-eligible churches (a website is recorded)")
    add(
        f"{'rank':>4}  {'metro':<58}  {'eligible':>8}  {'covered':>7}  "
        f"{'fresh':>5}"
    )
    add("-" * 94)
    for metro in report["metros"]:
        add(
            f"{metro['rank']:>4}  {metro['name'][:58]:<58}  "
            f"{metro['eligible']:>8}  "
            f"{metro['covered']:>4} {_pct(metro['covered'], metro['eligible'])}  "
            f"{metro['fresh']:>2} {_pct(metro['fresh'], metro['eligible'])}"
        )
    add(
        f"{'--':>4}  {other['name'][:58]:<58}  {other['eligible']:>8}  "
        f"{other['covered']:>4} {_pct(other['covered'], other['eligible'])}  "
        f"{other['fresh']:>2} {_pct(other['fresh'], other['eligible'])}"
    )
    eligible = sum(m["eligible"] for m in report["metros"]) + other["eligible"]
    add("-" * 94)
    add(f"{'':>4}  {'total':<58}  {eligible:>8}")
    add("")
    if report["unmatched_cities"]:
        add(
            "Largest cities outside the priority list "
            "(the seed's recall gap, by eligible churches):"
        )
        for row in report["unmatched_cities"]:
            add(f"  {row['place']}: {row['eligible']}")
    else:
        add("No crawl-eligible church sits outside the priority list in this data.")
    return "\n".join(lines)


# ----- CLI -------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Per-metro crawl coverage before/after demand ordering (#104)."
    )
    parser.add_argument(
        "--fixture", type=Path,
        help="Replay a JSON snapshot instead of reading DATABASE_URL (see module docstring).",
    )
    parser.add_argument(
        "--database-url", default=None,
        help="Postgres URL to read (default: DATABASE_URL). Opened READ ONLY.",
    )
    parser.add_argument("--limit", type=int, default=DEFAULT_BATCH,
                        help=f"fetch batch size to compare (default {DEFAULT_BATCH})")
    parser.add_argument("--fresh-days", type=int, default=DEFAULT_FRESH_DAYS)
    parser.add_argument("--backoff-hours", type=int, default=DEFAULT_BACKOFF_HOURS)
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.fixture:
        report = build_fixture_report(
            args.fixture,
            limit=args.limit,
            fresh_days=args.fresh_days,
            backoff_hours=args.backoff_hours,
        )
    else:
        dsn = args.database_url or os.environ.get("DATABASE_URL")
        if not dsn:
            print(
                "No DATABASE_URL: set it, pass --database-url, or use "
                "--fixture tests/fixtures/metro_demand_sample.json",
                file=sys.stderr,
            )
            return 2
        report = build_database_report(
            dsn,
            limit=args.limit,
            fresh_days=args.fresh_days,
            backoff_hours=args.backoff_hours,
        )
    print(json.dumps(report, indent=2) if args.json else render(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
