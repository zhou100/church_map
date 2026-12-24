"""Public church profiles and discovery backed by the async repository."""
from __future__ import annotations

import json
import re
from typing import Annotated
from urllib.parse import parse_qsl, urlsplit

from fastapi import APIRouter, HTTPException, Query, Response
from backend.db import pool
from backend.db.repository import (
    CITY_ORDERINGS,
    KID_BANDS,
    KIDS_OPTIONS,
    ChurchRepository,
    _normalize_extracted_tags,
)
from backend.scrapers_v2.prompts.website_v3 import THEOLOGICAL_STANCES, WORSHIP_STYLES
from backend.denomination_defaults import defaults_for
from backend.utils import compute_tags

router = APIRouter()

# Sorts served by ChurchRepository.list_scoped; the rest are CITY_ORDERINGS.
SCOPED_SORTS = ("nearest", "for_you")


MIN_VISITORS_FOR_AVERAGE = 3


_PROFILE_URL = re.compile(r"""https?://[^\s<>"']+""", re.IGNORECASE)


def _public_profile_data(value):
    """Keep provider request URLs out of public profile data."""
    if isinstance(value, str):
        def public_url(match):
            url = match.group()
            try:
                parsed = urlsplit(url)
                host = parsed.hostname or ""
                domains = ("googleapis.com", "google.com", "googleusercontent.com", "gstatic.com")
                if any(host == domain or host.endswith("." + domain) for domain in domains):
                    if any(name.lower() == "key" for name, _ in parse_qsl(parsed.query)):
                        return ""
            except ValueError:
                pass
            return url

        cleaned = _PROFILE_URL.sub(public_url, value)
        return cleaned or (None if value and cleaned != value else value)
    if isinstance(value, dict):
        return {key: _public_profile_data(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_public_profile_data(item) for item in value]
    return value


def _visitor_rating(row: dict) -> dict:
    count = row.get("review_count") or 0
    if count >= MIN_VISITORS_FOR_AVERAGE:
        return {"avg_rating": row.get("avg_rating"), "few_ratings": None}
    few = [r for r in (row.get("few_ratings") or []) if r is not None]
    return {"avg_rating": None, "few_ratings": few or None}


def _row_to_church(row: dict, *, include_dims: bool = False) -> dict:
    review_count = row.get("review_count") or 0
    dims = {
        "worship_energy": row.get("avg_worship_energy"),
        "community_warmth": row.get("avg_community_warmth"),
        "sermon_depth": row.get("avg_sermon_depth"),
        "childrens_programs": row.get("avg_childrens_programs"),
        "theological_openness": row.get("avg_theological_openness"),
        "facilities": row.get("avg_facilities"),
    }
    # A dimension needs three visitors who rated that dimension, not three
    # visitors overall: missing answers stay missing (#160).
    dims = {
        key: (round(value, 2) if value is not None
              and row.get(f"{key}_count", review_count) >= MIN_VISITORS_FOR_AVERAGE
              else None)
        for key, value in dims.items()
    }
    church = {
        "id": row["id"],
        "name": row["name"],
        "distance_miles": row.get("distance_miles"),
        # Scoped listings only: rows in the whole scope, repeated on each row.
        "total_count": row.get("total_count"),
        "address": row.get("address"),
        "city": row.get("city"),
        "state": row.get("state"),
        "denomination": row.get("denomination"),
        # The extractor's reading of the website: a website claim, never a
        # directory or verified fact (AGENTS evidence classes).
        "extracted_denomination": row.get("extracted_denomination"),
        "service_times": row.get("service_times"),
        "latitude": row.get("latitude"),
        "longitude": row.get("longitude"),
        # Signed-in visitor ratings (#160): an average only from three visitors;
        # below that each rating is shown instead (few_ratings, newest first).
        **_visitor_rating(row),
        "review_count": review_count,
        "website": row.get("website") or None,
        "phone": row.get("phone") or None,
        "language": row.get("language") or None,
        "cultural_background": row.get("cultural_background") or None,
        "tags": compute_tags(dims, review_count),
        "website_summary": row.get("website_summary") or None,
        "extracted_tags": _normalize_extracted_tags(row.get("extracted_tags")),
        # Verified facts (scripts/publish_verified.py): stated by the church's own
        # site, denomination or Facebook Page, and re-checked on that page.
        "kids_program": row.get("kids_program") or None,
        "facebook_url": row.get("facebook_url") or None,
        "service_languages": _split_languages(row.get("service_languages")),
        "display_tradition": row.get("display_tradition") or None,
        "scope_status": row.get("scope_status") or None,
        "readiness_status": row.get("readiness_status") or None,
        "verified_at": _iso(row.get("verified_at")),
        # Set by scoped listings: the church has a published (checked) service
        # time and address, the #155 tie-break inside a distance band.
        **({"visit_details": bool(row["visit_details"])}
           if row.get("visit_details") is not None else {}),
        # Source types of the published facts, for "Verified · source · date".
        "verified_source_types": list(row.get("verified_source_types") or [])
        if row.get("verified_at") is not None else [],
        # Programs stated on the church's archived pages (migration 0007). The
        # list carries type, bands and name; the detail adds the evidence.
        "kids_programs": row.get("kids_programs") or [],
    }
    if include_dims:
        church["dimensions"] = dims
    return church


def _split_languages(value: str | None) -> list[str]:
    return [lang.strip() for lang in (value or "").split(";") if lang.strip()]


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None


# Fields the search cards, language filter, and "for you" / starting-point
# ranking actually read. Long prose (theology, pull quotes, worship detail)
# stays on the detail endpoint. A church whose only extracted content is that
# prose still returns one short field so "website profile" does not flip off.
_LIST_SUMMARY_LIMIT = 200
_LIST_TAG_KEYS = (
    "service_languages",
    "vibe_tags",
    "worship_style",
    "programs",
    "theological_stance",
    "statement_of_faith",
)
# Browsers revalidate every time, so a visitor who just left a review sees it on
# the next list. Only Vercel's CDN keeps a copy, for 60 seconds. It has to be
# s-maxage: Vercel's rewrite cache ignored Vercel-CDN-Cache-Control on these
# proxied responses (always MISS) while /api/stats with s-maxage got HITs.
# No stale-while-revalidate, which browsers would also apply.
LIST_CACHE_CONTROL = "public, max-age=0, s-maxage=60"


def _set_search_scope_headers(response: Response, meta: dict) -> None:
    """Tell the list and map which circle produced this page.

    The body stays a plain list (older clients keep working); the scope is
    what the page needs to label the origin, draw the same circle, and
    explain an automatic widening, including on an empty page.
    """
    origin = meta.get("origin")
    response.headers["X-Search-Scope"] = "auto" if meta.get("auto") else "radius"
    response.headers["X-Search-Radius-Miles"] = (
        str(meta["radius_miles"]) if meta.get("radius_miles") is not None else "none"
    )
    response.headers["X-Search-Widened"] = "1" if meta.get("widened") else "0"
    if meta.get("default_radius_miles") is not None:
        response.headers["X-Search-Default-Radius-Miles"] = str(meta["default_radius_miles"])
    if meta.get("full_match_count") is not None:
        response.headers["X-Search-Full-Matches"] = str(meta["full_match_count"])
    if meta.get("min_full_matches") is not None:
        response.headers["X-Search-Min-Full-Matches"] = str(meta["min_full_matches"])
    if meta.get("unmapped_count") is not None:
        response.headers["X-Search-Unmapped-Count"] = str(meta["unmapped_count"])
    if origin:
        response.headers["X-Search-Origin-Lat"] = str(origin["lat"])
        response.headers["X-Search-Origin-Lon"] = str(origin["lon"])


def _tag_has_content(value) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple)):
        return len(value) > 0
    if isinstance(value, dict):
        return False
    return value not in (None, False)


