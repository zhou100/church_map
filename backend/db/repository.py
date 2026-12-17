"""
Repository layer. All runtime SQL lives here; routers do not touch psycopg
directly. Two SQLite-era practices are intentionally undone:

  * `?` placeholders → `%s` (psycopg pyformat style)
  * `cursor.lastrowid` → `INSERT ... RETURNING id`

Tables are lowercase (`churches`, `reviews`, `users`, `api_usage`,
`church_embeddings`) per migration 0001. Postgres folds unquoted identifiers
to lowercase, so passing `Churches` would silently return zero rows.
"""
from __future__ import annotations

import json
import math
from typing import Any, Mapping

from psycopg import AsyncConnection
from psycopg.errors import UndefinedColumn
from psycopg.rows import dict_row

from backend.db.lock_retry import claim_church, with_lock_retry
from backend.demand_priority import city_key_sql, priority_json, state_key_sql


# ----- Churches ------------------------------------------------------------

# How much a newcomer can learn about a church before a first visit: what
# people say, when to go, and what the church says about itself. The landing
# page asks for a city in this order and takes its "Start here" picks from the
# top, so the whole ranking (score, then distance) has to happen here, before
# LIMIT; frontend/src/churchProfile.js only drops rows it won't recommend.
STARTING_POINT_SCORE = """(
      CASE WHEN COUNT(r.review_id) > 0 THEN 3 ELSE 0 END
    + CASE WHEN BTRIM(COALESCE(c.service_times, '')) <> '' THEN 2 ELSE 0 END
    + CASE WHEN BTRIM(COALESCE(c.website_summary, '')) <> '' THEN 2 ELSE 0 END
    + CASE WHEN jsonb_typeof(c.extracted_tags->'service_languages') = 'array'
            AND jsonb_array_length(c.extracted_tags->'service_languages') > 0 THEN 1 ELSE 0 END
    + CASE WHEN COALESCE(c.extracted_tags->>'worship_style', '') <> '' THEN 1 ELSE 0 END
    + CASE WHEN jsonb_typeof(c.extracted_tags->'programs') = 'array'
            AND jsonb_array_length(c.extracted_tags->'programs') > 0 THEN 1 ELSE 0 END
    + CASE WHEN COALESCE(c.extracted_tags->>'theological_stance', '') <> ''
            OR (jsonb_typeof(c.extracted_tags->'statement_of_faith') = 'array'
                AND jsonb_array_length(c.extracted_tags->'statement_of_faith') > 0)
           THEN 1 ELSE 0 END
)"""



def _city_median(axis: str) -> str:
    """Median church latitude or longitude in the listed city: the middle of
    the city, where ties between equally documented churches go. Uncorrelated,
    so Postgres evaluates it once per query. Binds (city, state)."""
    return f"""(
            SELECT percentile_disc(0.5) WITHIN GROUP (ORDER BY m.{axis})
              FROM churches m
             WHERE LOWER(m.city) = LOWER(%s) AND LOWER(m.state) = LOWER(%s)
               AND m.latitude IS NOT NULL AND m.longitude IS NOT NULL
        )"""


# ORDER BY clauses for a city listing, keyed by the `sort` query param, with
# how many (city, state) pairs each binds. Literal SQL only; the router
# rejects any key not in this map.
CITY_ORDERINGS = {
    "default": ("""
        (c.website_summary IS NOT NULL OR c.extracted_tags IS NOT NULL) DESC,
        review_count DESC,
        c.name ASC, c.church_id ASC""", 0),
    "starting_point": (f"""
        {STARTING_POINT_SCORE} DESC,
        SQRT(POWER(c.latitude - {_city_median("latitude")}, 2)
           + POWER(c.longitude - {_city_median("longitude")}, 2)) ASC NULLS LAST,
        c.name ASC, c.church_id ASC""", 2),
}


def _visitor_reviews_sql(where: str) -> str:
    """One row per visitor for a church scope, for rating aggregates.

    A signed-in visitor (``user_id``) counts once even after rating the same
    church on several days. Each field keeps their newest non-null answer,
    while ``review_id`` and ``created_at`` identify their newest review.
    Legacy reviews with no ``user_id`` cannot be linked to each other, so each
    stays its own visitor rather than being dropped or collapsed.
    """
    order = "rv.created_at DESC NULLS LAST, rv.review_id DESC"

    def latest(column: str, *, non_null: bool = False) -> str:
        filt = f" FILTER (WHERE rv.{column} IS NOT NULL)" if non_null else ""
        return f"(array_agg(rv.{column} ORDER BY {order}){filt})[1]"

    return f"""(
        SELECT
            {latest('review_id')}                    AS review_id,
            {latest('rating', non_null=True)}        AS rating,
            {latest('worship_energy', non_null=True)} AS worship_energy,
            {latest('community_warmth', non_null=True)} AS community_warmth,
            {latest('sermon_depth', non_null=True)}  AS sermon_depth,
            {latest('childrens_programs', non_null=True)} AS childrens_programs,
            {latest('theological_openness', non_null=True)} AS theological_openness,
            {latest('facilities', non_null=True)}    AS facilities,
            MAX(rv.created_at)                       AS created_at
        FROM reviews rv
        WHERE {where}
        GROUP BY COALESCE('u:' || rv.user_id::text, 'r:' || rv.review_id::text)
    )"""


_VISITOR_REVIEWS_SQL = _visitor_reviews_sql("rv.church_id = c.church_id")

# `_DIM_QUERY` produces the fields routers expect, including review aggregates.
# The visitor subquery keeps churches with zero reviews and yields at most one
# rating row per visitor; AVG returns NULL when no rows exist on the right side.
_DIM_SELECT = f"""
    SELECT
        c.church_id                                AS id,
        c.name,
        c.address,
        c.city,
        c.state,
        c.denomination,
        c.extracted_denomination,
        c.service_times,
        c.website,
        c.phone,
        c.language,
        c.cultural_background,
        c.website_summary,
        c.extracted_tags,
        c.latitude,
        c.longitude,
        c.kids_program,
        c.facebook_url,
        c.service_languages,
        c.display_tradition,
        c.scope_status,
        c.readiness_status AS readiness_status,
        c.verified_at,
        -- Where the facts behind the Verified badge were stated (own_site,
        -- denomination, fb_page): only for a church the publisher stamped.
        CASE WHEN c.verified_at IS NOT NULL THEN
            (SELECT array_agg(DISTINCT s.source_type ORDER BY s.source_type)
               FROM church_fact_sources s
              WHERE s.church_id = c.church_id AND s.source_type IS NOT NULL)
        END                                        AS verified_source_types,
        (SELECT jsonb_agg(jsonb_build_object(
                    'program_type', p.program_type, 'age_bands', to_jsonb(p.age_bands),
                    'name_stated', LEFT(p.name_stated, 60)) ORDER BY p.id)
           FROM church_programs p WHERE p.church_id = c.church_id) AS kids_programs,
        ROUND(AVG(r.rating)::numeric, 1)::float8   AS avg_rating,
        COUNT(r.review_id)                         AS review_count,
        -- Under three visitors the API shows each rating instead of an average (#160).
        CASE WHEN COUNT(r.review_id) BETWEEN 1 AND 2 THEN
            array_agg(r.rating ORDER BY r.created_at DESC NULLS LAST) FILTER (WHERE r.rating IS NOT NULL)
        END                                        AS few_ratings,
        AVG(r.worship_energy)                      AS avg_worship_energy,
        AVG(r.community_warmth)                    AS avg_community_warmth,
        AVG(r.sermon_depth)                        AS avg_sermon_depth,
        AVG(r.childrens_programs)                  AS avg_childrens_programs,
        AVG(r.theological_openness)                AS avg_theological_openness,
        AVG(r.facilities)                          AS avg_facilities,
        COUNT(r.worship_energy)                    AS worship_energy_count,
        COUNT(r.community_warmth)                  AS community_warmth_count,
        COUNT(r.sermon_depth)                      AS sermon_depth_count,
        COUNT(r.childrens_programs)                AS childrens_programs_count,
        COUNT(r.theological_openness)              AS theological_openness_count,
        COUNT(r.facilities)                        AS facilities_count
    FROM churches c
    LEFT JOIN LATERAL {_VISITOR_REVIEWS_SQL} r ON TRUE
"""

# Decision D-1: out_of_scope (non-Christian places), not_a_congregation
# (convents, businesses) and duplicate rows leave every public read, but are never
# deleted. NULL is legacy and stays visible; pending is shown until the church is
# ruled out, but is not yet eligible for published facts or visit-ready.
VISIBLE = "(c.scope_status IS NULL OR c.scope_status IN ('in_scope', 'in_scope_labeled', 'pending'))"

# Per field, the OSM element an active fill (migration 0011) came from: only
# while the column still holds exactly what the fill wrote, so a later edit or
# revert drops the attribution. Every read that shows these fields carries it,
# so the page can credit OpenStreetMap (ODbL).
OSM_SOURCES_SQL = """(SELECT jsonb_object_agg(f.field, jsonb_build_object(
                    'osm_type', f.osm_type, 'osm_id', f.osm_id,
                    'osm_timestamp', f.osm_timestamp, 'applied_at', f.applied_at))
           FROM osm_fills f
          WHERE f.church_id = c.church_id
            AND f.reverted_at IS NULL
            AND f.value = CASE f.field
                    WHEN 'service_times' THEN c.service_times
                    WHEN 'opening_hours' THEN c.opening_hours
                    WHEN 'phone' THEN c.phone
                    WHEN 'website' THEN c.website
                    WHEN 'denomination' THEN c.denomination
                    WHEN 'wheelchair' THEN c.wheelchair
                    WHEN 'street' THEN c.address
                END)"""


def _normalize_extracted_tags(value: Any) -> Any:
    """
    Postgres JSONB returns dict/list directly via psycopg's default adapters,
    while the existing API contract returns a parsed object. SQLite stored
    JSON as TEXT, so the old code did json.loads(row["extracted_tags"]). Any
    callers expecting that should pass the value through here.
    """
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = bytes(value).decode("utf-8")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return None
    return value


def extracted_filters(
    *,
    language: str | None = None,
    worship_style: str | None = None,
    stance: str | None = None,
    visit_ready: bool = False,
) -> tuple[str, list]:
    """SQL fragment + params for filtering on verified facts and website extraction.

    Languages combine verified service_languages and extracted_tags. Legacy
    name-derived language/culture labels are not service-language evidence.
    Worship style and stance continue to use website extraction only.

    No GIN index: these clauses always run alongside the city/state or ZIP
    predicate, which is indexed and cuts the corpus to a few hundred rows
    before any JSONB is touched.

    Clause text is built from literals only — user input rides in `%s`.
    """
    clauses: list[str] = []
    params: list = []

    if language:
        # jsonb_array_elements_text raises on a non-array, so the typeof
        # guard matters for any row whose extraction predates the current
        # schema or was written by hand.
        clauses.append(
            "EXISTS (SELECT 1 FROM ("
            " SELECT BTRIM(unnest(string_to_array(c.service_languages, ';'))) AS lang"
            " UNION ALL SELECT jsonb_array_elements_text("
            " CASE WHEN jsonb_typeof(c.extracted_tags->'service_languages') = 'array'"
            " THEN c.extracted_tags->'service_languages' ELSE '[]'::jsonb END)"
            ") languages WHERE LOWER(lang) = LOWER(%s))"
        )
        params.append(language)

    if worship_style:
        clauses.append("LOWER(c.extracted_tags->>'worship_style') = LOWER(%s)")
        params.append(worship_style)

    if stance:
        clauses.append("LOWER(c.extracted_tags->>'theological_stance') = LOWER(%s)")
        params.append(stance)

    if visit_ready:
        # Visit-ready filters strictly exclude call_first and unverified listings.
        clauses.append("c.readiness_status = 'visit_ready'")

    return "".join(f"\n              AND ({c})" for c in clauses), params


