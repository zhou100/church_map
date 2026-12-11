"""Which OSM tags may fill which *empty* church fields (#133).

Every fill names the OSM tag it came from. Nothing here overwrites a value:
:func:`plan_fills` only proposes a field when the church's current value is
NULL or blank, and the write path re-checks that inside the UPDATE.

* ``service_times``  <- ``service_times`` (the worship schedule, when mapped)
* ``opening_hours``  <- ``opening_hours`` (building/office hours; shown as such,
  never as service times)
* ``phone``          <- ``phone`` / ``contact:phone`` (first of a ``;`` list,
  10+ digits)
* ``website``        <- ``website`` / ``contact:website`` / ``url`` — proposed
  as ``needs_identity``: it is written only after the website identity checker
  says ``match`` (``scripts/osm_min_profile.py websites``). Facebook/Instagram
  URLs are never proposed.
* ``denomination``   <- ``denomination`` (Christian elements only), labelled
  like the v1 importer did so existing labels and filters keep working
* ``wheelchair``     <- ``wheelchair`` = yes / limited / no
* ``street``         <- ``addr:housenumber`` + ``addr:street`` into
  ``churches.address``, skipped when the element's ``addr:state`` or
  ``addr:postcode`` disagrees with the row
"""
from __future__ import annotations

import re
from typing import Any, Mapping
from urllib.parse import urlparse

# Canonical field -> churches column.
FIELD_COLUMNS = {
    "service_times": "service_times",
    "opening_hours": "opening_hours",
    "phone": "phone",
    "website": "website",
    "denomination": "denomination",
    "wheelchair": "wheelchair",
    "street": "address",
}
FIELDS = tuple(FIELD_COLUMNS)
# Written only after a separate check passes.
GATED_FIELDS = frozenset({"website"})

GENERIC_DENOMINATIONS = frozenset({"christian", "protestant", "other", "none", "yes", "unknown"})
NEVER_WEBSITE_HOSTS = ("facebook.com", "fb.com", "fb.me", "instagram.com", "twitter.com",
                       "x.com", "youtube.com", "tiktok.com", "linktr.ee")
MAX_VALUE_LEN = 300

# Same labels as the v1 importer (backend/scrapers/osm_scraper.py DENOM_MAP,
# frozen, so copied rather than imported), plus common US tags it lacked.
DENOMINATION_LABELS = {
    "catholic": "Catholic",
    "roman_catholic": "Roman Catholic",
    "baptist": "Baptist",
    "southern_baptist": "Southern Baptist",
    "american_baptist": "American Baptist",
    "methodist": "Methodist",
    "united_methodist": "United Methodist",
    "african_methodist_episcopal": "African Methodist Episcopal",
    "lutheran": "Lutheran",
    "evangelical_lutheran": "Evangelical Lutheran",
    "presbyterian": "Presbyterian",
    "episcopal": "Episcopal",
    "anglican": "Anglican",
    "pentecostal": "Pentecostal",
    "evangelical": "Evangelical",
    "non-denominational": "Non-denominational",
    "nondenominational": "Non-denominational",
    "assemblies_of_god": "Assemblies of God",
    "church_of_christ": "Church of Christ",
    "seventh_day_adventist": "Seventh-day Adventist",
    "reformed": "Reformed",
    "orthodox": "Orthodox",
    "greek_orthodox": "Greek Orthodox",
    "russian_orthodox": "Russian Orthodox",
    "mormon": "Mormon",
    "latter_day_saints": "Latter-Day Saints",
    "jehovahs_witness": "Jehovahs Witness",
    "nazarene": "Nazarene",
    "mennonite": "Mennonite",
    "quaker": "Quaker",
    "united_church_of_christ": "United Church of Christ",
}

_DIGITS = re.compile(r"\d")