def _truncate_text(value: str | None, limit: int = _LIST_SUMMARY_LIMIT) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) <= limit:
        return text
    cut = text[:limit].rstrip()
    space = cut.rfind(" ")
    if space >= limit // 2:
        trimmed = cut[:space].rstrip(" ,;:")
        cut = trimmed or cut
    return f"{cut}…"


def _list_extracted_tags(tags):
    normalized = _normalize_extracted_tags(tags)
    if not isinstance(normalized, dict):
        return normalized
    kept = {
        key: normalized[key]
        for key in _LIST_TAG_KEYS
        if _tag_has_content(normalized.get(key))
    }
    if kept:
        return kept
    for key, value in normalized.items():
        if not _tag_has_content(value):
            continue
        if isinstance(value, str):
            short = _truncate_text(value, 80)
            return {key: short} if short else None
        if isinstance(value, list):
            return {key: value}
        if not isinstance(value, dict):
            return {key: value}
    return None


def _row_to_list_church(row: dict) -> dict:
    church = _row_to_church(row)
    church["website_summary"] = _truncate_text(church.get("website_summary"))
    tags = _list_extracted_tags(church.get("extracted_tags"))
    # Cards and ranking only check that a statement of faith exists; the
    # bullets themselves are on the detail endpoint.
    if isinstance(tags, dict) and "statement_of_faith" in tags:
        tags["statement_of_faith"] = True
    church["extracted_tags"] = tags
    return church


