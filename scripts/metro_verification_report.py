"""Offline per-metro verification report for the top-20 metros (#145, #155).

Reads only local files (sanitized directory SQLite snapshot + private/public
analytics seeds + ``backend/data/metro_demand.json``), prints counts only, and
never emits church names, addresses, phones, URLs, or excerpts.

Readiness rules mirror the dbt analytics layer (``stg_churches``, ``int_scope``,
``int_location_readiness``, ``macros/displayable.sql``, ``int_geocodes``):

* Directory grain: one row per non-Muse record in ``Churches`` (``source != 'muse'``).
* Before verification: directory listings, directory websites, routable directory
  addresses, and ``before_visit_ready = 0`` (unverified records are never
  visit-ready).
* After verification: rows checked by Muse (``muse_results.csv``), verified
  active, verified address, verified website, displayable service times,
  ``visit_ready`` under the chosen coverage (``national`` or ``california_only``),
  and ``visit_ready`` gained per 100 rows verified.
* Separate gap counts on checked directory rows (and active-row sub-counts):
  - ``missing_website``: checked rows without a verified official website
    (``official_url`` with ``url_evidence != 'name_only'``);
  - ``missing_times``: checked rows without displayable service times;
  - ``conflicting_sources``: checked rows with at least one source/evidence
    conflict (failed excerpt re-check in ``not_found``/``partial``/
    ``not_an_excerpt``/``source_gone``, ``pin_check == 'off'``, unsupported
    address/service excerpt flag, or manual entry in ``fact_holds.csv``).
* Discovered congregations (``muse_candidates.csv``) are counted in a separate
  table and never added to directory church counts.

Examples:
    python -m scripts.metro_verification_report \\
        --db "$CHURCHMAP_PRIVATE_DIR/124-analytics/churches-snapshot.db" \\
        --seeds-dir "$CHURCHMAP_PRIVATE_DIR/seeds" \\
        --as-of-date 2026-12-14
"""
from __future__ import annotations

import argparse
import collections
import csv
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.demand_priority import (  # noqa: E402
    Metro,
    load_metros,
    normalize_city,
    normalize_state,
    priority_index,
)

DEFAULT_DB = ROOT / "holyhub.db"
DEFAULT_STATIC_SEEDS = ROOT / "analytics" / "dbt" / "seeds"
DEFAULT_METRO_SEED = ROOT / "backend" / "data" / "metro_demand.json"

RELIGIOUS_HOUSE_RE = re.compile(
    r"(convent|monastery|abbey|motherhouse|^sisters of)", re.IGNORECASE
)
HOUSE_NUMBER_RE = re.compile(r"^\s*[0-9]")
CONFLICT_VERDICTS = frozenset({"not_found", "partial", "not_an_excerpt", "source_gone"})
VALID_COVERAGES = ("national", "california_only")


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _bool_str(value: Any) -> bool:
    return _clean(value).lower() in ("true", "t", "1", "yes")


def _parse_float(value: Any) -> float | None:
    text = _clean(value)
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _parse_date(value: Any) -> date | None:
    text = _clean(value)
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _coords_ok(lat: float | None, lon: float | None) -> bool:
    if lat is None or lon is None:
        return False
    return (
        -15.0 <= lat <= 72.0
        and (-180.0 <= lon <= -64.0 or 144.0 <= lon <= 180.0)
        and not (lat == 0.0 and lon == 0.0)
    )


def _address_key(street: str | None, city: str | None, zip_code: str | None) -> str:
    joined = f"{street or ''}|{city or ''}|{zip_code or ''}".strip()
    return re.sub(r"\s+", " ", joined).lower()


def _displayable(
    has_fact: bool,
    source_type: str,
    verified: bool,
    active: bool,
    fb_fresh: bool,
    hold: bool = False,
) -> bool:
    if not has_fact or hold:
        return False
    if source_type in ("own_site", "denomination") and verified:
        return True
    if source_type == "fb_page" and active and fb_fresh:
        return True
    return False


def _scope_status(
    osm_name: str,
    denomination: str,
    denom_scope: Mapping[str, str],
    muse_entity_type: str,
    duplicate_of_church_id: str,
) -> str:
    d_scope = denom_scope.get(denomination.lower(), "") if denomination else ""
    if duplicate_of_church_id:
        return "duplicate"
    if muse_entity_type == "non_christian":
        return "out_of_scope"
    if muse_entity_type in ("religious_house", "business"):
        return "not_a_congregation"
    if muse_entity_type == "unknown":
        return "pending"
    if muse_entity_type == "congregation" and d_scope == "pending":
        return "in_scope"
    if d_scope:
        return d_scope
    if osm_name and RELIGIOUS_HOUSE_RE.search(osm_name):
        return "not_a_congregation"
    return "in_scope"