def is_empty(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _first(value: Any) -> str:
    return str(value or "").split(";")[0].strip()


def denomination_label(tag: Any) -> str | None:
    raw = _first(tag).lower().replace(" ", "_")
    if not raw:
        return None
    return DENOMINATION_LABELS.get(raw, raw.replace("_", " ").title())


def clean_phone(tags: Mapping[str, Any]) -> str | None:
    value = _first(tags.get("phone") or tags.get("contact:phone"))
    return value if len(_DIGITS.findall(value)) >= 10 and len(value) <= 40 else None


def clean_website(tags: Mapping[str, Any]) -> str | None:
    value = _first(tags.get("website") or tags.get("contact:website") or tags.get("url"))
    if not value or len(value) > MAX_VALUE_LEN or any(c.isspace() for c in value):
        return None
    if not re.match(r"^https?://", value, re.I):
        value = "https://" + value
    host = (urlparse(value).hostname or "").lower()
    if not host or "." not in host:
        return None
    if any(host == h or host.endswith("." + h) for h in NEVER_WEBSITE_HOSTS):
        return None
    return value


def clean_street(tags: Mapping[str, Any]) -> str | None:
    street = str(tags.get("addr:street") or "").strip()
    if not street:
        return None
    number = str(tags.get("addr:housenumber") or "").strip()
    value = f"{number} {street}" if number else street
    return value if len(value) <= MAX_VALUE_LEN else None


def address_conflict(tags: Mapping[str, Any], church: Mapping[str, Any]) -> str | None:
    """Why the element's address may describe somewhere else, or None."""
    el_state = str(tags.get("addr:state") or "").strip().upper()
    row_state = str(church.get("state") or "").strip().upper()
    if el_state and row_state and el_state != row_state:
        return "state_mismatch"
    el_zip = str(tags.get("addr:postcode") or "").strip()[:5]
    row_zip = str(church.get("zip_code") or "").strip()[:5]
    if el_zip and row_zip and el_zip != row_zip:
        return "postcode_mismatch"
    return None


def _value(field: str, tags: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """(value, source tag) for one field, or (None, None)."""
    if field == "service_times":
        v = _first(tags.get("service_times"))
        return (v[:MAX_VALUE_LEN], "service_times") if v else (None, None)
    if field == "opening_hours":
        v = str(tags.get("opening_hours") or "").strip()
        return (v[:MAX_VALUE_LEN], "opening_hours") if v else (None, None)
    if field == "phone":
        v = clean_phone(tags)
        return (v, "phone" if tags.get("phone") else "contact:phone") if v else (None, None)
    if field == "website":
        v = clean_website(tags)
        key = next(k for k in ("website", "contact:website", "url") if tags.get(k)) if v else None
        return v, key
    if field == "denomination":
        if str(tags.get("religion") or "").strip().lower() != "christian":
            return None, None
        v = denomination_label(tags.get("denomination"))
        if not v or v.lower() in GENERIC_DENOMINATIONS:
            return None, None
        return v, "denomination"
    if field == "wheelchair":
        v = str(tags.get("wheelchair") or "").strip().lower()
        v = {"designated": "yes"}.get(v, v)
        return (v, "wheelchair") if v in ("yes", "limited", "no") else (None, None)
    if field == "street":
        v = clean_street(tags)
        return (v, "addr:street") if v else (None, None)
    raise ValueError(f"unknown field {field}")


def plan_fills(church: Mapping[str, Any], element: Mapping[str, Any]) -> dict[str, Any]:
    """Proposed fills for one matched church.

    Returns ``{"fills": [{field, column, value, tag, gated}], "skipped": {field: reason},
    "generic_denomination_upgrade": bool}``. ``church`` carries current values
    keyed by column name (``address`` for street).
    """
    tags = element.get("tags") or {}
    fills: list[dict[str, Any]] = []
    skipped: dict[str, str] = {}
    for field, column in FIELD_COLUMNS.items():
        value, tag = _value(field, tags)
        if value is None:
            continue
        if not is_empty(church.get(column)):
            skipped[field] = "already_set"
            continue
        if field == "street":
            conflict = address_conflict(tags, church)
            if conflict:
                skipped[field] = conflict
                continue
        fills.append({"field": field, "column": column, "value": value, "tag": tag,
                      "gated": field in GATED_FIELDS})
    current_denom = str(church.get("denomination") or "").strip().lower()
    osm_denom, _ = _value("denomination", tags)
    upgrade = bool(osm_denom) and current_denom in GENERIC_DENOMINATIONS
    return {"fills": fills, "skipped": skipped, "generic_denomination_upgrade": upgrade}