def _distance_miles(lat: str, lon: str) -> str:
    """Great-circle miles from (lat, lon), each an SQL expression; clamps
    rounding at coincident/antipodal points. NULL when the church has no
    coordinates: GREATEST skips NULLs, so without the CASE an unmapped church
    would be 0 mi."""
    return f"""CASE WHEN c.latitude IS NULL OR c.longitude IS NULL THEN NULL::float8
    ELSE 3958.8 * 2 * ASIN(SQRT(LEAST(1.0, GREATEST(0.0,
    POWER(SIN(RADIANS(c.latitude - {lat}) / 2), 2) +
    COS(RADIANS({lat})) * COS(RADIANS(c.latitude)) *
    POWER(SIN(RADIANS(c.longitude - {lon}) / 2), 2))))) END"""


def _city_center(axis: str) -> str:
    """Median latitude or longitude of a city's mapped, visible churches: the
    approximate center Search measures a city from and /search-center returns.
    Uncorrelated, so Postgres evaluates it once per query. Binds (city, state)."""
    return f"""(SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY m.{axis})
        FROM churches m
        WHERE LOWER(m.city) = LOWER(%s) AND LOWER(m.state) = LOWER(%s)
          AND {VISIBLE.replace("c.", "m.")}
          AND m.latitude BETWEEN -90 AND 90 AND m.longitude BETWEEN -180 AND 180)"""


# frontend/src/churchProfile.js KIDS_PROGRAM; \y is Postgres's \b.
_KIDS_PROGRAM = r"\y(kids?|child|children'?s?|youth|nursery|sunday school|vbs|vacation bible school)\y"

# Family kids options (frontend/src/preferences.js KIDS_OPTIONS, issue #126).
KIDS_OPTIONS = ("during_service", "kids_ministry", "youth_group")

# Legacy age bands still accepted via `prefer_kids_band` and old saved prefs.
KID_BANDS = ("preschool", "children", "youth")

_LEGACY_BAND_MAP = {
    "preschool": ("during_service", "kids_ministry"),
    "children": ("kids_ministry",),
    "youth": ("youth_group",),
}

_KIDS_OPTION_SQL = {
    "during_service": "p.program_type = 'during_service'",
    "kids_ministry": (
        "(p.age_bands && ARRAY['preschool', 'children']::text[]"
        " OR (cardinality(p.age_bands) = 0 AND p.program_type IS DISTINCT FROM 'during_service'))"
    ),
    "youth_group": "'youth' = ANY(p.age_bands)",
}


def kids_preference(kids: Any) -> list[str]:
    """Canonical kids options from `prefs["kids"]`. Accepts the new list of
    options (`during_service`, `kids_ministry`, `youth_group`), the previous
    `{bands, weekday_care}` shape, or the original boolean `True` (all three)."""
    if kids is True:
        return list(KIDS_OPTIONS)
    if isinstance(kids, (list, tuple)):
        selected = set(kids)
        return [opt for opt in KIDS_OPTIONS if opt in selected]
    if isinstance(kids, dict):
        mapped: set[str] = set()
        for band in kids.get("bands") or []:
            mapped.update(_LEGACY_BAND_MAP.get(band, ()))
        if kids.get("weekday_care") is True:
            mapped.add("kids_ministry")
        return [opt for opt in KIDS_OPTIONS if opt in mapped]
    return []


def fit_parts_sql(prefs: dict) -> tuple[dict[str, str], list, list[str]]:
    """Separate the questions `fit_sql` adds up, for ranking before paging.

    Owner decision (2026-12-12, #156): language first, then kids, then
    distance. A summed score cannot express that -- a worship match or a
    nearby partial match must not outrank a language match -- so
    `list_scoped(for_you)` orders these parts lexicographically. `fit_sql`
    still sums them for the cards and the score parity fixtures.

    Returns (parts, params, selected). `selected` names the questions the
    visitor actually asked; unselected parts are the literal `0`. A full
    match answers every selected question fully (kids' 0.5 fallback is
    partial, not full).
    """
    parts = {"language_fit": "0", "worship_fit": "0", "kids_fit": "0"}
    params: list = []
    selected: list[str] = []
    languages = [l.strip().lower() for l in prefs.get("languages") or [] if l.strip()]
    if languages:
        selected.append("language_fit")
        parts["language_fit"] = (
            "CASE WHEN EXISTS (SELECT 1 FROM ("
            " SELECT unnest(string_to_array(c.service_languages, ';')) AS lang"
            " UNION ALL SELECT jsonb_array_elements_text("
            " CASE WHEN jsonb_typeof(c.extracted_tags->'service_languages') = 'array'"
            " THEN c.extracted_tags->'service_languages' ELSE '[]'::jsonb END)"
            ") fit_languages WHERE LOWER(BTRIM(lang)) = ANY(%s)) THEN 1 ELSE 0 END"
        )
        params.append(languages)
    if prefs.get("worship"):
        selected.append("worship_fit")
        parts["worship_fit"] = (
            "CASE WHEN c.extracted_tags->>'worship_style' = ANY(%s) THEN 1 ELSE 0 END"
        )
        params.append(list(prefs["worship"]))
    kids_options = kids_preference(prefs.get("kids"))
    if kids_options:
        selected.append("kids_fit")
        match_clause = " OR ".join(_KIDS_OPTION_SQL[opt] for opt in kids_options)
        parts["kids_fit"] = (
            f"CASE WHEN EXISTS (SELECT 1 FROM church_programs p"
            f"  WHERE p.church_id = c.church_id AND ({match_clause})) THEN 1"
            f" WHEN NOT EXISTS (SELECT 1 FROM church_programs p WHERE p.church_id = c.church_id)"
            f"  AND (BTRIM(COALESCE(c.kids_program, '')) <> ''"
            f"   OR (jsonb_typeof(c.extracted_tags->'programs') = 'array' AND EXISTS ("
            f"    SELECT 1 FROM jsonb_array_elements(c.extracted_tags->'programs') program"
            f"     WHERE jsonb_typeof(program) = 'string' AND program #>> '{{}}' ~* %s))"
            f"   OR (COUNT(r.childrens_programs) >= 3 AND AVG(r.childrens_programs) > 4.0))"
            f" THEN 0.5 ELSE 0 END"
        )
        params.append(_KIDS_PROGRAM)
    return parts, params, selected


def fit_sql(prefs: dict) -> tuple[str, list]:
    """How much preference evidence a church has, the same number as `fitScore`
    in churchProfile.js: one point each for a language from verified facts or
    website extraction (never name guesses), the extracted worship style, and
    the asked-for kids options (During the service, Kids ministry, Youth group).
    A church with `church_programs` rows matching any selected kids option gets
    one point; a church with `church_programs` rows that do not match gets 0
    (known mismatch is never boosted above unknown). A church with no
    `church_programs` rows yet but with verified, extracted or highly rated
    kids evidence (backend/utils.py compute_tags) gets half a point; a church
    with no program data gets 0 (never negative).
    Needs the `_DIM_SELECT` review join and GROUP BY."""
    parts, params, _ = fit_parts_sql(prefs)
    return ("(" + " + ".join(parts.values()) + ")::float8"), params


# Explicit "similar distance" window (#155): within equal preference matches, a
# church with both a verified service time and a verified address outranks a
# closer listing missing either whenever it is within SIMILAR_DISTANCE_MILES of
# the closer listing. Using a continuous effective-distance offset
# (`distance_miles - SIMILAR_DISTANCE_MILES`) avoids arbitrary integer-mile
# cliffs (e.g. 1.56 mi vs 2.00 mi) while remaining a strict total order for SQL
# pagination. Outside this window, the closer church ranks first; the closer
# listing missing either verified field always stays in the list below.
SIMILAR_DISTANCE_MILES = 1.0

# A church counts as having verified visit details only when both service_times
# and address are non-blank AND have checked_at in church_fact_sources
# (migration 0006, the publish gate's ledger). Call-first listings are excluded
# so unconfirmed-activity churches never receive the visit-ready tie-break.
_VISIT_DETAILS_SQL = """(CASE WHEN BTRIM(COALESCE(c.service_times, '')) <> ''
    AND BTRIM(COALESCE(c.address, '')) <> ''
    AND COALESCE(c.readiness_status, '') <> 'call_first'
    AND EXISTS (
        SELECT 1 FROM church_fact_sources f
         WHERE f.church_id = c.church_id AND f.field = 'service_times'
           AND f.checked_at IS NOT NULL)
    AND EXISTS (
        SELECT 1 FROM church_fact_sources f
         WHERE f.church_id = c.church_id AND f.field = 'address'
           AND f.checked_at IS NOT NULL)
    THEN 1 ELSE 0 END)"""


