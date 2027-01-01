"""Public numbers of an accepted analytics run: the schema both sides share.

The analytics job (``analytics/scripts/public_numbers.py``) builds this record
after a run is accepted and stores it in private R2; ``GET /api/coverage``
serves it to the public Coverage page (#125). Both call :func:`validate`, so
the endpoint never relays an object it would not have written.

The record holds counts only: funnel counts per scope, per priority metro and
per stated service language, plus the run's times. No church rows, names,
addresses, phones, URLs or excerpts. ``visit_ready_coverage`` says which area
the counts cover: ``national`` is the published default (owner decision
2026-12-16); ``california_only`` remains valid so earlier per-run objects still
validate.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
import os
import re
from typing import Any

SCHEMA = "public_numbers_v1"
VISIT_READY_COVERAGE = "national"  # default switch position
VISIT_READY_COVERAGES = ("california_only", "national")
PREFIX = "analytics_private/v1/public_numbers"
LATEST_KEY = PREFIX + "/latest.json"
RUNS_PREFIX = PREFIX + "/runs/"
MAX_BYTES = 256 * 1024

FUNNEL_FIELDS = ("records", "in_scope", "verified_active", "verified_address",
                 "coords_ok", "visit_ready")
OPTIONAL_FUNNEL_FIELDS = ("call_first",)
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


def coverage_from_env(environ: dict | None = None) -> str:
    """The one switch shared by the dbt build and the public record writer.

    ``VISIT_READY_COVERAGE`` defaults to ``national`` (owner decision
    2026-12-16). ``california_only`` remains accepted when explicitly set.
    """
    value = (environ if environ is not None else os.environ).get("VISIT_READY_COVERAGE") or VISIT_READY_COVERAGE
    if value not in VISIT_READY_COVERAGES:
        raise InvalidPublicNumbers("invalid_visit_ready_coverage")
    return value


def _fail(reason: str) -> None:
    raise InvalidPublicNumbers(reason)


def _counts(row: dict, fields: tuple[str, ...]) -> None:
    for field in fields:
        value = row.get(field)
        if type(value) is not int or value < 0:
            _fail("invalid_count")


def _funnel_nesting(row: dict) -> None:
    """Bounds the public funnel still guarantees.

    Published visit_ready/call_first labels include bounded keeps and labels on
    rows whose clear is still held, so a label may sit on an out-of-scope or
    hidden row and exceed in_scope. The analytics writer reports that excess as
    a warning with a count. Only real nonsense fails here: negative counts, an
    in_scope larger than records, or any sub-count larger than all records.
    """
    records, in_scope = row["records"], row["in_scope"]
    if in_scope > records:
        _fail("invalid_funnel_nesting")
    for field in ("verified_active", "verified_address", "coords_ok", "visit_ready", "call_first"):
        if field in row and row[field] > records:
            _fail("invalid_funnel_nesting")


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
    if record["schema"] != SCHEMA or record["visit_ready_coverage"] not in VISIT_READY_COVERAGES:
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
    funnel_required = {"geo_scope", *FUNNEL_FIELDS}
    funnel_allowed = funnel_required | set(OPTIONAL_FUNNEL_FIELDS)
    for row in funnel:
        if not isinstance(row, dict) or not (funnel_required <= set(row) <= funnel_allowed):
            _fail("invalid_funnel")
        if not isinstance(row["geo_scope"], str) or not _SCOPE.match(row["geo_scope"]):
            _fail("invalid_funnel")
        if row["geo_scope"] in scopes:
            _fail("duplicate_scope")
        scopes.add(row["geo_scope"])
        _counts(row, FUNNEL_FIELDS)
        for opt in OPTIONAL_FUNNEL_FIELDS:
            if opt in row:
                _counts(row, (opt,))
        _funnel_nesting(row)
    if "national" not in scopes:
        _fail("missing_national")

    metros = record["metros"]
    if not isinstance(metros, list):
        _fail("invalid_metros")
    slugs = set()
    metro_required = {"slug", "name", "rank", *FUNNEL_FIELDS}
    metro_allowed = metro_required | set(OPTIONAL_FUNNEL_FIELDS)
    for row in metros:
        if not isinstance(row, dict) or not (metro_required <= set(row) <= metro_allowed):
            _fail("invalid_metros")
        if not isinstance(row["slug"], str) or not _SLUG.match(row["slug"]) or row["slug"] in slugs:
            _fail("invalid_metros")
        slugs.add(row["slug"])
        if not isinstance(row["name"], str) or not 0 < len(row["name"]) <= 120:
            _fail("invalid_metros")
        if type(row["rank"]) is not int or row["rank"] <= 0:
            _fail("invalid_metros")
        _counts(row, FUNNEL_FIELDS)
        for opt in OPTIONAL_FUNNEL_FIELDS:
            if opt in row:
                _counts(row, (opt,))
        _funnel_nesting(row)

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


# --- Change since last week (#125) -------------------------------------------
# The page compares the latest record with the newest accepted run whose
# snapshot is 6 to 13 days older: "last week" with room for a late weekly run,
# but never a month-old figure passed off as last week's.
WEEK_MIN = timedelta(days=6)
WEEK_MAX = timedelta(days=13)
# At most this many per-run objects are read for one lookup; beyond it the
# change is reported unavailable rather than guessed from a partial read.
MAX_PREVIOUS_READS = 16


def national(record: dict) -> dict:
    return next(row for row in record["funnel"] if row["geo_scope"] == "national")


def _taken(record: dict) -> datetime:
    return datetime.fromisoformat(record["snapshot_taken_at"])


def in_previous_week(latest: dict, earlier: dict) -> bool:
    gap = _taken(latest) - _taken(earlier)
    return earlier["run_id"] != latest["run_id"] and WEEK_MIN <= gap <= WEEK_MAX


def previous_week(latest: dict, earlier_records: list[dict]) -> dict:
    """The newest validated record in last week's window, as the page shows it.

    Compares only runs with the same ``visit_ready_coverage``. When every run in
    last week's window used a different coverage (for example California-only
    before switching to national), returns ``coverage_changed`` without a
    previous count so the page never presents a scope change as weekly growth.
    """
    matches = [r for r in earlier_records if in_previous_week(latest, r)]
    if not matches:
        return {"status": "none"}
    same_coverage = [
        r for r in matches
        if r["visit_ready_coverage"] == latest["visit_ready_coverage"]
    ]
    if not same_coverage:
        best = max(matches, key=_taken)
        return {
            "status": "coverage_changed",
            "run_id": best["run_id"],
            "as_of_date": best["as_of_date"],
            "snapshot_taken_at": best["snapshot_taken_at"],
            "visit_ready_coverage": best["visit_ready_coverage"],
        }
    best = max(same_coverage, key=_taken)
    return {"status": "found", "run_id": best["run_id"], "as_of_date": best["as_of_date"],
            "snapshot_taken_at": best["snapshot_taken_at"],
            "visit_ready": national(best)["visit_ready"],
            "visit_ready_coverage": best["visit_ready_coverage"]}