def _fact_sources(rows: list[dict]) -> dict:
    """field -> {source_url, source_type, checked_at}, for "Checked <date>" links."""
    return {r["field"]: {"source_url": r["source_url"], "source_type": r["source_type"],
                         "checked_at": _iso(r["checked_at"])} for r in rows}


def _program(row: dict) -> dict:
    """A church_programs row as the detail page shows it: what the page states,
    the verbatim excerpt, the page and when it was fetched."""
    return {
        "program_type": row["program_type"],
        "age_bands": list(row["age_bands"] or []),
        "name_stated": row["name_stated"],
        "ages_stated": row["ages_stated"],
        "schedule_stated": row["schedule_stated"],
        "campus_stated": row["campus_stated"],
        "excerpt": row["excerpt"],
        "source_url": row["source_url"],
        "checked_at": _iso(row["page_fetched_at"]),
        "evidence_class": row["evidence_class"],
    }


def _row_to_prerender_church(row: dict) -> dict:
    """Public fields needed to build a useful static church profile."""
    return {
        "id": row["id"],
        "name": row["name"],
        "address": row.get("address"),
        "city": row.get("city"),
        "state": row.get("state"),
        "denomination": row.get("denomination"),
        "extracted_denomination": row.get("extracted_denomination"),
        "scope_status": row.get("scope_status") or None,
        "readiness_status": row.get("readiness_status") or None,
        "website": row.get("website") or None,
        "phone": row.get("phone") or None,
        "website_summary": row.get("website_summary") or None,
        "extracted_tags": _normalize_extracted_tags(row.get("extracted_tags")),
        "latitude": row.get("latitude"),
        "longitude": row.get("longitude"),
        # Static pages show address/website/denomination too: credit OSM (#133).
        "osm_sources": _osm_sources(row.get("osm_sources")),
    }