class ChurchRepository:
    def __init__(self, con: AsyncConnection):
        self.con = con

    async def _execute_tolerant(self, cur, sql: str, params) -> None:
        """Execute SQL, falling back cleanly before migration 0015 adds readiness_status."""
        try:
            await cur.execute(sql, params)
        except UndefinedColumn as exc:
            if "readiness_status" not in str(exc):
                raise
            if hasattr(self.con, "rollback"):
                await self.con.rollback()
            await cur.execute(sql.replace("c.readiness_status", "NULL::text"), params)

    async def city_center(self, city: str, state: str) -> dict | None:
        """Approximate search origin from mapped, visible city records."""
        async with self.con.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"SELECT {_city_center('latitude')} AS lat, {_city_center('longitude')} AS lon",
                (city, state, city, state),
            )
            row = await cur.fetchone()
            return row if row and row["lat"] is not None and row["lon"] is not None else None

    async def list_nearby(self, lat: float, lon: float, radius_miles: float,
                          limit: int, offset: int, **filters) -> list[dict]:
        return await self.list_scoped(near=(lat, lon, radius_miles), limit=limit,
                                      offset=offset, **filters)

    def _scoped_select(
        self, *, city: str | None, state: str | None, name: str | None,
        near: tuple[float, float, float] | None,
        origin: tuple[float, float] | None,
        prefs: dict | None, filters: dict,
    ) -> tuple[str, list, list[str]]:
        """One SELECT over a city, name or circle scope, before LIMIT.

        Ranking columns (fit parts, visited-details tie-break) are selected
        here; the caller wraps them so ORDER BY can use the aliases.
        """
        if near is not None:
            origin = near[:2]
        if origin is not None:
            distance, dparams = _distance_miles("%s", "%s"), [origin[0], origin[0], origin[1]]
        elif city is not None:
            distance = _distance_miles(_city_center("latitude"), _city_center("longitude"))
            dparams = [city, state] * 3
        else:
            distance, dparams = "NULL::float8", []
        parts, fparams_fit, selected = fit_parts_sql(prefs or {})
        where, fparams = extracted_filters(**filters)
        if near is not None:
            # A cheap bounding box lets the (latitude, longitude) index cut
            # the corpus before the haversine runs. The circle filter still
            # decides membership, so corners of the box are excluded.
            lat_delta = near[2] / 69.0
            cos_lat = max(abs(math.cos(math.radians(origin[0]))), 1e-6)
            lon_delta = near[2] / (69.0 * cos_lat)
            bbox = (
                "c.latitude BETWEEN %s AND %s AND c.longitude BETWEEN %s AND %s"
            )
            sparams = [
                max(-90.0, origin[0] - lat_delta), min(90.0, origin[0] + lat_delta),
                max(-180.0, origin[1] - lon_delta), min(180.0, origin[1] + lon_delta),
            ]
            scope = f"({bbox}"
            if city is not None:
                # The visitor searched this city. A church in it that is
                # still waiting for coordinates (#145) is part of the answer:
                # include it with a NULL distance, counted and ranked inside
                # its language/kids tier. It never appears in a radius that
                # did not name a city.
                scope += (
                    " OR ((c.latitude IS NULL OR c.longitude IS NULL)"
                    " AND LOWER(c.city) = LOWER(%s) AND LOWER(c.state) = LOWER(%s))"
                )
                sparams += [city, state]
            scope += ")"
        elif name is not None:
            scope, sparams = "STRPOS(LOWER(c.name), LOWER(%s)) > 0", [name]
        else:
            scope, sparams = "LOWER(c.city) = LOWER(%s) AND LOWER(c.state) = LOWER(%s)", [city, state]
        inner = _DIM_SELECT.replace(
            "c.name,",
            f"c.name, {distance} AS distance_miles, "
            f"{parts['language_fit']} AS language_fit, "
            f"{parts['worship_fit']} AS worship_fit, "
            f"{parts['kids_fit']} AS kids_fit, "
            f"{_VISIT_DETAILS_SQL} AS visit_details, "
            f"{STARTING_POINT_SCORE} AS profile_score,",
            1,
        ) + f"""
            WHERE {scope} AND {VISIBLE}{where}
            GROUP BY c.church_id
        """
        return inner, [*dparams, *fparams_fit, *sparams, *fparams], selected

    @staticmethod
    def _full_fit(selected: list[str]) -> str:
        """A church answered every question the visitor asked, fully."""
        return " AND ".join(f"{part} = 1" for part in selected) or "TRUE"

    async def list_scoped(
        self, *, limit: int, offset: int,
        city: str | None = None, state: str | None = None, name: str | None = None,
        near: tuple[float, float, float] | None = None,
        origin: tuple[float, float] | None = None,
        sort: str = "nearest", prefs: dict | None = None, **filters,
    ) -> list[dict]:
        """One page of a city, name or radius scope, ranked before LIMIT.

        `nearest`: nearest to `origin`, which is the circle center for `near`
        and, for a city, its approximate center (`_city_center`) unless given;
        rows without coordinates carry a NULL distance and come last. `for_you`:
        selected service language first, then the selected kids program, then
        proximity (owner decision 2026-12-12, #156); within equal preference
        matches at a similar distance (within ``SIMILAR_DISTANCE_MILES`` = 1.0
        mile, via continuous ``distance_miles - SIMILAR_DISTANCE_MILES``), a
        church with both a verified service time and a verified address ranks
        ahead of a closer listing missing either (#155). Worship style is a
        later tie-break, so neither can overturn the priorities.
        Unselected questions are skipped. Unknown attributes score 0, never
        excluded. Every row carries `total_count` for the whole scope.
        """
        inner, params, _ = self._scoped_select(
            city=city, state=state, name=name, near=near, origin=origin,
            prefs=prefs, filters=filters,
        )
        order = {
            "nearest": "s.distance_miles ASC NULLS LAST, s.profile_score DESC, s.name ASC, s.id ASC",
            "starting_point": (
                "s.profile_score DESC, FLOOR(s.distance_miles) ASC NULLS LAST,"
                " s.distance_miles ASC NULLS LAST, s.name ASC, s.id ASC"
            ),
            "for_you": (
                "s.language_fit DESC, s.kids_fit DESC,"
                f" (s.distance_miles - CASE WHEN s.visit_details = 1 THEN {SIMILAR_DISTANCE_MILES} ELSE 0.0 END) ASC NULLS LAST,"
                " s.visit_details DESC, s.worship_fit DESC,"
                " s.distance_miles ASC NULLS LAST,"
                " s.profile_score DESC, s.name ASC, s.id ASC"
            ),
        }[sort]
        sql = f"""SELECT s.*,
        (s.language_fit + s.kids_fit + s.worship_fit)::float8 AS fit_score,
        COUNT(*) OVER () AS total_count,
        COUNT(*) FILTER (WHERE s.distance_miles IS NULL) OVER () AS unmapped_count
        FROM ({inner}) s
        {"WHERE (s.distance_miles <= %s + 1e-6 OR s.distance_miles IS NULL)" if near is not None else ""}
        ORDER BY {order} LIMIT %s OFFSET %s
        """
        params = [*params, *([near[2]] if near is not None else []), limit, offset]
        async with self.con.cursor(row_factory=dict_row) as cur:
            await self._execute_tolerant(cur, sql, params)
            return await cur.fetchall()

    async def list_auto_radius(
        self, *, city: str, state: str, limit: int, offset: int,
        sort: str = "for_you", prefs: dict | None = None,
        origin: tuple[float, float] | None = None,
        pinned_radius: float | None = None,
        default_radius_miles: float = 15.0, widen_radius_miles: float = 25.0,
        min_full_matches: int = 5, **filters,
    ) -> tuple[list[dict], dict]:
        """One page of the default local search area around a city or visitor.

        Starts at `default_radius_miles`; widens once to
        `widen_radius_miles` only when fewer than `min_full_matches`
        churches answer every selected question (with no preferences, every
        eligible church is a full match). The count is over the whole circle
        plus the searched city's unmapped churches, before pagination. Returns
        the rows and the scope actually used, so the UI can show the radius,
        explain a widening, and draw the same circle on the map. A city
        without a mapped center falls back to the old city listing
        (`radius_miles` is None), never to a nationwide one.

        `pinned_radius` is the radius page one already chose. Later pages
        pass it so publishing between requests cannot move the circle under
        the visitor. It does not lock the UI's Automatic mode.
        """
        if origin is None:
            center = await self.city_center(city, state)
            if center is None:
                rows = await self.list_scoped(
                    city=city, state=state, sort=sort, prefs=prefs,
                    limit=limit, offset=offset, **filters,
                )
                return rows, {
                    "origin": None, "radius_miles": None, "auto": True,
                    "widened": False, "full_match_count": None,
                    "unmapped_count": None,
                    "default_radius_miles": default_radius_miles,
                    "min_full_matches": min_full_matches,
                }
            origin = (center["lat"], center["lon"])

        if pinned_radius is not None:
            rows = await self.list_scoped(
                near=(origin[0], origin[1], pinned_radius), city=city, state=state,
                sort=sort, prefs=prefs, limit=limit, offset=offset, **filters,
            )
            return rows, {
                "origin": {"lat": origin[0], "lon": origin[1]},
                "radius_miles": pinned_radius,
                "auto": True,
                "widened": pinned_radius > default_radius_miles,
                "full_match_count": None,
                "unmapped_count": rows[0].get("unmapped_count") if rows else 0,
                "default_radius_miles": default_radius_miles,
                "min_full_matches": min_full_matches,
                "pinned": True,
            }

        inner, params, selected = self._scoped_select(
            city=city, state=state, name=None,
            near=(origin[0], origin[1], widen_radius_miles), origin=origin,
            prefs=prefs, filters=filters,
        )
        count_sql = (
            f"SELECT COUNT(*) FROM ({inner}) s"
            " WHERE (s.distance_miles <= %s + 1e-6 OR s.distance_miles IS NULL)"
            f" AND {self._full_fit(selected)}"
        )
        async with self.con.cursor() as cur:
            await self._execute_tolerant(cur, count_sql, [*params, default_radius_miles])
            full_match_count = (await cur.fetchone())[0]

        widened = full_match_count < min_full_matches
        radius_miles = widen_radius_miles if widened else default_radius_miles
        rows = await self.list_scoped(
            near=(origin[0], origin[1], radius_miles), city=city, state=state,
            sort=sort, prefs=prefs, limit=limit, offset=offset, **filters,
        )
        return rows, {
            "origin": {"lat": origin[0], "lon": origin[1]},
            "radius_miles": radius_miles,
            "auto": True,
            "widened": widened,
            "full_match_count": full_match_count,
            "unmapped_count": rows[0].get("unmapped_count") if rows else 0,
            "default_radius_miles": default_radius_miles,
            "min_full_matches": min_full_matches,
        }

    async def list_by_zip(
        self, zip_code: str, limit: int, offset: int, **filters
    ) -> list[dict]:
        where, fparams = extracted_filters(**filters)
        sql = _DIM_SELECT + f"""
            WHERE c.zip_code = %s AND {VISIBLE}{where}
            GROUP BY c.church_id
            LIMIT %s OFFSET %s
        """
        async with self.con.cursor(row_factory=dict_row) as cur:
            await self._execute_tolerant(cur, sql, (zip_code, *fparams, limit, offset))
            return await cur.fetchall()

    async def list_by_city_state(
        self, city: str, state: str, limit: int, offset: int,
        sort: str = "default", **filters
    ) -> list[dict]:
        if sort in ("nearest", "for_you"):
            return await self.list_scoped(city=city, state=state, sort=sort,
                                          limit=limit, offset=offset, **filters)
        where, fparams = extracted_filters(**filters)
        order_by, city_pairs = CITY_ORDERINGS[sort]
        sql = _DIM_SELECT + f"""
            WHERE LOWER(c.city) = LOWER(%s) AND LOWER(c.state) = LOWER(%s) AND {VISIBLE}{where}
            GROUP BY c.church_id
            ORDER BY {order_by}
            LIMIT %s OFFSET %s
        """
        order_params = (city, state) * city_pairs
        async with self.con.cursor(row_factory=dict_row) as cur:
            await self._execute_tolerant(cur, sql, (city, state, *fparams, *order_params, limit, offset))
            return await cur.fetchall()

    async def search_by_name(
        self, name: str, limit: int, offset: int, **filters
    ) -> list[dict]:
        """Search church names across every location, ranked by relevance."""
        where, fparams = extracted_filters(**filters)
        sql = _DIM_SELECT + f"""
            WHERE STRPOS(LOWER(c.name), LOWER(%s)) > 0 AND {VISIBLE}{where}
            GROUP BY c.church_id
            ORDER BY
                CASE
                    WHEN LOWER(c.name) = LOWER(%s) THEN 0
                    WHEN LEFT(LOWER(c.name), LENGTH(%s)) = LOWER(%s) THEN 1
                    ELSE 2
                END,
                (c.website_summary IS NOT NULL OR c.extracted_tags IS NOT NULL) DESC,
                review_count DESC,
                c.name ASC,
                c.city ASC,
                c.state ASC, c.church_id ASC
            LIMIT %s OFFSET %s
        """
        async with self.con.cursor(row_factory=dict_row) as cur:
            await self._execute_tolerant(
                cur,
                sql,
                (name, *fparams, name, name, name, limit, offset),
            )
            return await cur.fetchall()

    async def get(self, church_id: int) -> dict | None:
        sql = _DIM_SELECT + f"""
            WHERE c.church_id = %s AND {VISIBLE}
            GROUP BY c.church_id
        """
        async with self.con.cursor(row_factory=dict_row) as cur:
            await self._execute_tolerant(cur, sql, (church_id,))
            return await cur.fetchone()

    async def list_prerender_profiles(self, limit: int, after_id: int) -> list[dict]:
        """Return profile data for static church pages.

        A non-empty website summary is the publication gate. It is both a
        useful minimum for a search result and stricter than `extracted_at`,
        which is also stamped on failed extraction attempts.
        """
        sql = f"""
            SELECT
                c.church_id AS id,
                c.name,
                c.address,
                c.city,
                c.state,
                c.denomination,
                c.extracted_denomination,
                c.scope_status,
                c.readiness_status AS readiness_status,
                c.website,
                c.phone,
                c.website_summary,
                c.extracted_tags,
                c.latitude,
                c.longitude,
                {OSM_SOURCES_SQL} AS osm_sources
             FROM churches c
             WHERE c.church_id > %s
               AND {VISIBLE}
               AND c.website_summary IS NOT NULL
               AND BTRIM(c.website_summary) <> ''
             ORDER BY c.church_id
             LIMIT %s
        """
        async with self.con.cursor(row_factory=dict_row) as cur:
            await self._execute_tolerant(cur, sql, (after_id, limit))
            return await cur.fetchall()

    async def similar(self, church_id: int, k: int = 3) -> list[dict]:
        # Squared Euclidean distance on the 6 dimension averages of the target
        # church vs. every other church with at least one review. Inlined
        # rather than using pgvector because reviews aren't embeddings and
        # this keeps the query close to the SQLite original.
        sql = f"""
            WITH t AS (
                SELECT
                    COALESCE(AVG(worship_energy),       0) AS we,
                    COALESCE(AVG(community_warmth),     0) AS cw,
                    COALESCE(AVG(sermon_depth),         0) AS sd,
                    COALESCE(AVG(childrens_programs),   0) AS cp,
                    COALESCE(AVG(theological_openness), 0) AS to_,
                    COALESCE(AVG(facilities),           0) AS fac
                FROM {_visitor_reviews_sql("rv.church_id = %s")} r
            )
            SELECT
                c.church_id AS id, c.name, c.address, c.city, c.state,
                c.denomination, c.extracted_denomination, c.service_times, c.website, c.phone,
                c.language, c.cultural_background, c.readiness_status AS readiness_status,
                c.latitude, c.longitude,
                ROUND(AVG(r.rating)::numeric, 1)::float8 AS avg_rating,
                COUNT(r.review_id)                       AS review_count,
                CASE WHEN COUNT(r.review_id) BETWEEN 1 AND 2 THEN
                    array_agg(r.rating ORDER BY r.created_at DESC NULLS LAST) FILTER (WHERE r.rating IS NOT NULL)
                END                                      AS few_ratings,
                AVG(r.worship_energy)                    AS avg_worship_energy,
                AVG(r.community_warmth)                  AS avg_community_warmth,
                AVG(r.sermon_depth)                      AS avg_sermon_depth,
                AVG(r.childrens_programs)                AS avg_childrens_programs,
                AVG(r.theological_openness)              AS avg_theological_openness,
                AVG(r.facilities)                        AS avg_facilities,
                COUNT(r.worship_energy)                  AS worship_energy_count,
                COUNT(r.community_warmth)                AS community_warmth_count,
                COUNT(r.sermon_depth)                    AS sermon_depth_count,
                COUNT(r.childrens_programs)              AS childrens_programs_count,
                COUNT(r.theological_openness)            AS theological_openness_count,
                COUNT(r.facilities)                      AS facilities_count,
                (
                  POWER(COALESCE(AVG(r.worship_energy),       0) - t.we,  2) +
                  POWER(COALESCE(AVG(r.community_warmth),     0) - t.cw,  2) +
                  POWER(COALESCE(AVG(r.sermon_depth),         0) - t.sd,  2) +
                  POWER(COALESCE(AVG(r.childrens_programs),   0) - t.cp,  2) +
                  POWER(COALESCE(AVG(r.theological_openness), 0) - t.to_, 2) +
                  POWER(COALESCE(AVG(r.facilities),           0) - t.fac, 2)
                ) AS dist_sq
            FROM churches c
            JOIN LATERAL {_VISITOR_REVIEWS_SQL} r ON TRUE
            CROSS JOIN t
            WHERE c.church_id <> %s AND {VISIBLE}
            GROUP BY c.church_id, t.we, t.cw, t.sd, t.cp, t.to_, t.fac
            ORDER BY dist_sq ASC
            LIMIT %s
        """
        async with self.con.cursor(row_factory=dict_row) as cur:
            await self._execute_tolerant(cur, sql, (church_id, church_id, k))
            return await cur.fetchall()

    async def fact_sources(self, church_id: int) -> list[dict]:
        """Where each published fact was stated and when it was checked (no excerpts)."""
        sql = """
            SELECT field, source_url, source_type, checked_at
              FROM church_fact_sources
             WHERE church_id = %s
             ORDER BY field
        """
        async with self.con.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (church_id,))
            return await cur.fetchall()

    async def osm_profile(self, church_id: int) -> dict:
        """OSM-only columns (migration 0011) and, per field, the OSM element an
        active fill came from: only while the column still holds exactly what
        the fill wrote, so a later edit or revert drops the attribution."""
        sql = f"""
            SELECT c.opening_hours, c.wheelchair, {OSM_SOURCES_SQL} AS osm_sources
              FROM churches c
             WHERE c.church_id = %s
        """
        async with self.con.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (church_id,))
            return await cur.fetchone() or {}

    async def programs(self, church_id: int) -> list[dict]:
        """Kids, youth and childcare programs stated on the church's archived
        pages (migration 0007), youngest band first, with their evidence."""
        sql = """
            SELECT program_type, age_bands, name_stated, ages_stated, schedule_stated,
                   campus_stated, excerpt, source_url, page_fetched_at, evidence_class
              FROM church_programs
             WHERE church_id = %s
             ORDER BY CASE
                        WHEN 'preschool' = ANY(age_bands) THEN 0
                        WHEN 'children' = ANY(age_bands) THEN 1
                        WHEN 'youth' = ANY(age_bands) THEN 2
                        WHEN cardinality(age_bands) = 0 THEN 3
                        ELSE 4
                      END, id
        """
        async with self.con.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (church_id,))
            return await cur.fetchall()

    async def get_enrichment_cache(self, church_id: int) -> dict | None:
        sql = """
            SELECT google_photos, google_hours
            FROM churches
            WHERE church_id = %s
        """
        async with self.con.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (church_id,))
            return await cur.fetchone()