def resolve_seeds_dir(seeds_dir: Path) -> Path:
    """Resolve an immutable store generation (.current) if present, else return seeds_dir."""
    current = seeds_dir / ".current"
    if current.is_file():
        gen = current.read_text(encoding="utf-8").strip()
        candidate = seeds_dir / ".generations" / gen
        if candidate.is_dir():
            return candidate
    return seeds_dir


def _read_csv(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return [
            {str(k): ("" if v is None else v) for k, v in row.items() if k}
            for row in csv.DictReader(handle)
        ]


def _load_churches(db_path: Path) -> list[dict[str, Any]]:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        cols = {
            row[1]
            for row in con.execute("PRAGMA table_info(Churches)").fetchall()
        }
        has_google_expr = (
            "coalesce(has_google_address, 0)"
            if "has_google_address" in cols
            else "0"
        )
        zip_expr = "zip_code" if "zip_code" in cols else "''"
        query = f"""
            SELECT church_id, name, address, city, state, {zip_expr},
                   latitude, longitude, website, phone, source, denomination,
                   {has_google_expr}
              FROM Churches
             WHERE source IS NULL OR source <> 'muse'
        """
        rows = con.execute(query).fetchall()
    finally:
        con.close()
    out = []
    for r in rows:
        out.append({
            "church_id": str(r[0]),
            "osm_name": _clean(r[1]),
            "street_text": _clean(r[2]),
            "city": _clean(r[3]),
            "state": _clean(r[4]),
            "zip": _clean(r[5]),
            "latitude": _parse_float(r[6]),
            "longitude": _parse_float(r[7]),
            "website": _clean(r[8]),
            "phone": _clean(r[9]),
            "source": _clean(r[10]) or "unknown",
            "denomination": _clean(r[11]),
            "has_google_address": bool(r[12]),
        })
    return out


def _empty_bucket(rank: int | None, name: str, slug: str) -> dict[str, Any]:
    return {
        "rank": rank,
        "slug": slug,
        "name": name,
        # Before verification (directory baseline)
        "records": 0,
        "in_scope_before": 0,
        "before_website": 0,
        "before_routable_addr": 0,
        "before_visit_ready": 0,
        # After verification (directory rows checked by Muse)
        "verified_rows": 0,
        "in_scope_after": 0,
        "verified_active": 0,
        "verified_address": 0,
        "verified_website": 0,
        "verified_times": 0,
        "visit_ready": 0,
        "visit_ready_gained": 0,
        "yield_per_100": None,
        # Geocoding on directory rows
        "pin_usable": 0,
        # Separate gap counts on checked directory rows
        "missing_website": 0,
        "missing_times": 0,
        "conflicting_sources": 0,
        # Active-row gap counts (subset of verified_active)
        "active_missing_website": 0,
        "active_missing_times": 0,
        "active_conflicting_sources": 0,
        # Conflict breakdown (checked rows; a row may hit >1 sub-category)
        "conflict_recheck_failed": 0,
        "conflict_pin_off": 0,
        "conflict_excerpt_unsupported": 0,
        "conflict_fact_hold": 0,
    }


def _empty_candidate_bucket(rank: int | None, name: str, slug: str) -> dict[str, Any]:
    return {
        "rank": rank,
        "slug": slug,
        "name": name,
        "discovered": 0,
        "verified_active": 0,
        "profile_ready": 0,
        "pin_usable": 0,
        "map_ready": 0,
    }


def _finalize_bucket(bucket: dict[str, Any]) -> None:
    bucket["visit_ready_gained"] = bucket["visit_ready"] - bucket["before_visit_ready"]
    if bucket["verified_rows"] > 0:
        bucket["yield_per_100"] = round(
            100.0 * bucket["visit_ready_gained"] / bucket["verified_rows"], 2
        )
    else:
        bucket["yield_per_100"] = None


def build_report(
    *,
    db_path: Path,
    seeds_dir: Path,
    static_seeds_dir: Path = DEFAULT_STATIC_SEEDS,
    metro_seed_path: Path = DEFAULT_METRO_SEED,
    coverage: str = "national",
    as_of_date: date | None = None,
) -> dict[str, Any]:
    """Compute the offline top-20 metro verification report (counts only)."""
    if coverage not in VALID_COVERAGES:
        raise ValueError(f"coverage must be one of {VALID_COVERAGES}, got {coverage!r}")
    as_of = as_of_date or datetime.now(timezone.utc).date()
    fb_cutoff = as_of - timedelta(days=365)

    metros: Sequence[Metro] = load_metros(metro_seed_path)
    index = priority_index(metros)

    resolved_seeds = resolve_seeds_dir(seeds_dir)
    denom_scope = {
        _clean(r.get("denomination_key")).lower(): _clean(r.get("scope_status"))
        for r in _read_csv(static_seeds_dir / "denomination_scope.csv")
        if _clean(r.get("denomination_key"))
    }
    holds: dict[str, set[str]] = collections.defaultdict(set)
    for r in _read_csv(static_seeds_dir / "fact_holds.csv"):
        cid = _clean(r.get("church_id"))
        field = _clean(r.get("field"))
        if cid and field:
            holds[cid].add(field)

    muse_by_id = {
        _clean(r.get("church_id")): r
        for r in _read_csv(resolved_seeds / "muse_results.csv")
        if _clean(r.get("church_id"))
    }
    checks_verified: dict[tuple[str, str], set[str]] = collections.defaultdict(set)
    checks_conflict: dict[tuple[str, str], set[str]] = collections.defaultdict(set)
    for r in _read_csv(resolved_seeds / "source_checks.csv"):
        stype = _clean(r.get("subject_type"))
        sid = _clean(r.get("subject_id"))
        group = _clean(r.get("fact_group"))
        verdict = _clean(r.get("verdict"))
        if not (stype and sid and group):
            continue
        if verdict == "verified":
            checks_verified[(stype, sid)].add(group)
        elif verdict in CONFLICT_VERDICTS:
            checks_conflict[(stype, sid)].add(group)

    geocodes: dict[tuple[str, str], dict[str, str]] = {}
    for r in _read_csv(resolved_seeds / "geocodes.csv"):
        stype = _clean(r.get("subject_type"))
        sid = _clean(r.get("subject_id"))
        if stype and sid:
            geocodes[(stype, sid)] = r

    churches = _load_churches(db_path)

    buckets = {
        m.rank: _empty_bucket(m.rank, m.name, m.slug)
        for m in metros
    }
    other = _empty_bucket(None, "(outside top-20 metros)", "other")

    for c in churches:
        cid = c["church_id"]
        m = muse_by_id.get(cid)
        state_norm = normalize_state(c["state"])
        city_norm = normalize_city(c["city"])
        rank = index.get((state_norm, city_norm))
        target = buckets[rank] if rank is not None else other

        # Before verification (directory baseline)
        target["records"] += 1
        scope_before = _scope_status(c["osm_name"], c["denomination"], denom_scope, "", "")
        if scope_before in ("in_scope", "in_scope_labeled"):
            target["in_scope_before"] += 1
        if c["website"]:
            target["before_website"] += 1
        has_house = bool(HOUSE_NUMBER_RE.match(c["street_text"]))
        if (has_house or c["has_google_address"]) and c["city"] and c["state"]:
            target["before_routable_addr"] += 1

        if m is None:
            if scope_before in ("in_scope", "in_scope_labeled"):
                target["in_scope_after"] += 1
            continue

        # After verification
        target["verified_rows"] += 1
        scope_after = _scope_status(
            c["osm_name"],
            c["denomination"],
            denom_scope,
            _clean(m.get("entity_type")),
            _clean(m.get("duplicate_of_church_id")),
        )
        is_in_scope = scope_after in ("in_scope", "in_scope_labeled")
        if is_in_scope:
            target["in_scope_after"] += 1

        vgroups = checks_verified.get(("church", cid), set())
        cgroups = checks_conflict.get(("church", cid), set())
        cholds = holds.get(cid, set())

        fb_date = _parse_date(m.get("fb_last_post_date"))
        fb_fresh = fb_date is not None and fb_date >= fb_cutoff

        verified_active = _displayable(
            _clean(m.get("status")) == "active",
            _clean(m.get("status_source_type")),
            "status" in vgroups,
            True,
            fb_fresh,
        )
        addr_displayable = _displayable(
            bool(_clean(m.get("street_address"))),
            _clean(m.get("address_source_type")),
            "address" in vgroups,
            verified_active,
            fb_fresh,
            "street_address" in cholds,
        )
        phone_displayable = _displayable(
            bool(_clean(m.get("phone"))),
            _clean(m.get("phone_source_type")),
            "phone" in vgroups,
            verified_active,
            fb_fresh,
        )
        service_displayable = _displayable(
            bool(_clean(m.get("service_times_verbatim"))),
            _clean(m.get("service_source_type")),
            "service" in vgroups,
            verified_active,
            fb_fresh,
            "service_times" in cholds,
        )
        website_verified = bool(_clean(m.get("official_url"))) and (
            (_clean(m.get("url_evidence")) or "name_only") != "name_only"
        )
        fb_linkable = bool(_clean(m.get("facebook_page_url"))) and bool(
            _clean(m.get("fb_page_evidence"))
        )
        in_coverage = True if coverage == "national" else (state_norm == "CA")
        coords_ok = _coords_ok(c["latitude"], c["longitude"])
        pin_check = _clean(m.get("pin_check")) or "unknown"
        worship_yes = _clean(m.get("address_is_worship_location")) == "yes"
        visit_ready = (
            in_coverage
            and is_in_scope
            and verified_active
            and addr_displayable
            and worship_yes
            and coords_ok
            and pin_check != "off"
            and (website_verified or (fb_linkable and fb_fresh) or phone_displayable)
        )

        # pin_usable from geocodes.csv (mirrors int_geocodes.sql)
        g = geocodes.get(("church", cid))
        if g and _clean(g.get("status")) == "ok":
            g_lat = _parse_float(g.get("latitude"))
            g_lon = _parse_float(g.get("longitude"))
            cur_key = _address_key(
                _clean(m.get("street_address")),
                _clean(m.get("city")) or c["city"],
                _clean(m.get("zip")),
            )
            geo_key = _address_key(
                _clean(g.get("geocoded_street")),
                _clean(g.get("geocoded_city")),
                _clean(g.get("geocoded_zip")),
            )
            if g_lat is not None and g_lon is not None and cur_key == geo_key:
                target["pin_usable"] += 1

        if verified_active:
            target["verified_active"] += 1
        if addr_displayable:
            target["verified_address"] += 1
        if website_verified:
            target["verified_website"] += 1
        if service_displayable:
            target["verified_times"] += 1
        if visit_ready:
            target["visit_ready"] += 1

        # Separate gap counts on checked directory rows
        is_missing_web = not website_verified
        is_missing_times = not service_displayable
        has_recheck_failed = bool(cgroups)
        has_pin_off = pin_check == "off"
        has_unsupported = _bool_str(m.get("address_unsupported")) or _bool_str(
            m.get("service_times_unsupported")
        )
        has_hold = bool(cholds)
        has_conflict = has_recheck_failed or has_pin_off or has_unsupported or has_hold

        if is_missing_web:
            target["missing_website"] += 1
        if is_missing_times:
            target["missing_times"] += 1
        if has_conflict:
            target["conflicting_sources"] += 1
        if has_recheck_failed:
            target["conflict_recheck_failed"] += 1
        if has_pin_off:
            target["conflict_pin_off"] += 1
        if has_unsupported:
            target["conflict_excerpt_unsupported"] += 1
        if has_hold:
            target["conflict_fact_hold"] += 1

        if verified_active:
            if is_missing_web:
                target["active_missing_website"] += 1
            if is_missing_times:
                target["active_missing_times"] += 1
            if has_conflict:
                target["active_conflicting_sources"] += 1

    ordered_metros = [buckets[m.rank] for m in metros]
    for b in ordered_metros:
        _finalize_bucket(b)
    _finalize_bucket(other)

    totals = _empty_bucket(None, "Total (all directory records)", "total")
    top20_totals = _empty_bucket(None, "Top-20 metros subtotal", "top20")
    sum_fields = [
        k for k, v in totals.items() if isinstance(v, int)
    ]
    for b in ordered_metros:
        for k in sum_fields:
            top20_totals[k] += b[k]
            totals[k] += b[k]
    for k in sum_fields:
        totals[k] += other[k]
    _finalize_bucket(top20_totals)
    _finalize_bucket(totals)

    # Separate new-congregation summary (never mixed with directory counts)
    cand_rows = _read_csv(resolved_seeds / "muse_candidates.csv")
    cand_buckets = {
        m.rank: _empty_candidate_bucket(m.rank, m.name, m.slug)
        for m in metros
    }
    cand_other = _empty_candidate_bucket(None, "(outside top-20 metros)", "other")
    cand_blank_state = _empty_candidate_bucket(
        None, "(blank state — unmapped)", "blank_state"
    )
    for r in cand_rows:
        is_new = (
            not _clean(r.get("duplicate_of_church_id"))
            and not _clean(r.get("possible_match_church_id"))
            and not _clean(r.get("possible_match_candidate_id"))
        )
        if not is_new:
            continue
        cid = _clean(r.get("candidate_id"))
        st = normalize_state(r.get("state"))
        ct = normalize_city(r.get("city"))
        if not st:
            ctarget = cand_blank_state
        else:
            rank = index.get((st, ct))
            ctarget = cand_buckets[rank] if rank is not None else cand_other

        vgroups = checks_verified.get(("candidate", cid), set())
        fb_date = _parse_date(r.get("fb_last_post_date"))
        fb_fresh = fb_date is not None and fb_date >= fb_cutoff
        v_active = _displayable(
            _clean(r.get("status")) == "active",
            _clean(r.get("status_source_type")),
            "status" in vgroups,
            True,
            fb_fresh,
        )
        addr_ok = _displayable(
            bool(_clean(r.get("street_address"))),
            _clean(r.get("address_source_type")),
            "address" in vgroups,
            v_active,
            fb_fresh,
        )
        phone_ok = _displayable(
            bool(_clean(r.get("phone"))),
            _clean(r.get("phone_source_type")),
            "phone" in vgroups,
            v_active,
            fb_fresh,
        )
        web_ok = bool(_clean(r.get("official_url"))) and (
            (_clean(r.get("url_evidence")) or "name_only") != "name_only"
        )
        fb_ok = bool(_clean(r.get("facebook_page_url"))) and bool(
            _clean(r.get("fb_page_evidence"))
        )
        profile_ready = (
            v_active
            and addr_ok
            and _clean(r.get("address_is_worship_location")) == "yes"
            and (web_ok or (fb_ok and fb_fresh) or phone_ok)
        )
        g = geocodes.get(("candidate", cid))
        pin_usable = False
        if g and _clean(g.get("status")) == "ok":
            g_lat = _parse_float(g.get("latitude"))
            g_lon = _parse_float(g.get("longitude"))
            cur_key = _address_key(
                _clean(r.get("street_address")),
                _clean(r.get("city")),
                _clean(r.get("zip")),
            )
            geo_key = _address_key(
                _clean(g.get("geocoded_street")),
                _clean(g.get("geocoded_city")),
                _clean(g.get("geocoded_zip")),
            )
            pin_usable = g_lat is not None and g_lon is not None and cur_key == geo_key

        ctarget["discovered"] += 1
        if v_active:
            ctarget["verified_active"] += 1
        if profile_ready:
            ctarget["profile_ready"] += 1
        if pin_usable:
            ctarget["pin_usable"] += 1
        if profile_ready and pin_usable:
            ctarget["map_ready"] += 1

    cand_total = _empty_candidate_bucket(None, "Total new congregations", "total")
    for b in [*cand_buckets.values(), cand_other, cand_blank_state]:
        for k in ("discovered", "verified_active", "profile_ready", "pin_usable", "map_ready"):
            cand_total[k] += b[k]

    return {
        "as_of_date": as_of.isoformat(),
        "visit_ready_coverage": coverage,
        "grain": "directory_church (source != 'muse')",
        "definitions": {
            "before_visit_ready": "0 (unverified directory rows are never visit_ready)",
            "verified_rows": "directory rows present in muse_results.csv (denominator for yield_per_100)",
            "yield_per_100": "100 * visit_ready_gained / verified_rows",
            "missing_website": "verified_rows without a verified official website (url_evidence != 'name_only')",
            "missing_times": "verified_rows without displayable service times",
            "conflicting_sources": (
                "verified_rows with >=1 of: failed source re-check "
                "(not_found/partial/not_an_excerpt/source_gone), pin_check='off', "
                "unsupported address/service excerpt flag, or fact_holds entry"
            ),
        },
        "metros": ordered_metros,
        "top20_subtotal": top20_totals,
        "other": other,
        "total": totals,
        "new_congregations": {
            "grain": "new_congregation_candidate (muse_candidates.csv, separate from directory counts)",
            "metros": [cand_buckets[m.rank] for m in metros],
            "other": cand_other,
            "blank_state": cand_blank_state,
            "total": cand_total,
        },
    }


def _fmt_yield(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1f}"


def render_markdown(report: Mapping[str, Any]) -> str:
    lines: list[str] = [
        f"# Top-20 Metro Verification Report (as of {report['as_of_date']}, coverage={report['visit_ready_coverage']})",
        "",
        "Directory grain (`source != 'muse'`; counts only). `before_visit_ready = 0` for all metros.",
        "Yield = `visit_ready` gained per 100 directory rows verified (`verified_rows`).",
        "Gap counts (`missing_web`, `missing_times`, `conflicts`) are counted over `verified_rows` (active-only subsets in parentheses for web/times).",
        "",
        "| Rank | Metro | Records | Before Web | Verified | Active | Visit-Ready | Yield /100 | Missing Web (Active) | Missing Times (Active) | Conflicting Sources | Pin Usable |",
        "|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]

    def row_line(rank_label: str, b: Mapping[str, Any]) -> str:
        return (
            f"| {rank_label} | {b['name']} | {b['records']} | {b['before_website']} "
            f"| {b['verified_rows']} | {b['verified_active']} | {b['visit_ready']} "
            f"| {_fmt_yield(b['yield_per_100'])} "
            f"| {b['missing_website']} ({b['active_missing_website']}) "
            f"| {b['missing_times']} ({b['active_missing_times']}) "
            f"| {b['conflicting_sources']} | {b['pin_usable']} |"
        )

    for m in report["metros"]:
        lines.append(row_line(str(m["rank"]), m))
    lines.append(row_line("—", report["top20_subtotal"]))
    lines.append(row_line("—", report["other"]))
    lines.append(row_line("**All**", report["total"]))

    t = report["total"]
    lines += [
        "",
        "### Conflicting-sources breakdown (directory checked rows; rows may overlap across sub-types)",
        "",
        f"- Failed source re-check (`not_found`/`partial`/`not_an_excerpt`/`source_gone`): **{t['conflict_recheck_failed']}**",
        f"- Directory pin off (`pin_check = 'off'`): **{t['conflict_pin_off']}**",
        f"- Unsupported excerpt (`address_unsupported` or `service_times_unsupported`): **{t['conflict_excerpt_unsupported']}**",
        f"- Manual fact hold (`fact_holds.csv`): **{t['conflict_fact_hold']}**",
        f"- Distinct checked rows with >=1 conflict: **{t['conflicting_sources']}** ({t['active_conflicting_sources']} among `verified_active`)",
    ]

    nc = report["new_congregations"]["total"]
    nc_blank = report["new_congregations"]["blank_state"]
    if nc["discovered"] > 0:
        lines += [
            "",
            "### New congregations discovered (separate candidate grain — not added to directory counts)",
            "",
            f"- Total new candidates: **{nc['discovered']}** | verified active: **{nc['verified_active']}** "
            f"| profile ready: **{nc['profile_ready']}** | pin usable: **{nc['pin_usable']}** | map ready: **{nc['map_ready']}**",
            f"- Candidates with blank `state` (unmapped to a metro / ungeocodable): **{nc_blank['discovered']}** "
            f"(verified active: {nc_blank['verified_active']}, profile ready: {nc_blank['profile_ready']})",
        ]
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", type=Path, default=DEFAULT_DB,
                    help="path to read-only sanitized Churches SQLite snapshot")
    ap.add_argument("--seeds-dir", type=Path,
                    default=Path(os.environ.get("CHURCHMAP_SEEDS_DIR", str(DEFAULT_STATIC_SEEDS))),
                    help="directory holding muse_results.csv, source_checks.csv, etc. (resolves .current)")
    ap.add_argument("--static-seeds-dir", type=Path, default=DEFAULT_STATIC_SEEDS,
                    help="directory holding denomination_scope.csv and fact_holds.csv")
    ap.add_argument("--metro-seed", type=Path, default=DEFAULT_METRO_SEED,
                    help="path to metro_demand.json")
    ap.add_argument("--coverage", choices=VALID_COVERAGES, default="national",
                    help="visit_ready coverage gate (default: national)")
    ap.add_argument("--as-of-date", type=str, default=None,
                    help="YYYY-MM-DD for D-3 Facebook freshness (default: today UTC)")
    ap.add_argument("--json", action="store_true", help="emit counts-only JSON")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if not args.db.is_file():
        print(f"Snapshot DB not found: {args.db}", file=sys.stderr)
        return 2
    as_of = date.fromisoformat(args.as_of_date) if args.as_of_date else None
    report = build_report(
        db_path=args.db,
        seeds_dir=args.seeds_dir,
        static_seeds_dir=args.static_seeds_dir,
        metro_seed_path=args.metro_seed,
        coverage=args.coverage,
        as_of_date=as_of,
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(render_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
