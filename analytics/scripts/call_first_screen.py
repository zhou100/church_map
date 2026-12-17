"""Screening rules and feature flag for the "call first" group (Proposal 3).

Keeps call-first screening logic out of build_seeds.py so edits to shared files
stay minimal. Evaluates raw Muse return rows (notes and excerpts) into two
boolean seed flags — no private text enters any seed or public output:

  * call_first_note_blocked: notes mention a conflict, closure, merge,
    dissolution, duplicate, wrong entity, or unproven identity.
  * call_first_pre2023_stale: the latest stated date or copyright year is
    before 2023 (with no 2023+ latest date overriding it).

The feature setting CALL_FIRST_ENABLED is OFF by default so publishing and
public counts stay unchanged until the owner flips it on.
"""
from __future__ import annotations

import os
import re
from typing import Mapping

CALL_FIRST_MIN_YEAR = 2023

# Benign negative phrases that must not trip the conflict/closure screen.
_NEGATED_NOTE_RE = re.compile(
    r"\b(?:no\s+conflicts?|no\s+closure|not\s+(?:closed|merged|dissolved|disbanded|a\s+duplicate|duplicate))\b",
    re.I,
)

# Notes indicating a conflict, closure, merge, duplicate, or wrong entity.
CONFLICT_OR_CLOSURE_RE = re.compile(
    r"\b(?:conflict|different\s+church|closed|merged|dissolved|disbanded|"
    r"duplicate|wrong\s+entity|not\s+proven|permanently\s+closed|shut\s+down|"
    r"ceased|no\s+longer\s+meet\w*|defunct)\b",
    re.I,
)

# Explicit latest/newest date statements recorded in Muse notes.
LATEST_DATE_YEAR_RE = re.compile(
    r"\b(?:newest|latest|most\s+recent|last\s+updated|last\s+post(?:ed)?)"
    r"\s*(?:date(?:\s+seen)?)?\s*(?:=|:|is|was|in|from)?\s*"
    r"(?:[a-z]+\.?\s+\d{1,2},?\s*|\d{1,2}\s+[a-z]+\.?\s+)?(19\d{2}|20\d{2})\b",
    re.I,
)

# Copyright clauses such as "© 2019", "copyright 2012-2021", "copyright only (2020)".
_COPYRIGHT_AFTER_RE = re.compile(
    r"(?:©|&copy;|\bcopyright\b|\(c\))[^.;\n]{0,50}",
    re.I,
)
_COPYRIGHT_BEFORE_RE = re.compile(
    r"\b(19\d{2}|20\d{2})\b[^.;\n]{0,20}?(?:©|\bcopyright\b)",
    re.I,
)
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")

EXCERPT_COLUMNS = (
    "status_excerpt",
    "address_excerpt",
    "service_excerpt",
    "phone_excerpt",
    "kids_excerpt",
    "excerpt",
)


def call_first_enabled_from_env(environ: Mapping[str, str] | None = None) -> bool:
    """Return True only when CALL_FIRST_ENABLED is explicitly enabled.

    OFF by default. Accepts empty/false/0 (off) and true/1 (on); raises
    ValueError on any other string so typos fail closed.
    """
    raw = (environ if environ is not None else os.environ).get("CALL_FIRST_ENABLED")
    if raw is None or not str(raw).strip():
        return False
    norm = str(raw).strip().lower()
    if norm in ("false", "0"):
        return False
    if norm in ("true", "1"):
        return True
    raise ValueError("invalid_call_first_enabled")


def has_conflict_or_closure_note(notes: str) -> bool:
    cleaned = _NEGATED_NOTE_RE.sub("", notes or "")
    return bool(CONFLICT_OR_CLOSURE_RE.search(cleaned))


def is_pre_2023_stale(notes: str, excerpts: str = "") -> bool:
    """True when the site's latest date or copyright is before 2023.

    If notes report a latest/newest date of 2023 or later, an older copyright
    notice does not mark the site stale. Year ranges like "© 2015-2024" take
    the highest year in the clause.
    """
    notes_text = notes or ""
    date_years = [int(y) for y in LATEST_DATE_YEAR_RE.findall(notes_text)]
    if date_years:
        return max(date_years) < CALL_FIRST_MIN_YEAR

    combined = f"{notes_text}\n{excerpts or ''}"
    copyright_years: list[int] = []
    for match in _COPYRIGHT_AFTER_RE.finditer(combined):
        copyright_years.extend(int(y) for y in _YEAR_RE.findall(match.group(0)))
    for year in _COPYRIGHT_BEFORE_RE.findall(combined):
        copyright_years.append(int(year))
    if copyright_years:
        return max(copyright_years) < CALL_FIRST_MIN_YEAR
    return False


def call_first_screen_flags(row: Mapping[str, str]) -> dict[str, str]:
    """Boolean seed flags ('true'/'false') for one raw Muse return row."""
    notes = row.get("notes") or ""
    excerpts = "\n".join(row.get(col) or "" for col in EXCERPT_COLUMNS if row.get(col))
    return {
        "call_first_note_blocked": "true" if has_conflict_or_closure_note(notes) else "false",
        "call_first_pre2023_stale": "true" if is_pre_2023_stale(notes, excerpts) else "false",
    }