# ----- Reviews -------------------------------------------------------------


class ReviewRepository:
    def __init__(self, con: AsyncConnection):
        self.con = con

    async def list_by_church(self, church_id: int) -> list[dict]:
        sql = """
            SELECT review_id, church_id, rating, comment,
                   worship_energy, community_warmth, sermon_depth,
                   childrens_programs, theological_openness, facilities,
                   created_at, reviewer_name, reviewer_avatar, user_id
            FROM reviews
            WHERE church_id = %s
            ORDER BY created_at DESC NULLS LAST, review_id DESC
        """
        async with self.con.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (church_id,))
            rows = await cur.fetchall()
        return [
            {
                "id": r["review_id"],
                # Internal visitor binding for summarize; the router strips it
                # before returning the public review list.
                "user_id": r["user_id"],
                "rating": r["rating"],
                "comment": r["comment"],
                "worship_energy": r["worship_energy"],
                "community_warmth": r["community_warmth"],
                "sermon_depth": r["sermon_depth"],
                "childrens_programs": r["childrens_programs"],
                "theological_openness": r["theological_openness"],
                "facilities": r["facilities"],
                "created_at": r["created_at"].isoformat() if r["created_at"] else None,
                "reviewer_name": r["reviewer_name"],
                "reviewer_avatar": r["reviewer_avatar"],
            }
            for r in rows
        ]

    async def rated_since(self, church_id: int, user_id: int, seconds: int) -> bool:
        sql = """
            SELECT EXISTS (
                SELECT 1 FROM reviews
                 WHERE church_id = %s AND user_id = %s
                   AND created_at > now() - make_interval(secs => %s))
        """
        async with self.con.cursor() as cur:
            await cur.execute(sql, (church_id, user_id, seconds))
            return (await cur.fetchone())[0]

    async def insert(
        self,
        *,
        church_id: int,
        rating: float,
        comment: str | None,
        worship_energy: float | None,
        community_warmth: float | None,
        sermon_depth: float | None,
        childrens_programs: float | None,
        theological_openness: float | None,
        facilities: float | None,
        user_id: int,
        reviewer_name: str,
        reviewer_avatar: str,
    ) -> int:
        sql = """
            INSERT INTO reviews (
                church_id, rating, comment,
                worship_energy, community_warmth, sermon_depth,
                childrens_programs, theological_openness, facilities,
                user_id, reviewer_name, reviewer_avatar
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING review_id
        """
        async with self.con.cursor() as cur:
            await cur.execute(
                sql,
                (
                    church_id, rating, comment,
                    worship_energy, community_warmth, sermon_depth,
                    childrens_programs, theological_openness, facilities,
                    user_id, reviewer_name, reviewer_avatar,
                ),
            )
            row = await cur.fetchone()
        return row[0]


# ----- Users ---------------------------------------------------------------


class UserRepository:
    def __init__(self, con: AsyncConnection):
        self.con = con

    async def upsert(
        self, *, google_id: str, email: str, name: str, avatar_url: str
    ) -> dict:
        # ON CONFLICT updates name/email/avatar so a user changing their
        # Google profile picture is reflected next sign-in. RETURNING means
        # one round-trip for the whole upsert+fetch.
        sql = """
            INSERT INTO users (google_id, email, name, avatar_url)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (google_id) DO UPDATE SET
                email      = EXCLUDED.email,
                name       = EXCLUDED.name,
                avatar_url = EXCLUDED.avatar_url
            RETURNING user_id, name, email, avatar_url
        """
        async with self.con.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (google_id, email, name, avatar_url))
            return await cur.fetchone()


# ----- Crawl pipeline (Phase B) --------------------------------------------


# The pages website_v3 reads (fetch.CANDIDATE_PATHS plus the homepage). Visit-fact
# pages (kids, contact, events, …) are archived too but wait for their own stage;
# extraction selection, stale counting and re-queue all filter on this one list.
WEBSITE_V3_KINDS = ["homepage", "about", "beliefs", "ministries", "services"]

# ----- fetch selection ------------------------------------------------------