@router.get("/churches")
async def list_churches(
    name: str = "",
    city: str = "",
    state: str = "",
    zip_code: str = "",
    language: str = "",
    worship_style: str = "",
    stance: str = "",
    sort: str = "",
    lat: Annotated[float | None, Query(ge=-90, le=90)] = None,
    lon: Annotated[float | None, Query(ge=-180, le=180)] = None,
    radius_miles: Annotated[float | None, Query(ge=1, le=50)] = None,
    # The default local search: 15 miles around the city (or the visitor's
    # coordinates), widened once to 25 when fewer than five churches answer
    # every selected question. An explicit `radius_miles` is locked.
    auto_radius: bool = False,
    # The radius page one already chose, sent with later pages so facts
    # published between requests cannot move the circle. It does not lock
    # Automatic mode in the UI.
    auto_radius_miles: Annotated[float | None, Query(ge=1, le=50)] = None,
    prefer_language: Annotated[list[str], Query(max_length=10)] = [],
    prefer_worship: Annotated[list[str], Query(max_length=5)] = [],
    prefer_kids: bool = False,
    prefer_kids_need: Annotated[list[str], Query(max_length=3)] = [],
    prefer_kids_band: Annotated[list[str], Query(max_length=3)] = [],
    prefer_weekday_care: bool = False,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    response: Response = None,
):
    """Search churches by name or list them by location.

    `language` matches verified service languages or website extraction.
    `worship_style` and `stance` use extracted_tags. Name-based language
    heuristics do not satisfy a service-language filter.

    `worship_style` and `stance` are validated against the extraction
    schema. Silently returning zero results for a typo'd bucket would be
    indistinguishable from "no churches like that near you", which is a much
    worse answer than saying the filter was wrong.

    `sort` orders a city listing (`default` or `starting_point`; see
    `CITY_ORDERINGS`), or a city, radius or name scope by `nearest` or
    `for_you` (`ChurchRepository.list_scoped`), ranked before LIMIT so later
    pages continue one order. A city is measured from its approximate center,
    so every visitor's request for a city is the same URL (the list cache and
    the landing prefetch depend on that). `lat`/`lon` with `radius_miles` is
    the visitor's chosen circle. `prefer_*` only rank `for_you`; they never
    filter. `prefer_kids_need` (during_service, kids_ministry, youth_group)
    replaces `prefer_kids_band`, `prefer_weekday_care` and `prefer_kids`,
    which older pages still send and which map to the nearest new options.
    `auto_radius=1` is the default local search around the city center (or
    `lat`/`lon` when "Near me" supplied them): 15 miles, widened once to 25
    when fewer than five churches answer every selected question. Its
    effective circle is returned in `X-Search-*` headers. Churches in the
    searched city without coordinates stay in the list and count, ranked
    last inside their language/kids tier. Later pages send
    `auto_radius_miles` to keep the circle page one chose. Passing
    `radius_miles` instead locks that radius. A city with no mapped center
    falls back to the city listing, never to a nationwide search.
    ZIP search keeps its default order.
    """
    if auto_radius and radius_miles is not None:
        raise HTTPException(status_code=400, detail="auto_radius and radius_miles are mutually exclusive")
    if auto_radius_miles is not None and not auto_radius:
        raise HTTPException(status_code=400, detail="auto_radius_miles needs auto_radius")
    if (lat is None) != (lon is None):
        raise HTTPException(status_code=400, detail="lat and lon are required together")
    if lat is not None and radius_miles is None and not auto_radius:
        raise HTTPException(status_code=400, detail="lat and lon need radius_miles or auto_radius")
    if auto_radius and not (city and state):
        raise HTTPException(status_code=400, detail="auto_radius needs city and state")
    if radius_miles is not None and lat is None and not (city and state):
        raise HTTPException(status_code=400, detail="radius_miles needs lat/lon or city and state")
    if any(len(value) > 40 for value in prefer_language):
        raise HTTPException(status_code=400, detail="prefer_language values are limited to 40 characters")
    if any(value not in WORSHIP_STYLES for value in prefer_worship):
        raise HTTPException(
            status_code=400,
            detail=f"unknown prefer_worship; expected one of {sorted(WORSHIP_STYLES)}",
        )
    if any(value not in KIDS_OPTIONS for value in prefer_kids_need):
        raise HTTPException(
            status_code=400,
            detail=f"unknown prefer_kids_need; expected one of {list(KIDS_OPTIONS)}",
        )
    if any(value not in KID_BANDS for value in prefer_kids_band):
        raise HTTPException(
            status_code=400,
            detail=f"unknown prefer_kids_band; expected one of {list(KID_BANDS)}",
        )
    name_query = name.strip()
    if name_query and len(name_query) < 2:
        raise HTTPException(
            status_code=400,
            detail="church name search must be at least 2 characters",
        )

    if worship_style and worship_style.lower() not in WORSHIP_STYLES:
        raise HTTPException(
            status_code=400,
            detail=f"unknown worship_style; expected one of {sorted(WORSHIP_STYLES)}",
        )
    if stance and stance.lower() not in THEOLOGICAL_STANCES:
        raise HTTPException(
            status_code=400,
            detail=f"unknown stance; expected one of {sorted(THEOLOGICAL_STANCES)}",
        )

    sort_key = sort.lower() or "default"
    if sort_key not in {*CITY_ORDERINGS, *SCOPED_SORTS}:
        raise HTTPException(
            status_code=400,
            detail=f"unknown sort; expected one of {sorted({*CITY_ORDERINGS, *SCOPED_SORTS})}",
        )
    if prefer_kids_need:
        kids = prefer_kids_need
    elif prefer_kids_band or prefer_weekday_care:
        kids = {"bands": prefer_kids_band, "weekday_care": prefer_weekday_care}
    else:
        kids = prefer_kids
    prefs = {"languages": prefer_language, "worship": prefer_worship, "kids": kids}

    if auto_radius and sort_key not in {*SCOPED_SORTS, "starting_point"}:
        raise HTTPException(
            status_code=400,
            detail="auto_radius needs sort nearest, for_you or starting_point",
        )

    filters = {
        "language": language,
        "worship_style": worship_style,
        "stance": stance,
    }
    async with pool.acquire() as con:
        repo = ChurchRepository(con)
        scope_meta = None
        if auto_radius:
            rows, scope_meta = await repo.list_auto_radius(
                city=city, state=state, origin=(lat, lon) if lat is not None else None,
                pinned_radius=auto_radius_miles,
                sort=sort_key,
                prefs=prefs, limit=limit, offset=offset, **filters,
            )
        elif radius_miles is not None:
            if lat is None:
                center = await repo.city_center(city, state)
                if center is None:
                    raise HTTPException(
                        status_code=404,
                        detail="No mapped search center for this city. Try a nearby city.",
                    )
                lat, lon = center["lat"], center["lon"]
            rows = await repo.list_scoped(
                near=(lat, lon, radius_miles),
                city=city or None, state=state or None,
                sort="for_you" if sort_key == "for_you" else "nearest",
                prefs=prefs, limit=limit, offset=offset, **filters)
            scope_meta = {
                "origin": {"lat": lat, "lon": lon},
                "radius_miles": radius_miles,
                "auto": False,
                "widened": False,
                "full_match_count": None,
                "unmapped_count": rows[0].get("unmapped_count") if rows else 0,
            }
        elif name_query and sort_key == "for_you":
            rows = await repo.list_scoped(name=name_query, sort="for_you", prefs=prefs,
                                          limit=limit, offset=offset, **filters)
        elif name_query:
            rows = await repo.search_by_name(name_query, limit, offset, **filters)
        elif sort_key in SCOPED_SORTS and not zip_code:
            rows = await repo.list_scoped(city=city, state=state, sort=sort_key,
                                          prefs=prefs, limit=limit, offset=offset, **filters)
        elif zip_code:
            rows = await repo.list_by_zip(zip_code, limit, offset, **filters)
        else:
            rows = await repo.list_by_city_state(
                city, state, limit, offset, sort=sort_key, **filters
            )
    if response is not None:
        response.headers["Cache-Control"] = LIST_CACHE_CONTROL
        if scope_meta is not None:
            _set_search_scope_headers(response, scope_meta)
    return _public_profile_data([_row_to_list_church(r) for r in rows])


