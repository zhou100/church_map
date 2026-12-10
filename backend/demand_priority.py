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


# The characters the SQL and Python rules both treat as whitespace: ASCII
# whitespace plus every Unicode space separator (NBSP, ogham space, en/em and
# the other U+2000 spaces, narrow NBSP, medium mathematical space, ideographic
# space) and the line/paragraph separators. It is named explicitly instead of
# using \s, because Python's \s and Postgres's locale-dependent [[:space:]] do
# not agree on the non-ASCII members; listing them makes both sides fold the
# same strings whatever the database locale.
_NON_ASCII_SPACES = "".join(
    chr(code)
    for code in (
        0x00A0, 0x1680, *range(0x2000, 0x200B), 0x2028, 0x2029, 0x202F, 0x205F, 0x3000,
    )
)
_WHITESPACE_RUN = re.compile("[ \t\n\r\f\v" + _NON_ASCII_SPACES + "]+")

# Zero-width space and BOM are deleted, not turned into a space: they sit
# inside or around a word in pasted text ("St.<ZWSP>Louis") and are invisible.
_ZERO_WIDTH = chr(0x200B) + chr(0xFEFF)
_ZERO_WIDTH_RE = re.compile("[" + _ZERO_WIDTH + "]")

# Abbreviated words in a city name, expanded after case folding so "St. Louis",
# "St Louis", "st.louis" and "Saint Louis" share one key, and so do "North St.
# Paul" and "Port St Lucie" (mid-name). A word only counts at the start of the
# name or after a space, and only when followed by "." and/or a space, so
# "Stockton", "Mountlake Terrace" and "Fortuna" are untouched.
_ABBREVIATIONS = (("st", "saint"), ("ft", "fort"), ("mt", "mount"))
_ABBREVIATION_PATTERN = r"(^| ){short}(\. ?| )"
_ABBREVIATION_RES = tuple(
    (re.compile(_ABBREVIATION_PATTERN.format(short=short)), rf"\g<1>{full} ")
    for short, full in _ABBREVIATIONS
)


def _sql_chr_class(chars: str) -> str:
    """``chars`` as SQL ``chr(n)`` terms joined by ``||``: keeps the SQL ASCII."""
    return " || ".join(f"chr({ord(ch)})" for ch in chars)


# The same classes as Postgres patterns, built from the same character lists.
_CITY_STATE_WS_SQL = (
    "('[[:space:]' || " + _sql_chr_class(_NON_ASCII_SPACES) + " || ']+')"
)
_ZERO_WIDTH_SQL = "('[' || " + _sql_chr_class(_ZERO_WIDTH) + " || ']')"


def _collapse_whitespace(value: Any) -> str:
    """Delete zero-width characters, collapse whitespace runs to one space.

    The ends are trimmed later, after abbreviations are expanded (an expanded
    abbreviation can leave a trailing space). ``strip(" ")``, not ``strip()``:
    Python's default strip removes characters BTRIM keeps.
    """
    text = _ZERO_WIDTH_RE.sub("", str(value or ""))
    return _WHITESPACE_RUN.sub(" ", text)


def normalize_city(value: Any) -> str:
    """Match :func:`city_key_sql`.

    Delete zero-width characters, collapse whitespace, lowercase, expand
    St./Ft./Mt. to saint/fort/mount, then trim the ends.
    """
    city = _collapse_whitespace(value).lower()
    for pattern, replacement in _ABBREVIATION_RES:
        city = pattern.sub(replacement, city)
    return city.strip(" ")


def normalize_state(value: Any) -> str:
    """Match :func:`state_key_sql` (collapse whitespace, trim, uppercase)."""
    return _collapse_whitespace(value).strip(" ").upper()


def _sql_collapse(column: str) -> str:
    return (
        f"regexp_replace(regexp_replace({column}, {_ZERO_WIDTH_SQL}, '', 'g'), "
        f"{_CITY_STATE_WS_SQL}, ' ', 'g')"
    )


def city_key_sql(column: str) -> str:
    """SQL expression that :func:`normalize_city` reproduces.

    ``column`` is a trusted identifier (``"c.city"``), never user input. Every
    function used is IMMUTABLE, so migration 0010's partial expression index
    can be built on exactly this text; ``tests/test_demand_priority.py`` checks
    the migration and this function agree.
    """
    expr = f"LOWER({_sql_collapse(column)})"
    for short, full in _ABBREVIATIONS:
        pattern = _ABBREVIATION_PATTERN.format(short=short)
        expr = f"regexp_replace({expr}, '{pattern}', '\\1{full} ', 'g')"
    return f"BTRIM({expr})"


def state_key_sql(column: str) -> str:
    """SQL expression that :func:`normalize_state` reproduces."""
    return f"UPPER(BTRIM({_sql_collapse(column)}))"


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
                if owner == slug:
                    # A respelling this metro already lists ("St. Charles" and
                    # "Saint Charles" share one key): keep the first.
                    continue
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