# churches_due_for_fetch: two CTEs track the two eligibility rules. latest_ok
# holds the freshness window for successful homepage fetches (skip for
# fresh_days). latest_attempt holds ANY homepage attempt — successful or not —
# so a church that timed out / robots-disallowed / 5xx'd doesn't get retried
# every 4 hours. Without that backoff, a few hundred permanently-broken sites
# would consume every batch and starve never-tried churches. Both rules are
# unchanged by demand ordering (#104).
_DUE_LATEST_CTES = """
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
            )"""

# The ranked metro seed is bound as ONE JSON parameter (backend/data/
# metro_demand.json via demand_priority.priority_json); no city name lives in
# this SQL. A church with no metro keeps metro_rank NULL and sorts after every
# priority metro. The join normalises city and state with the SAME rule as
# demand_priority.normalize_city/normalize_state (zero-width characters
# dropped, ASCII and Unicode whitespace runs collapsed, case folded, St./Ft./Mt.
# expanded, ends trimmed) so "St.  Charles\t" matches "Saint Charles" (#113).
# Migration 0010 indexes exactly these expressions, partial on the website
# predicate below; tests/test_demand_priority.py keeps the two in step.
# The seed stays one JSON parameter: on production it is a ~57 KB bind that the
# plan shows as a 0.25 ms Function Scan of a ~117-142 ms query, so unnest(text[],
# text[], int[]) was measured as not worth the extra binding code (#113).
# The selected rows carry metro_rank, which the fetch batch counts as
# priority_metro_count — a count only, no church_id or URL leaves the query.
_DUE_DEMAND_CTE = """,
            demand_metro AS (
                SELECT (m->>'state')     AS state,
                       (m->>'city')      AS city_key,
                       (m->>'rank')::int AS metro_rank
                  FROM jsonb_array_elements(%s::jsonb) AS m
            )"""

_DUE_DEMAND_JOIN = f"""
              LEFT JOIN demand_metro d
                     ON d.state    = {state_key_sql("c.state")}
                    AND d.city_key = {city_key_sql("c.city")}"""

# Demand ordering, in tiers so a known-failing site cannot crowd out first-time
# fetches or 30-day refreshes:
#   priority never-tried -> priority stale refresh
#   -> non-priority never-tried -> non-priority stale refresh
#   -> failure retries (attempted, but no homepage 200 yet, and past the 48h
#      backoff; ~22% of sites fail, and the top metro alone could otherwise eat
#      a whole day's quota every 48 hours).
# Inside a tier: metro rank, never-tried/oldest attempt, then church_id (the
# deterministic tiebreaker the old query lacked). The WHERE predicates above
# are unchanged.
_DUE_DEMAND_ORDER = """CASE
                  WHEN a.last_try IS NOT NULL AND l.last_ok IS NULL THEN 2
                  WHEN d.metro_rank IS NOT NULL THEN 0
                  ELSE 1
                END,
                CASE WHEN a.last_try IS NULL THEN 0 ELSE 1 END,
                d.metro_rank ASC NULLS LAST,
                a.last_try ASC NULLS FIRST,
                c.church_id"""
_DUE_LEGACY_ORDER = "a.last_try ASC NULLS FIRST, c.church_id"


def _due_fetch_sql(
    *,
    fresh_days: int,
    backoff_hours: int,
    limit: int,
    by_demand: bool = True,
    claim: bool = True,
) -> tuple[str, tuple]:
    """Build the churches_due_for_fetch statement and its parameters.

    ``by_demand=False`` is the pre-#104 order; only the before/after coverage
    report (scripts/metro_coverage.py) asks for it.

    ``claim=True`` appends ``FOR NO KEY UPDATE OF c SKIP LOCKED``, so two fetch
    batches that overlap in time cannot select the same church (#113). The locks
    are held until the connection's transaction ends, which for a fetch batch is
    the one ``_run_stage`` commits after ``run_fetch_batch``; the ORDER BY, WHERE
    and LIMIT are unchanged, so the first batch still gets the highest-priority
    rows and the second gets the next ones. Only ``churches`` is locked, not the
    aggregate CTEs or ``demand_metro``, which are not lockable source rows.
    Read-only callers (the coverage report) pass ``claim=False``: Postgres
    rejects row locks inside a READ ONLY transaction, and a report must not
    compete with a running fetch for claims.

    ``NO KEY UPDATE``, not plain ``UPDATE``: the lock still excludes another
    fetch batch's claim (the two modes conflict with each other) but does not
    conflict with the ``FOR KEY SHARE`` lock a foreign-key check takes. Inserts
    that reference a claimed church -- a review, ``church_embeddings``,
    ``raw_crawl_artifacts`` from another connection, verified facts, programs --
    therefore proceed instead of blocking for the whole batch. Plain
    ``FOR UPDATE`` blocks those FK inserts for minutes, which is why this uses
    the weaker mode.

    An ``UPDATE`` of a claimed ``churches`` row takes ``FOR NO KEY UPDATE``
    itself and would wait for the whole batch. Those writers no longer wait
    unbounded (backend/db/lock_retry.py): extract and tag claim their rows
    with ``SKIP LOCKED`` first and defer a church a fetch batch holds;
    ``write_extraction``, ``mark_church_extract_error``, enrichment and the
    publisher run under a transaction-local ``lock_timeout`` with a bounded
    retry and then fail loudly. One limit remains: a batch can be re-claimed in a narrow
    race: if batch A commits between batch B's statement snapshot and B's lock
    attempt, B's CTEs still compute from the pre-commit artifacts, so the church
    still looks due and is now unlocked; B selects it again. That window is
    milliseconds, a later batch's failure backoff bounds the repeated work, and
    closing it would need a claim table or a stricter isolation level.
    """
    params: list[Any] = [str(fresh_days), str(backoff_hours), limit]
    demand_cte = ""
    demand_join = ""
    order_by = _DUE_LEGACY_ORDER
    metro_rank = "NULL::int"
    if by_demand:
        demand_cte = _DUE_DEMAND_CTE
        demand_join = _DUE_DEMAND_JOIN
        order_by = _DUE_DEMAND_ORDER
        metro_rank = "d.metro_rank"
        params.insert(0, priority_json())
    claim_sql = "\n             FOR NO KEY UPDATE OF c SKIP LOCKED" if claim else ""
    sql = (
        _DUE_LATEST_CTES
        + demand_cte
        + f"""
            SELECT c.church_id, c.website, {metro_rank} AS metro_rank
              FROM churches c
              LEFT JOIN latest_ok      l ON l.church_id = c.church_id
              LEFT JOIN latest_attempt a ON a.church_id = c.church_id"""
        + demand_join
        + """
             WHERE c.website IS NOT NULL AND c.website <> ''
               AND (l.last_ok IS NULL OR l.last_ok < NOW() - (%s || ' days')::interval)
               AND (a.last_try IS NULL OR a.last_try < NOW() - (%s || ' hours')::interval)
             ORDER BY """
        + order_by
        + """
             LIMIT %s
        """
        + claim_sql
    )
    return sql, tuple(params)