@router.get("/churches/search-center")
async def search_center(city: str, state: str):
    async with pool.acquire() as con:
        center = await ChurchRepository(con).city_center(city, state)
    if center is None:
        raise HTTPException(status_code=404, detail="No mapped search center for this city. Try a nearby city.")
    return center


@router.get("/churches/prerender")
async def list_prerender_profiles(
    limit: int = Query(default=500, ge=1, le=500),
    after_id: int = Query(default=0, ge=0),
):
    """Page through churches that are substantial enough to publish.

    This is a build-time feed, not another search endpoint. It deliberately
    excludes churches without a website summary so static generation does not
    turn unknown data into thousands of thin indexable pages.
    """
    async with pool.acquire() as con:
        rows = await ChurchRepository(con).list_prerender_profiles(limit, after_id)
    return _public_profile_data([_row_to_prerender_church(row) for row in rows])


@router.get("/churches/{church_id}")
async def get_church(church_id: int):
    async with pool.acquire() as con:
        repo = ChurchRepository(con)
        row = await repo.get(church_id)
        sources = await repo.fact_sources(church_id) if row else []
        programs = await repo.programs(church_id) if row else []
        osm = await repo.osm_profile(church_id) if row else {}
    if not row:
        raise HTTPException(status_code=404, detail="Church not found")
    church = _row_to_church(row, include_dims=True)
    church["fact_sources"] = _fact_sources(sources)
    church["kids_programs"] = [_program(p) for p in programs]
    # OpenStreetMap minimum profile (#133): building hours and wheelchair access
    # exist only from OSM; osm_sources names each field an OSM fill supplied,
    # so the profile can attribute it (ODbL).
    church["opening_hours"] = osm.get("opening_hours") or None
    church["wheelchair"] = osm.get("wheelchair") or None
    church["osm_sources"] = _osm_sources(osm.get("osm_sources"))
    # What the denomination generally holds; shown as inference, never as the
    # church's statement, and not used for fit or ranking.
    church["denomination_defaults"] = defaults_for(row)
    return _public_profile_data(church)


def _osm_sources(value) -> dict:
    if isinstance(value, str):
        value = json.loads(value)
    out = {}
    for field, src in (value or {}).items():
        out[field] = {
            "osm_type": src.get("osm_type"),
            "osm_id": src.get("osm_id"),
            "osm_url": f"https://www.openstreetmap.org/{src.get('osm_type')}/{src.get('osm_id')}",
            "osm_timestamp": src.get("osm_timestamp"),
        }
    return out


@router.get("/churches/{church_id}/similar")
async def get_similar_churches(church_id: int):
    async with pool.acquire() as con:
        repo = ChurchRepository(con)
        target = await repo.get(church_id)
        if not target:
            raise HTTPException(status_code=404, detail="Church not found")
        rows = await repo.similar(church_id, k=3)
    return _public_profile_data([_row_to_church(r) for r in rows])


@router.post("/churches/{church_id}/enrich")
async def enrich_church(church_id: int):
    """Return cached profile details."""
    async with pool.acquire() as con:
        row = await ChurchRepository(con).get_enrichment_cache(church_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Church not found")

    def cached_list(value):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                return []
        return value if isinstance(value, list) else []

    return _public_profile_data({
        "photos": [],
        "hours": cached_list(row.get("google_hours")),
        "rating": row.get("google_rating"),
        "review_count": row.get("google_review_count"),
        "reviews": cached_list(row.get("google_reviews")),
        "editorial": row.get("google_editorial"),
        "wheelchair": row.get("google_wheelchair"),
        "address": row.get("google_address"),
    })
