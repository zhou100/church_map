"""Public numbers of an accepted analytics run: the schema both sides share.

The analytics job (``analytics/scripts/public_numbers.py``) builds this record
after a run is accepted and stores it in private R2; ``GET /api/coverage``
serves it to the public Coverage page (#125). Both call :func:`validate`, so
the endpoint never relays an object it would not have written.

The record holds counts only: funnel counts per scope, per priority metro and
per stated service language, plus the run's times. No church rows, names,
addresses, phones, URLs or excerpts. ``visit_ready`` covers California only
(owner decision 2026-12-10, #124): Census pin acceptance and the Muse research
behind it are California-only, so the label travels with every count.
"""
from __future__ import annotations

from datetime import date, datetime
import re
from typing import Any

SCHEMA = "public_numbers_v1"
VISIT_READY_COVERAGE = "california_only"
PREFIX = "analytics_private/v1/public_numbers"
LATEST_KEY = PREFIX + "/latest.json"
MAX_BYTES = 256 * 1024

FUNNEL_FIELDS = ("records", "in_scope", "verified_active", "verified_address",
                 "coords_ok", "visit_ready")
LANGUAGE_FIELDS = ("congregations", "active", "with_shown_service_times", "ready")
ORIGINS = ("directory", "new_congregation")
TOP_KEYS = {"schema", "run_id", "revision", "as_of_date", "snapshot_taken_at",
            "generated_at", "visit_ready_coverage", "funnel", "metros", "languages"}

_SCOPE = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")
_SLUG = re.compile(r"[a-z0-9-]{1,64}\Z")
# Stated languages are free text from research returns; only plain names pass.
LANGUAGE = re.compile(r"[A-Za-z][A-Za-z '()-]{0,39}\Z")


class InvalidPublicNumbers(ValueError):
    pass


def _fail(reason: str) -> None:
    raise InvalidPublicNumbers(reason)


def _counts(row: dict, fields: tuple[str, ...]) -> None:
    for field in fields:
        value = row.get(field)
        if type(value) is not int or value < 0:
            _fail("invalid_count")


def _timestamp(value: Any) -> None:
    if not isinstance(value, str):
        _fail("invalid_time")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        _fail("invalid_time")
    if parsed.tzinfo is None:
        _fail("invalid_time")


def validate(record: Any) -> dict:
    """Return ``record`` unchanged if it matches the schema exactly, else raise."""
    if not isinstance(record, dict) or set(record) != TOP_KEYS:
        _fail("invalid_keys")
    if record["schema"] != SCHEMA or record["visit_ready_coverage"] != VISIT_READY_COVERAGE:
        _fail("invalid_schema")
    if not isinstance(record["run_id"], str) or not re.fullmatch(r"[0-9a-f]{32}", record["run_id"]):
        _fail("invalid_run_id")
    if not isinstance(record["revision"], str) or not re.fullmatch(r"[0-9a-f]{40}", record["revision"]):
        _fail("invalid_revision")
    try:
        date.fromisoformat(record["as_of_date"])
    except (TypeError, ValueError):
        _fail("invalid_date")
    _timestamp(record["snapshot_taken_at"])
    _timestamp(record["generated_at"])

    funnel = record["funnel"]
    if not isinstance(funnel, list) or not funnel:
        _fail("invalid_funnel")
    scopes = set()
    for row in funnel:
        if not isinstance(row, dict) or set(row) != {"geo_scope", *FUNNEL_FIELDS}:
            _fail("invalid_funnel")
        if not isinstance(row["geo_scope"], str) or not _SCOPE.match(row["geo_scope"]):
            _fail("invalid_funnel")
        if row["geo_scope"] in scopes:
            _fail("duplicate_scope")
        scopes.add(row["geo_scope"])
        _counts(row, FUNNEL_FIELDS)
    if "national" not in scopes:
        _fail("missing_national")

    metros = record["metros"]
    if not isinstance(metros, list):
        _fail("invalid_metros")
    slugs = set()
    for row in metros:
        if not isinstance(row, dict) or set(row) != {"slug", "name", "rank", *FUNNEL_FIELDS}:
            _fail("invalid_metros")
        if not isinstance(row["slug"], str) or not _SLUG.match(row["slug"]) or row["slug"] in slugs:
            _fail("invalid_metros")
        slugs.add(row["slug"])
        if not isinstance(row["name"], str) or not 0 < len(row["name"]) <= 120:
            _fail("invalid_metros")
        if type(row["rank"]) is not int or row["rank"] <= 0:
            _fail("invalid_metros")
        _counts(row, FUNNEL_FIELDS)

    languages = record["languages"]
    if not isinstance(languages, list):
        _fail("invalid_languages")
    seen = set()
    for row in languages:
        if not isinstance(row, dict) or set(row) != {"language", "origin", *LANGUAGE_FIELDS}:
            _fail("invalid_languages")
        if not isinstance(row["language"], str) or not LANGUAGE.match(row["language"]):
            _fail("invalid_languages")
        if row["origin"] not in ORIGINS or (row["language"], row["origin"]) in seen:
            _fail("invalid_languages")
        seen.add((row["language"], row["origin"]))
        _counts(row, LANGUAGE_FIELDS)
    return record