class CrawlRepository:
    """SQL surface for the R2-backed crawl pipeline.

    Three stages share one repository:
      fetch   reads churches needing a crawl, writes raw_crawl_artifacts rows
      extract reads pending artifacts, writes back extract_status + churches.*
      tag     reads churches.extracted_tags, writes deterministic tags

    All methods take an AsyncConnection so callers can compose them inside
    a single transaction when desired.
    """

    def __init__(self, con: AsyncConnection):
        self.con = con

    # ----- crawl_runs ------------------------------------------------------

    async def start_run(self, stage: str, batch_size: int, triggered_by: str) -> int:
        sql = """
            INSERT INTO crawl_runs (stage, batch_size, triggered_by)
            VALUES (%s, %s, %s)
            RETURNING id
        """
        async with self.con.cursor() as cur:
            await cur.execute(sql, (stage, batch_size, triggered_by))
            row = await cur.fetchone()
        return row[0]

    async def finish_run(
        self,
        run_id: int,
        *,
        status: str,
        rows_processed: int,
        rows_ok: int,
        rows_error: int,
        error: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        # metadata holds counts only (e.g. the fetch stage's batch_total and
        # priority_metro_count); no church_id, URL or other per-row detail. It
        # merges into whatever the run already has instead of replacing it.
        sql = """
            UPDATE crawl_runs
               SET finished_at    = NOW(),
                   status         = %s,
                   rows_processed = %s,
                   rows_ok        = %s,
                   rows_error     = %s,
                   error          = %s,
                   metadata       = COALESCE(metadata, '{}'::jsonb) || %s::jsonb
             WHERE id = %s
        """
        async with self.con.cursor() as cur:
            await cur.execute(
                sql,
                (
                    status,
                    rows_processed,
                    rows_ok,
                    rows_error,
                    error,
                    json.dumps(dict(metadata or {}), sort_keys=True),
                    run_id,
                ),
            )

    async def recent_runs(self, limit: int = 20) -> list[dict]:
        sql = """
            SELECT id, stage, started_at, finished_at, status,
                   batch_size, rows_processed, rows_ok, rows_error,
                   triggered_by, error, metadata
              FROM crawl_runs
             ORDER BY started_at DESC
             LIMIT %s
        """
        async with self.con.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (limit,))
            return await cur.fetchall()

    # ----- robots_cache ----------------------------------------------------

    async def get_robots(self, host: str) -> dict | None:
        sql = """
            SELECT host, body, fetched_at, expires_at
              FROM robots_cache
             WHERE host = %s AND expires_at > NOW()
        """
        async with self.con.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (host,))
            return await cur.fetchone()

    async def upsert_robots(self, host: str, body: str, ttl_seconds: int) -> None:
        sql = """
            INSERT INTO robots_cache (host, body, fetched_at, expires_at)
            VALUES (%s, %s, NOW(), NOW() + (%s || ' seconds')::interval)
            ON CONFLICT (host) DO UPDATE SET
                body       = EXCLUDED.body,
                fetched_at = EXCLUDED.fetched_at,
                expires_at = EXCLUDED.expires_at
        """
        async with self.con.cursor() as cur:
            await cur.execute(sql, (host, body, str(ttl_seconds)))

    # ----- fetch stage -----------------------------------------------------

    async def churches_due_for_fetch(
        self,
        limit: int,
        fresh_days: int,
        *,
        failure_backoff_hours: int = 48,
        by_demand: bool = True,
        claim: bool = True,
    ) -> list[dict]:
        # The SQL and its two eligibility rules (30-day freshness, 48-hour
        # failure backoff) live here; the ranked seed and the shared
        # city/state normalisation live in backend/demand_priority.py.
        # `by_demand=False` is the pre-#104 order, used only by the
        # before/after coverage report (scripts/metro_coverage.py), which also
        # passes `claim=False` because it reads in a READ ONLY transaction.
        # `claim=True` is the concurrent-batch guard (#113): FOR NO KEY UPDATE
        # keeps the selected churches row-locked until this connection's
        # transaction ends, without blocking the FOR KEY SHARE lock an FK-checked
        # insert (review, artifact, embedding, fact, program) takes on them.
        sql, params = _due_fetch_sql(
            fresh_days=fresh_days,
            backoff_hours=failure_backoff_hours,
            limit=limit,
            by_demand=by_demand,
            claim=claim,
        )
        async with self.con.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params)
            return await cur.fetchall()

    async def insert_artifact(
        self,
        *,
        church_id: int,
        url: str,
        kind: str,
        http_status: int,
        fetch_error: str | None,
        robots_allowed: bool,
        content_hash: str | None,
        r2_key: str | None,
        bytes_raw: int | None,
        bytes_text: int | None,
        crawl_run_id: int | None,
    ) -> int | None:
        # Deduplicate content, but record that an unchanged page was checked
        # again. Leaving fetched_at untouched keeps the same old homepage at
        # the front of churches_due_for_fetch forever, starving other sites.
        # Preserve the archived source and extraction state: an unchanged
        # fetch must not silently enroll another paid extraction.
        sql = """
            INSERT INTO raw_crawl_artifacts (
                church_id, url, kind, http_status, fetch_error,
                robots_allowed, content_hash, r2_key, bytes_raw, bytes_text,
                crawl_run_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (church_id, url, content_hash) DO UPDATE
                SET fetched_at = EXCLUDED.fetched_at
            RETURNING id
        """
        async with self.con.cursor() as cur:
            await cur.execute(
                sql,
                (
                    church_id, url, kind, http_status, fetch_error,
                    robots_allowed, content_hash, r2_key, bytes_raw, bytes_text,
                    crawl_run_id,
                ),
            )
            row = await cur.fetchone()
        return row[0] if row else None

    # ----- extract stage ---------------------------------------------------

    async def pending_extract_targets(self, limit: int) -> list[dict]:
        # Group pending artifacts by church so a single LLM call covers all
        # pages for that church. Returns one row per church with a list of
        # artifact ids and their R2 keys + kinds.
        sql = """
            SELECT
                a.church_id,
                ARRAY_AGG(a.id ORDER BY
                    CASE a.kind
                        WHEN 'homepage'   THEN 0
                        WHEN 'about'      THEN 1
                        WHEN 'beliefs'    THEN 2
                        WHEN 'ministries' THEN 3
                        WHEN 'services'   THEN 4
                        ELSE 5
                    END
                ) AS artifact_ids,
                ARRAY_AGG(a.r2_key ORDER BY
                    CASE a.kind
                        WHEN 'homepage'   THEN 0
                        WHEN 'about'      THEN 1
                        WHEN 'beliefs'    THEN 2
                        WHEN 'ministries' THEN 3
                        WHEN 'services'   THEN 4
                        ELSE 5
                    END
                ) AS r2_keys,
                ARRAY_AGG(a.kind ORDER BY
                    CASE a.kind
                        WHEN 'homepage'   THEN 0
                        WHEN 'about'      THEN 1
                        WHEN 'beliefs'    THEN 2
                        WHEN 'ministries' THEN 3
                        WHEN 'services'   THEN 4
                        ELSE 5
                    END
                ) AS kinds
              FROM raw_crawl_artifacts a
             WHERE a.extract_status = 'pending'
               AND a.http_status = 200
               AND a.r2_key IS NOT NULL
               AND a.kind = ANY(%s)
             GROUP BY a.church_id
             ORDER BY MIN(a.fetched_at) ASC
             LIMIT %s
        """
        async with self.con.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (WEBSITE_V3_KINDS, limit))
            return await cur.fetchall()

    async def mark_artifacts_status(
        self,
        artifact_ids: list[int],
        *,
        status: str,
        error_detail: str | None = None,
    ) -> None:
        if not artifact_ids:
            return
        sql = """
            UPDATE raw_crawl_artifacts
               SET extract_status       = %s,
                   extract_error_detail = %s,
                   extracted_at         = NOW()
             WHERE id = ANY(%s)
        """
        async with self.con.cursor() as cur:
            await cur.execute(sql, (status, error_detail, artifact_ids))

    async def write_extraction(
        self,
        church_id: int,
        *,
        website_summary: str | None,
        extracted_tags: dict,
        extracted_denomination: str | None,
        prompt_version: str,
        model: str,
        confidence: dict,
        source_snippets: dict,
    ) -> None:
        sql = """
            UPDATE churches
               SET website_summary           = %s,
                   extracted_tags            = %s::jsonb,
                   extracted_at              = NOW(),
                   extracted_prompt_version  = %s,
                   extracted_model           = %s,
                   extracted_status          = 'ok',
                   extracted_confidence      = %s::jsonb,
                   extracted_source_snippets = %s::jsonb,
                   -- The model's latest reading of the website, never the
                   -- directory's denomination (scope and labels rely on it).
                   extracted_denomination    = %s
             WHERE church_id = %s
        """
        params = (
            website_summary,
            json.dumps(extracted_tags, ensure_ascii=False),
            prompt_version,
            model,
            json.dumps(confidence, ensure_ascii=False),
            json.dumps(source_snippets, ensure_ascii=False),
            extracted_denomination,
            church_id,
        )

        async def write() -> None:
            async with self.con.cursor() as cur:
                await cur.execute(sql, params)

        # Bounded wait if a fetch batch holds the row (#113); run_extract_batch
        # claims the church first, so this only matters for other callers.
        await with_lock_retry(self.con, write, what=f"write_extraction church={church_id}")

    async def count_stale_extractions(self, prompt_version: str, model: str) -> dict:
        """Churches whose extraction predates the current prompt or model.

        Two numbers, because they answer different questions:

        `total` is the size of the whole backfill. It only falls as churches
        are actually re-extracted — re-queueing does not change it, because
        `churches.extracted_prompt_version` keeps its old value right up
        until the extract stage overwrites it.

        `awaiting_queue` is what the re-queue can actually act on right now:
        stale, not already queued, and holding at least one usable 'ok'
        artifact to put back. Pending/ok must use the same HTTP/R2 eligibility
        as pending_extract_targets: failed fetches also default to 'pending',
        but cannot be extracted and must not block successful archived pages.
        That last condition matters — a church can be stale with
        nothing re-queueable (artifacts all errored, or never written), and
        counting those would leave `awaiting_queue` permanently above zero
        while the re-queue reports nothing done. The runbook says "repeat
        until it reaches zero", so it has to be able to reach zero.
        """
        sql = """
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (
                    WHERE NOT EXISTS (
                        SELECT 1 FROM raw_crawl_artifacts a
                         WHERE a.church_id = c.church_id
                           AND a.extract_status = 'pending'
                           AND a.http_status = 200 AND a.r2_key IS NOT NULL
                           AND a.kind = ANY(%(kinds)s)
                    )
                    AND EXISTS (
                        SELECT 1 FROM raw_crawl_artifacts a
                         WHERE a.church_id = c.church_id
                           AND a.extract_status = 'ok'
                           AND a.http_status = 200 AND a.r2_key IS NOT NULL
                           AND a.kind = ANY(%(kinds)s)
                    )
                ) AS awaiting_queue
              FROM churches c
             WHERE extracted_at IS NOT NULL
               AND (extracted_prompt_version IS DISTINCT FROM %(version)s
                    OR extracted_model IS DISTINCT FROM %(model)s)
        """
        async with self.con.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, {"version": prompt_version, "model": model, "kinds": WEBSITE_V3_KINDS})
            return await cur.fetchone()

    async def requeue_stale_extractions(
        self, prompt_version: str, model: str, *, limit: int
    ) -> list[int]:
        """Flip already-extracted artifacts back to 'pending' for re-extraction.

        The extract stage picks work up by `extract_status = 'pending'` and
        knows nothing about prompt versions, so re-extracting after a prompt
        or model change means putting artifacts back in that queue. Doing it
        this way rather than with a bespoke script means the backfill inherits
        everything the normal pipeline already has: batch limits, crawl_runs
        bookkeeping, error handling, and the GitHub Actions schedule that
        paces it.

        Only usable artifacts currently 'ok' are touched (HTTP 200 with an
        R2 key, matching pending_extract_targets):
          - 'pending' is already queued, and re-queueing would be a no-op
          - 'error' and 'skipped' failed for a reason that a new prompt won't
            fix; re-queueing them just spends the same money to fail again

        `limit` bounds the number of *churches*, so this can be run in small
        passes and watched, rather than dumping the whole corpus into the
        queue at once. Returns the affected church ids.

        Churches that already have a queued artifact are skipped, so calling
        this repeatedly walks forward through the corpus. Without that, every
        pass would re-target the same lowest church_ids — a church stays
        "stale" until the extract stage actually rewrites its row, which is
        long after it was queued — and the backfill would never advance past
        its first batch.

        Churches with nothing re-queueable are skipped for the same reason.
        A stale church whose artifacts all errored (or were never written)
        would otherwise consume a `limit` slot, update no rows, and — never
        gaining a 'pending' artifact — sit at the head of the queue on every
        subsequent pass, blocking the backfill permanently.

        NOTE: no crawl_runs row — that table's CHECK constraint only allows
        the three pipeline stages, and this is a queue manipulation, not a
        stage.
        """
        sql = """
            WITH stale AS (
                SELECT church_id
                  FROM churches c
                 WHERE extracted_at IS NOT NULL
                   AND (extracted_prompt_version IS DISTINCT FROM %(version)s
                        OR extracted_model IS DISTINCT FROM %(model)s)
                   AND NOT EXISTS (
                        SELECT 1 FROM raw_crawl_artifacts a
                         WHERE a.church_id = c.church_id
                           AND a.extract_status = 'pending'
                           AND a.http_status = 200 AND a.r2_key IS NOT NULL
                           AND a.kind = ANY(%(kinds)s)
                   )
                   AND EXISTS (
                        SELECT 1 FROM raw_crawl_artifacts a
                         WHERE a.church_id = c.church_id
                           AND a.extract_status = 'ok'
                           AND a.http_status = 200 AND a.r2_key IS NOT NULL
                           AND a.kind = ANY(%(kinds)s)
                   )
                 ORDER BY church_id
                 LIMIT %(limit)s
            )
            UPDATE raw_crawl_artifacts a
               SET extract_status       = 'pending',
                   extract_error_detail = NULL
              FROM stale s
             WHERE a.church_id = s.church_id
               AND a.extract_status = 'ok'
               AND a.http_status = 200 AND a.r2_key IS NOT NULL
               AND a.kind = ANY(%(kinds)s)
            RETURNING a.church_id
        """
        async with self.con.cursor() as cur:
            await cur.execute(sql, {"version": prompt_version, "model": model, "limit": limit,
                                    "kinds": WEBSITE_V3_KINDS})
            return [r[0] for r in await cur.fetchall()]

    async def mark_church_extract_error(self, church_id: int, status: str) -> None:
        sql = """
            UPDATE churches
               SET extracted_status = %s,
                   extracted_at     = NOW()
             WHERE church_id = %s
        """

        async def write() -> None:
            async with self.con.cursor() as cur:
                await cur.execute(sql, (status, church_id))

        await with_lock_retry(
            self.con, write, what=f"mark_church_extract_error church={church_id}"
        )

    async def claim_church_for_write(self, church_id: int) -> bool:
        """Row-lock a church for this transaction unless a fetch batch holds it.

        ``SKIP LOCKED``: False means another transaction (usually a fetch batch,
        which keeps its claim through minutes of network I/O) holds the row, and
        nothing was locked. True means the lock is held until this transaction
        ends, so this stage's later UPDATEs of the row cannot wait (#113).
        """
        return await claim_church(self.con, church_id)


