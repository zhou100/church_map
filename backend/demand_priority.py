"""Demand-driven crawl priority: reach the metros visitors search first (#104).

``churches_due_for_fetch`` used to order only by ``a.last_try ASC NULLS FIRST``.
For never-tried churches every key is NULL, so the batch followed table order,
which is effectively church_id order from the OSM/IRS imports: coverage grew by
id range, not by where people search (see TODOS.md, "Now — data coverage").

This module holds the demand seed — a ranked list of US metropolitan areas and
the principal cities a visitor might type, in ``backend/data/metro_demand.json``
— plus the rank lookup and the city/state normalisation the fetch query's join
shares. The query in ``backend/db/repository.py`` applies these ordering rules:

* first-time fetches come before 30-day refreshes, which come before retries of
  failed sites, so a small set of known-failing sites cannot crowd out coverage;
* within a tier, a church in a priority metro sorts before a church outside the
  list, and priority metros sort by their rank (New York first, ...);
* inside a rank, never-tried first, then oldest attempt (the old rule);
* ``church_id`` breaks remaining ties, because the old query had no tiebreaker
  and Postgres was free to return a different order for the same rows.

The full order is priority never-tried -> priority stale refresh -> non-priority
never-tried -> non-priority stale refresh -> failure retries, with metro rank,
last_try and church_id after the tier. A "stale refresh" is a church with a
homepage 200 older than the freshness window; a "failure retry" is one with an
attempt but no successful homepage yet.

The 48-hour failure backoff and 30-day freshness rules are not duplicated
here: they live only in the SQL. ``tests/scrapers_v2/test_fetch_demand_order.py``
pins them against a real Postgres selection, so there is no second Python copy
of the WHERE/ORDER BY to keep in step (#113 removed the old mirror). This module
owns the seed, the ranking lookup the coverage report uses, and the city/state
normalisation that the SQL join and the report share.

City and state are matched after one normalisation rule, on BOTH sides:
:func:`normalize_city` / :func:`normalize_state` here and the SQL expressions
:func:`city_key_sql` / :func:`state_key_sql` return. The rule collapses runs of
whitespace (space, tab, newline, carriage return, form feed, vertical tab and
NBSP) to one space, then trims the ends, then folds case. Without that, a row
whose city is ``"St.  Charles\\t"`` or ``"St.\\u00a0Charles"`` misses the metro
it belongs to. ``churches_due_for_fetch`` builds its join from these expressions
and ``tests/scrapers_v2/test_fetch_demand_order.py`` checks the two agree on
real Postgres rows.

The repository passes the seed to Postgres as ONE JSON parameter
(:func:`priority_json`); no city name is written into SQL. When a search-traffic
table exists, rank the metros from it and keep this file as the fallback — the
query does not care where the seed comes from.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Mapping

DATA_PATH = Path(__file__).resolve().parent / "data" / "metro_demand.json"

DEFAULT_FRESH_DAYS = 30
DEFAULT_BACKOFF_HOURS = 48


class MetroDataError(ValueError):
    """The demand seed is unusable (bad field, bad rank, city listed twice)."""


@dataclass(frozen=True)
class Metro:
    """One priority metropolitan area and the city names it claims."""

    slug: str
    name: str
    rank: int
    # state (uppercase, 2 letters) -> city names already normalized to lowercase
    cities_by_state: Mapping[str, tuple[str, ...]]

    @property
    def city_keys(self) -> tuple[tuple[str, str], ...]:
        return tuple(
            (state, city)
            for state, cities in self.cities_by_state.items()
            for city in cities
        )


# The characters the SQL and Python rules both treat as whitespace. It is named
# explicitly instead of using \s: Python's \s is Unicode-wide (e.g. it also
# matches em space), while the SQL class below is ASCII plus NBSP, and the two
# sides must fold exactly the same strings.
_WHITESPACE_RUN = re.compile("[ \t\n\r\f\v\u00a0]+")

# The same class as a Postgres pattern. [[:space:]] covers ASCII whitespace;
# chr(160) adds no-break space, which not every locale's class includes.
_CITY_STATE_WS_SQL = "'[[:space:]' || chr(160) || ']+'"


def _collapse_whitespace(value: Any) -> str:
    """Collapse runs of whitespace to one space and trim the ends.

    ``strip(" ")``, not ``strip()``: Python's default strip also removes
    Unicode spaces the SQL class does not match (em space, ideographic space),
    which would make the two sides disagree on those strings.
    """
    return _WHITESPACE_RUN.sub(" ", str(value or "")).strip(" ")


def normalize_city(value: Any) -> str:
    """Match :func:`city_key_sql` (collapse whitespace, trim, lowercase)."""
    return _collapse_whitespace(value).lower()


def normalize_state(value: Any) -> str:
    """Match :func:`state_key_sql` (collapse whitespace, trim, uppercase)."""
    return _collapse_whitespace(value).upper()


def city_key_sql(column: str) -> str:
    """SQL expression that :func:`normalize_city` reproduces.

    ``regexp_replace`` collapses every whitespace run to one space and
    ``BTRIM`` removes the space it leaves at the ends. ``column`` is a trusted
    identifier (``"c.city"``), never user input.
    """
    return f"LOWER(BTRIM(regexp_replace({column}, {_CITY_STATE_WS_SQL}, ' ', 'g')))"


def state_key_sql(column: str) -> str:
    """SQL expression that :func:`normalize_state` reproduces."""
    return f"UPPER(BTRIM(regexp_replace({column}, {_CITY_STATE_WS_SQL}, ' ', 'g')))"


def _parse(payload: Any) -> tuple[Metro, ...]:
    if not isinstance(payload, dict):
        raise MetroDataError("demand seed must be a JSON object")
    raw_metros = payload.get("metros")
    if not isinstance(raw_metros, list) or not raw_metros:
        raise MetroDataError("demand seed needs a non-empty 'metros' list")

    metros: list[Metro] = []
    owners: dict[tuple[str, str], str] = {}
    slugs: set[str] = set()
    ranks: list[int] = []
    for raw in raw_metros:
        if not isinstance(raw, dict):
            raise MetroDataError(f"metro entry is not an object: {raw!r}")
        slug = str(raw.get("slug") or "").strip()
        name = str(raw.get("name") or "").strip()
        rank = raw.get("rank")
        if not slug or not name:
            raise MetroDataError(f"metro needs a slug and a name: {raw!r}")
        if slug in slugs:
            raise MetroDataError(f"duplicate metro slug: {slug}")
        if not isinstance(rank, int) or isinstance(rank, bool) or rank < 1:
            raise MetroDataError(f"{slug}: rank must be a positive integer")
        raw_cities = raw.get("cities_by_state")
        if not isinstance(raw_cities, dict) or not raw_cities:
            raise MetroDataError(f"{slug}: cities_by_state must be a non-empty object")

        cities_by_state: dict[str, tuple[str, ...]] = {}
        for raw_state, raw_names in raw_cities.items():
            state = normalize_state(raw_state)
            if len(state) != 2 or not state.isalpha():
                raise MetroDataError(f"{slug}: {raw_state!r} is not a 2-letter state")
            if state in cities_by_state:
                raise MetroDataError(
                    f"{slug}: duplicate state key {raw_state!r} "
                    f"(states are case-insensitive; {state} already listed)"
                )
            if not isinstance(raw_names, list) or not raw_names:
                raise MetroDataError(f"{slug}/{state}: city list must be non-empty")
            cities: list[str] = []
            for raw_city in raw_names:
                city = normalize_city(raw_city)
                if not city:
                    raise MetroDataError(f"{slug}/{state}: blank city name")
                owner = owners.get((state, city))
                if owner is not None:
                    raise MetroDataError(
                        f"{raw_city}, {state} is listed in both {owner} and {slug}"
                    )
                owners[(state, city)] = slug
                cities.append(city)
            cities_by_state[state] = tuple(cities)

        slugs.add(slug)
        ranks.append(rank)
        metros.append(Metro(slug=slug, name=name, rank=rank, cities_by_state=cities_by_state))

    if sorted(ranks) != list(range(1, len(ranks) + 1)):
        raise MetroDataError(
            "ranks must be 1..N without gaps or duplicates, got " + repr(sorted(ranks))
        )
    metros.sort(key=lambda m: m.rank)
    return tuple(metros)


def load_metros(path: str | Path | None = None) -> tuple[Metro, ...]:
    """Load and validate the ranked demand seed (cached per path)."""
    return _load(Path(path).resolve() if path else DATA_PATH.resolve())


@lru_cache(maxsize=8)
def _load(path: Path) -> tuple[Metro, ...]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise MetroDataError(f"cannot read demand seed {path}: {e}") from e
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as e:
        raise MetroDataError(f"demand seed {path} is not valid JSON: {e}") from e
    return _parse(payload)


def priority_rows(metros: Iterable[Metro] | None = None) -> tuple[dict[str, Any], ...]:
    """The seed as flat rows: state, normalized city, metro rank."""
    metros = tuple(metros) if metros is not None else load_metros()
    rows = [
        {"state": state, "city": city, "rank": metro.rank}
        for metro in metros
        for state, city in metro.city_keys
    ]
    rows.sort(key=lambda row: (row["rank"], row["state"], row["city"]))
    return tuple(rows)


def priority_json(metros: Iterable[Metro] | None = None) -> str:
    """The seed as the single JSON parameter ``churches_due_for_fetch`` binds."""
    if metros is None:
        return _default_priority_json()
    return json.dumps(priority_rows(metros), separators=(",", ":"), sort_keys=True)


@lru_cache(maxsize=1)
def _default_priority_json() -> str:
    return json.dumps(priority_rows(), separators=(",", ":"), sort_keys=True)


def priority_index(
    metros: Iterable[Metro] | None = None,
) -> Mapping[tuple[str, str], int]:
    """(state, normalized city) -> metro rank."""
    return {(row["state"], row["city"]): row["rank"] for row in priority_rows(metros)}


def metro_rank_for(
    city: Any, state: Any, metros: Iterable[Metro] | None = None
) -> int | None:
    """Rank of the priority metro that claims this city, or None."""
    return priority_index(metros).get((normalize_state(state), normalize_city(city)))