# Pages the programs stage reads, in the order the model sees them: the kids,
# youth and childcare pages first, then the website_v3 pages that often hold
# the same links (a top-of-nav /kids link can be taken as "ministries").
PROGRAM_KINDS = ["kids", "youth", "childcare", "ministries", "homepage", "services", "contact"]


# A website as a comparable key: lower case, no scheme, no leading "www.", no
# fragment, no trailing "/" or "?". The path and query stay, so two pages on a
# shared host (sites.google.com/view/a, umc.org/...?id=1) are different sites.
# NULL for an empty website.
_SITE_SQL = (
    "NULLIF(RTRIM(REGEXP_REPLACE(REGEXP_REPLACE(REGEXP_REPLACE(LOWER(BTRIM({col})),"
    " '^[a-z]+://', ''), '^www\\.', ''), '#.*$', ''), '/?'), '')"
)


class ProgramRepository:
    """SQL for backend/scrapers_v2/programs.py. Reads raw_crawl_artifacts but
    never writes it: the website_v3 queue (extract_status) is not this stage's."""

    def __init__(self, con: AsyncConnection):
        self.con = con

    async def due_for_program_extraction(
        self, limit: int, *, church_ids: list[int] | None = None, sample_seed: str | None = None,
    ) -> list[dict]:
        """Visible churches whose current archived page set differs from the set
        the last program extraction read (or that were never extracted).

        `church_ids` selects exactly those visible churches with archived pages,
        whether due or not, so a fixed rule can re-read rows already written.
        `sample_seed` orders the due churches by md5(id || seed): a reproducible
        random sample of the due set, where the default order (never tried
        first, then by id) follows how the import numbered churches.

        The current set comes from the church's latest successful homepage crawl:
        every PROGRAM_KINDS URL attempted within a day of it, each at its latest
        archived (HTTP 200, R2 key) version. A page whose re-fetch failed keeps
        its last archived version; a page no longer linked drops out. An
        unchanged re-fetch only refreshes fetched_at on the same artifact id, so
        it does not change the set.
        """
        sql = f"""
            WITH anchor AS (
                SELECT church_id, MAX(fetched_at) AS at
                  FROM raw_crawl_artifacts
                 WHERE kind = 'homepage' AND http_status = 200 AND r2_key IS NOT NULL
                       {"AND church_id = ANY(%(ids)s)" if church_ids is not None else ""}
                 GROUP BY church_id
            ),
            current_urls AS (
                SELECT DISTINCT a.church_id, a.url
                  FROM raw_crawl_artifacts a
                  JOIN anchor n ON n.church_id = a.church_id
                 WHERE a.kind = ANY(%(kinds)s) AND a.fetched_at >= n.at - INTERVAL '1 day'
            ),
            inputs AS (
                SELECT DISTINCT ON (a.church_id, a.url)
                       a.church_id, a.id, a.kind, a.url, a.r2_key, a.content_hash, a.fetched_at
                  FROM raw_crawl_artifacts a
                  JOIN current_urls u ON u.church_id = a.church_id AND u.url = a.url
                 WHERE a.http_status = 200 AND a.r2_key IS NOT NULL AND a.kind = ANY(%(kinds)s)
                 ORDER BY a.church_id, a.url, a.fetched_at DESC, a.id DESC
            ),
            grouped AS (
                SELECT church_id,
                       ARRAY_AGG(id ORDER BY id) AS input_ids,
                       ARRAY_AGG(id ORDER BY array_position(%(kinds)s::text[], kind), id) AS artifact_ids,
                       ARRAY_AGG(kind ORDER BY array_position(%(kinds)s::text[], kind), id) AS kinds,
                       ARRAY_AGG(url ORDER BY array_position(%(kinds)s::text[], kind), id) AS urls,
                       ARRAY_AGG(r2_key ORDER BY array_position(%(kinds)s::text[], kind), id) AS r2_keys,
                       ARRAY_AGG(content_hash ORDER BY array_position(%(kinds)s::text[], kind), id)
                           AS content_hashes,
                       ARRAY_AGG(fetched_at ORDER BY array_position(%(kinds)s::text[], kind), id)
                           AS fetched_ats
                  FROM inputs
                 GROUP BY church_id
            )
            SELECT g.church_id, g.artifact_ids, g.kinds, g.urls, g.r2_keys, g.content_hashes,
                   g.fetched_ats, c.name, c.city, c.state, c.address, c.website,
                   {_SITE_SQL.format(col="c.website")} AS site_key
              FROM grouped g
              JOIN churches c ON c.church_id = g.church_id
              LEFT JOIN church_program_extractions e ON e.church_id = g.church_id
             WHERE {VISIBLE}
               {"" if church_ids is not None else
                "AND (e.church_id IS NULL OR e.input_artifact_ids IS DISTINCT FROM g.input_ids)"}
             ORDER BY {"MD5(g.church_id::text || %(seed)s)" if sample_seed is not None else
                       "e.extracted_at ASC NULLS FIRST, g.church_id"}
             LIMIT %(limit)s
        """
        params = {"kinds": PROGRAM_KINDS, "limit": limit, "ids": church_ids, "seed": sample_seed}
        async with self.con.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params)
            rows = await cur.fetchall()
            # How many church records (any scope) list each due row's website: a
            # site shared by many (jw.org, lds.org) is a denomination's, not this
            # congregation's. One scan of churches, apart from the query above:
            # joined, its row estimate made Postgres re-run the regexes per pair.
            keys = sorted({r["site_key"] for r in rows if r["site_key"]})
            shared: dict[str, int] = {}
            if keys:
                await cur.execute(
                    f"""
                    SELECT site, COUNT(*) AS n
                      FROM (SELECT {_SITE_SQL.format(col="website")} AS site FROM churches) s
                     WHERE site = ANY(%s)
                     GROUP BY site
                    """,
                    (keys,),
                )
                shared = {r["site"]: r["n"] for r in await cur.fetchall()}
            for r in rows:
                key = r.pop("site_key")
                r["site_shared_by"] = shared.get(key, 0) if key else 0
            return rows

    async def record_program_extraction(
        self,
        church_id: int,
        input_artifact_ids: list[int],
        *,
        status: str,
        programs: list[dict] | None,
        pages_read: int,
        dropped: dict,
        extractor_version: str,
        model: str | None,
        error_detail: str | None = None,
    ) -> None:
        """Replace the church's programs with `programs`, or keep them when it is
        None (a failed answer is not evidence that they are gone), and record
        which pages were read so the church is not due again until they change."""
        async with self.con.cursor() as cur:
            if programs is not None:
                await cur.execute("DELETE FROM church_programs WHERE church_id = %s", (church_id,))
                for p in programs:
                    await cur.execute(
                        """
                        INSERT INTO church_programs (
                            church_id, program_type, age_bands, name_stated, ages_stated,
                            schedule_stated, campus_stated, excerpt, excerpt_start, excerpt_end,
                            source_url, artifact_id, r2_key, content_hash, raw_sha256,
                            text_sha256, page_fetched_at, extractor_version, model
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                                %s, %s, %s, %s)
                        RETURNING id
                        """,
                        (church_id, p["program_type"], p["age_bands"], p["name_stated"],
                         p["ages_stated"], p["schedule_stated"], p["campus_stated"], p["excerpt"],
                         p["excerpt_start"], p["excerpt_end"], p["source_url"], p["artifact_id"],
                         p["r2_key"], p["content_hash"], p["raw_sha256"], p["text_sha256"],
                         p["page_fetched_at"], extractor_version, model),
                    )
            await cur.execute(
                """
                INSERT INTO church_program_extractions (
                    church_id, input_artifact_ids, status, error_detail, pages_read,
                    programs_kept, programs_dropped, extractor_version, model, extracted_at
                )
                VALUES (%s, %s, %s, %s, %s,
                        (SELECT COUNT(*) FROM church_programs WHERE church_id = %s),
                        %s::jsonb, %s, %s, NOW())
                ON CONFLICT (church_id) DO UPDATE SET
                    input_artifact_ids = EXCLUDED.input_artifact_ids,
                    status             = EXCLUDED.status,
                    error_detail       = EXCLUDED.error_detail,
                    pages_read         = EXCLUDED.pages_read,
                    programs_kept      = EXCLUDED.programs_kept,
                    programs_dropped   = EXCLUDED.programs_dropped,
                    extractor_version  = EXCLUDED.extractor_version,
                    model              = EXCLUDED.model,
                    extracted_at       = EXCLUDED.extracted_at
                RETURNING church_id
                """,
                (church_id, sorted(input_artifact_ids), status, error_detail, pages_read, church_id,
                 json.dumps(dropped), extractor_version, model),
            )

    async def count_programs(self, church_ids: list[int]) -> int:
        async with self.con.cursor() as cur:
            await cur.execute("SELECT COUNT(*) FROM church_programs WHERE church_id = ANY(%s)",
                              (church_ids,))
            return (await cur.fetchone())[0]


class StatsRepository:
    """Aggregate counts for the public /api/stats endpoint.

    Deliberately aggregate-only: no per-church detail, so it needs no token
    the way /api/admin/crawl/status does. Every query here is a full scan of
    a 134k-row table or a small scan of crawl_runs — cheap, but not free,
    which is why the router caches the result rather than the queries being
    optimized into unreadability.
    """

    def __init__(self, con: AsyncConnection):
        self.con = con

    async def church_counts(self) -> dict:
        """One pass over churches for every headline count.

        The unprefixed counts cover the whole table, the denominator the crawl
        metrics share. `visible_*` counts only rows public reads can return
        (`VISIBLE`), so a visitor-facing total never includes hidden places.
        """
        sql = f"""
            SELECT
                COUNT(*)                                            AS total,
                COUNT(*) FILTER (
                    WHERE website IS NOT NULL AND website <> ''
                )                                                   AS with_website,
                COUNT(*) FILTER (WHERE extracted_at IS NOT NULL)    AS extracted,
                COUNT(*) FILTER (
                    WHERE website_summary IS NOT NULL AND website_summary <> ''
                )                                                   AS with_summary,
                COUNT(*) FILTER (WHERE google_enriched_at IS NOT NULL) AS enriched,
                COUNT(*) FILTER (WHERE {VISIBLE})                   AS visible_total,
                COUNT(*) FILTER (
                    WHERE {VISIBLE} AND c.website IS NOT NULL AND c.website <> ''
                )                                                   AS visible_with_website,
                COUNT(*) FILTER (
                    WHERE {VISIBLE}
                      AND c.website_summary IS NOT NULL AND c.website_summary <> ''
                )                                                   AS visible_with_summary
              FROM churches c
        """
        async with self.con.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql)
            return await cur.fetchone()

    async def extraction_by_prompt_version(self) -> list[dict]:
        """Extraction counts per (prompt version, model), largest first.

        This is what sizes a re-extraction backfill: the extract stage
        selects on artifact status, not prompt version, so churches keep
        whatever version *and model* they were last extracted under.

        The model has to be in the grouping. `CrawlRepository`'s staleness
        predicate treats a model change exactly like a prompt change, so
        grouping on version alone made this endpoint report churches as
        current that the re-queue would immediately pick up — two numbers
        for the same question, disagreeing.
        """
        sql = """
            SELECT COALESCE(extracted_prompt_version, 'unknown') AS version,
                   COALESCE(extracted_model, 'unknown')          AS model,
                   COUNT(*)                                      AS count
              FROM churches
             WHERE extracted_at IS NOT NULL
             GROUP BY 1, 2
             ORDER BY count DESC, version, model
        """
        async with self.con.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql)
            return await cur.fetchall()

    async def extraction_status_breakdown(self) -> list[dict]:
        """Why extraction attempts ended, bucketed, largest first.

        `churches.extracted_at` is set by success *and* failure, so the
        headline "extracted" count has always included churches where nothing
        was extracted. This is the column that says which — and it was written
        by every run since Phase B without anything ever reading it, which is
        how a 55%-failure backfill batch (run 577, 2026-07-27) could only be
        diagnosed from Render logs.

        Bucketed in SQL rather than returned raw for two reasons. The status
        strings carry exception text (`transient:unexpected:...`), so raw
        values are both unbounded in cardinality and the wrong thing to put on
        an unauthenticated endpoint. And the buckets are the actual decision:
        `no_html` means re-fetch, `no_text` and `error` mean give up,
        `transient` means it retries itself.
        """
        sql = """
            SELECT
                CASE
                    WHEN extracted_status IS NULL          THEN 'unknown'
                    WHEN extracted_status = 'ok'           THEN 'ok'
                    WHEN extracted_status LIKE 'no-html%'  THEN 'no_html'
                    WHEN extracted_status LIKE 'no-text%'  THEN 'no_text'
                    WHEN extracted_status LIKE 'error:%'   THEN 'error'
                    WHEN extracted_status LIKE 'transient:%' THEN 'transient'
                    ELSE 'other'
                END      AS status,
                COUNT(*) AS count
              FROM churches
             WHERE extracted_at IS NOT NULL
             GROUP BY 1
             ORDER BY count DESC, status
        """
        async with self.con.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql)
            return await cur.fetchall()

    async def crawl_health(self, window_days: int = 7) -> dict:
        """Last successful run per stage, plus recent run outcomes.

        The "last successful run" half is the outage detector: the pipeline
        going quiet looks exactly like success from the outside, which is
        how the 2026-07-08 auto-disable went unnoticed for 8 days.

        Two timestamps, not one, because `status='ok'` means "zero rows
        failed" — a much stricter thing than "the stage ran". Any batch with
        a single bad row is 'partial', so during a backfill with a real error
        rate the strict timestamp freezes while the pipeline works normally,
        and every stage eventually reports stale. Measured on the live
        endpoint 2026-07-27: extract's last 'ok' was 21h old and climbing
        toward its 24h budget purely because the re-extraction batches had
        errors in them.

        So `last_progress` — a run that finished and got at least one row
        through — is what staleness is measured against. `rows_ok > 0`
        matters: a batch where everything failed is not evidence of a working
        pipeline. `last_success` stays strict and is reported alongside, since
        "last completely clean run" is a real thing to want to know.
        """
        last_sql = """
            SELECT stage,
                   MAX(finished_at) FILTER (WHERE status = 'ok') AS last_success,
                   MAX(finished_at) FILTER (
                       WHERE status IN ('ok', 'partial') AND rows_ok > 0
                   )                                             AS last_progress
              FROM crawl_runs
             WHERE status IN ('ok', 'partial')
             GROUP BY stage
        """
        window_sql = """
            SELECT status, COUNT(*) AS count
              FROM crawl_runs
             WHERE started_at >= NOW() - make_interval(days => %s)
             GROUP BY status
        """
        async with self.con.cursor(row_factory=dict_row) as cur:
            await cur.execute(last_sql)
            last = await cur.fetchall()
            await cur.execute(window_sql, (window_days,))
            window = await cur.fetchall()
        return {"last_success": last, "window": window, "window_days": window_days}


# ----- After-visit check-ins (migration 0012) -------------------------------

# The facts a visitor can confirm, each as the profile lists it now. A fact
# that is not listed is not asked about. Kids: the verified kids_program, else
# the children's programs the church's own site states (church_programs).
CHECKIN_FACTS = ("service_time", "address", "kids_program", "language")

_CHECKIN_CLAIMS_SQL = f"""
    SELECT
        NULLIF(BTRIM(c.service_times), '') AS service_time,
        -- A street address only: a city alone is not a place to meet.
        CASE WHEN BTRIM(COALESCE(c.address, '')) <> '' THEN
            CONCAT_WS(', ', BTRIM(c.address), NULLIF(BTRIM(c.city), ''), NULLIF(BTRIM(c.state), ''))
        END AS address,
        COALESCE(
            NULLIF(BTRIM(c.kids_program), ''),
            (SELECT string_agg(DISTINCT COALESCE(NULLIF(BTRIM(p.name_stated), ''),
                                                 REPLACE(p.program_type, '_', ' ')), '; ')
               FROM church_programs p
              WHERE p.church_id = c.church_id
                AND (p.age_bands && ARRAY['preschool', 'children']
                     OR p.program_type = 'during_service'))
        ) AS kids_program,
        NULLIF(REPLACE(BTRIM(c.service_languages), ';', ', '), '') AS language
      FROM churches c
     WHERE c.church_id = %s AND {VISIBLE}
"""


class VisitCheckinRepository:
    def __init__(self, con: AsyncConnection):
        self.con = con

    async def claims(self, church_id: int) -> dict | None:
        """fact -> listed value (None when not listed); None for no visible church."""
        async with self.con.cursor(row_factory=dict_row) as cur:
            await cur.execute(_CHECKIN_CLAIMS_SQL, (church_id,))
            return await cur.fetchone()

    async def count_since(self, church_id: int, seconds: int) -> int:
        sql = """
            SELECT COUNT(*) FROM visit_checkins
             WHERE church_id = %s AND created_at > now() - make_interval(secs => %s)
        """
        async with self.con.cursor() as cur:
            await cur.execute(sql, (church_id, seconds))
            return (await cur.fetchone())[0]

    async def insert(self, church_id: int, answers: dict, claims: dict) -> int:
        """answers: fact -> bool for answered, listed facts only."""
        values = []
        for fact in CHECKIN_FACTS:
            ok = answers.get(fact)
            values += [ok, claims[fact] if ok is not None else None]
        sql = """
            INSERT INTO visit_checkins (
                church_id, service_time_ok, service_time_shown, address_ok, address_shown,
                kids_program_ok, kids_program_shown, language_ok, language_shown
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
        """
        async with self.con.cursor() as cur:
            await cur.execute(sql, (church_id, *values))
            return (await cur.fetchone())[0]

    async def summary(self, church_id: int, claims: dict) -> dict:
        """Per listed fact: visitors who said yes / no about exactly the value
        listed now, and when the last of them answered."""
        parts, params = [], []
        for fact in CHECKIN_FACTS:
            parts.append(f"""
                COUNT(*) FILTER (WHERE {fact}_ok AND {fact}_shown = %s)          AS {fact}_yes,
                COUNT(*) FILTER (WHERE NOT {fact}_ok AND {fact}_shown = %s)      AS {fact}_no,
                MAX(created_at) FILTER (WHERE {fact}_ok IS NOT NULL AND {fact}_shown = %s) AS {fact}_last""")
            params += [claims.get(fact)] * 3
        sql = f"SELECT {','.join(parts)} FROM visit_checkins WHERE church_id = %s"
        async with self.con.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (*params, church_id))
            row = await cur.fetchone()
        out = {}
        for fact in CHECKIN_FACTS:
            if claims.get(fact) is None:
                continue
            last = row[f"{fact}_last"]
            out[fact] = {
                "listed": claims[fact],
                "yes": row[f"{fact}_yes"],
                "no": row[f"{fact}_no"],
                "last_answered_at": last.isoformat() if last else None,
            }
        return out


# ----- Wrong-info reports (migration 0013) ----------------------------------

REPORT_FIELDS = ("service_time", "address", "phone", "website", "kids_program",
                 "language", "denomination", "listing", "other")
REPORT_REASONS = ("wrong", "out_of_date", "closed_or_moved", "not_a_church", "duplicate", "other")
REPORT_STATUSES = ("open", "resolved", "dismissed")


class ChurchReportRepository:
    def __init__(self, con: AsyncConnection):
        self.con = con

    async def church_visible(self, church_id: int) -> bool:
        sql = f"SELECT EXISTS (SELECT 1 FROM churches c WHERE c.church_id = %s AND {VISIBLE})"
        async with self.con.cursor() as cur:
            await cur.execute(sql, (church_id,))
            return (await cur.fetchone())[0]

    async def count_since(self, church_id: int, seconds: int) -> int:
        sql = """
            SELECT COUNT(*) FROM church_reports
             WHERE church_id = %s AND created_at > now() - make_interval(secs => %s)
        """
        async with self.con.cursor() as cur:
            await cur.execute(sql, (church_id, seconds))
            return (await cur.fetchone())[0]

    async def insert(self, church_id: int, field: str, reason: str, note: str | None) -> int:
        sql = """
            INSERT INTO church_reports (church_id, field, reason, note)
            VALUES (%s, %s, %s, %s)
            RETURNING id
        """
        async with self.con.cursor() as cur:
            await cur.execute(sql, (church_id, field, reason, note))
            return (await cur.fetchone())[0]

    async def list_by_status(self, status: str, limit: int, offset: int) -> list[dict]:
        """The review queue, oldest first, with the church name and place so a
        reviewer can find the profile without another lookup."""
        sql = """
            SELECT r.id, r.church_id, c.name AS church_name, c.city, c.state,
                   r.field, r.reason, r.note, r.status, r.created_at,
                   r.resolution_note, r.closed_at
              FROM church_reports r
              JOIN churches c ON c.church_id = r.church_id
             WHERE r.status = %s
             ORDER BY r.created_at, r.id
             LIMIT %s OFFSET %s
        """
        async with self.con.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (status, limit, offset))
            return await cur.fetchall()

    async def count(self, status: str) -> int:
        async with self.con.cursor() as cur:
            await cur.execute("SELECT COUNT(*) FROM church_reports WHERE status = %s", (status,))
            return (await cur.fetchone())[0]

    async def close(self, report_id: int, status: str, resolution_note: str | None) -> dict | None:
        """Close one open report (migration 0014). Returns the closed row, or
        None when no open report has that id; `status_of` tells the caller
        whether it is missing or already closed. Only an open report changes,
        so a repeated or racing call never moves an earlier decision's time."""
        sql = """
            UPDATE church_reports
               SET status = %s, resolution_note = %s, closed_at = now()
             WHERE id = %s AND status = 'open'
         RETURNING id, church_id, field, reason, note, status, created_at,
                   resolution_note, closed_at
        """
        async with self.con.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (status, resolution_note, report_id))
            return await cur.fetchone()

    async def status_of(self, report_id: int) -> str | None:
        async with self.con.cursor() as cur:
            await cur.execute("SELECT status FROM church_reports WHERE id = %s", (report_id,))
            row = await cur.fetchone()
            return row[0] if row else None
