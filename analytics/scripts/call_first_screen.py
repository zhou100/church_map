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

import csv
import hashlib
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

CALL_FIRST_MIN_YEAR = 2023

# Benign negative phrases that must not trip the conflict/closure screen.
_NEGATED_NOTE_RE = re.compile(
    r"\b(?:no\s+conflicts?|no\s+closure|not\s+(?:closed|merged|dissolved|disbanded|a\s+duplicate|duplicate))\b",
    re.I,
)

# Notes indicating a conflict, closure, merge, duplicate, or wrong entity.
CONFLICT_OR_CLOSURE_RE = re.compile(
    r"\b(?:different\s+church|closed|merged|dissolved|disbanded|"
    r"duplicate|wrong\s+entity|not\s+proven|permanently\s+closed|shut\s+down|"
    r"ceased|no\s+longer\s+meet\w*|defunct|"
    # S5 first-label screening: a known merger/successor/rename flag whose
    # identity is only an address match, or an explicit congregation closure/move.
    r"merger\s*/\s*successor(?:\s*/\s*rename)?|identity\s+link\s+not\s+asserted|"
    r"successor\s+(?:page|church|congregation)|"
    r"(?:church|congregation|campus|they|we)\s+(?:is|are|was|were|has|have|had)?\s*"
    r"(?:now\s+)?(?:permanently\s+)?(?:closed|merged|moved|relocated|relocating))\b",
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

_MONTHS_RE = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|"
    r"ene(?:ro)?|febrero|marzo|abr(?:il)?|mayo|junio|julio|ago(?:sto)?|"
    r"septiembre|octubre|noviembre|diciembre"
)

# Historical/founding phrases masked before scanning live-page dates so a
# church's founding year never flags an otherwise undated or active site.
_FOUNDING_DATE_RE = re.compile(
    rf"\b(?:founded|established|est\.?|since|organized|chartered|built|dedicated|"
    rf"incorporated|constituted|planted|started|began|formed|born|died)\s+"
    rf"(?:on\s+|in\s+)?(?:(?:{_MONTHS_RE})\.?\s+\d{{1,2}},?\s*|(?:{_MONTHS_RE})\.?\s+|"
    rf"\d{{1,2}}\s+(?:{_MONTHS_RE})\.?\s+|\d{{1,2}}/\d{{1,2}}/)?(19\d{{2}}|20\d{{2}})\b",
    re.I,
)

_LIVE_DATE_PATTERNS = (
    re.compile(rf"\b(?:{_MONTHS_RE})\.?\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+(19\d{{2}}|20\d{{2}})\b", re.I),
    re.compile(rf"\b(?:{_MONTHS_RE})\.?,?\s+(19\d{{2}}|20\d{{2}})\b", re.I),
    re.compile(rf"\b\d{{1,2}}(?:st|nd|rd|th)?\s+(?:{_MONTHS_RE})\.?,?\s+(19\d{{2}}|20\d{{2}})\b", re.I),
    re.compile(r"\b(19\d{2}|20\d{2})-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])\b"),
    re.compile(r"\b(?:0?[1-9]|1[0-2])/(?:0?[1-9]|[12]\d|3[01])/(19\d{2}|20\d{2})\b"),
    re.compile(r"(19\d{2}|20\d{2})\s*年\s*(?:0?[1-9]|1[0-2])\s*月"),
    re.compile(r"(19\d{2}|20\d{2})\s*년\s*(?:0?[1-9]|1[0-2])\s*월"),
)

_COPYRIGHT_BEFORE_LIVE_RE = re.compile(
    r"\b(19\d{2}|20\d{2})\b[^.;\n]{0,25}?(?:©|\bcopyright\b|\ball\s+rights\s+reserved\b)",
    re.I,
)

_BARE_TIME_RE = re.compile(r"(?<!\d)(\d{1,2}:\d{2})(?!\d)")

RECEIPT_FILENAME = "call_first_live.csv"
RECEIPT_COLS = (
    "subject_type",
    "subject_id",
    "fingerprint",
    "verdict",
    "address_ok",
    "service_ok",
    "newest_year",
    "address_http_status",
    "service_http_status",
    "checked_at",
    "last_attempt_at",
)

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


_DIR_WORD = r"(?:north|south|east|west|northeast|northwest|southeast|southwest|ne|nw|se|sw|n|s|e|w)"
_ADDRESS_DIRECTION_RE = re.compile(
    r"\b(\d+[A-Za-z]?)\s+((?:" + _DIR_WORD + r"\.?\s+)?"
    r"[A-Za-z0-9.'-]+(?:\s+[A-Za-z0-9.'-]+){0,5}?\s+"
    r"(?:street|st|avenue|ave|av|road|rd|drive|dr|boulevard|blvd|lane|ln|way|"
    r"court|ct|place|pl|circle|cir|highway|hwy|parkway|pkwy|terrace|ter|trail|trl)\.?"
    r"(?:\s+" + _DIR_WORD + r")?)\b",
    re.I,
)


def _direction_conflict_in_notes(notes: str) -> bool:
    """True when notes record the same house/street twice with different directions.

    "14619 28th St SE" and "14619 28th St NE" are different streets (S4); a
    conflict that turns only on that direction word is unresolved, not a match.
    """
    try:
        from muse_handoff.validate_returns import (  # type: ignore
            STREET_DIRECTION, STREET_SUFFIX, street_tokens,
        )
    except Exception:  # pragma: no cover - direct script import path
        try:
            from validate_returns import STREET_DIRECTION, STREET_SUFFIX, street_tokens  # type: ignore
        except Exception:
            return False
    seen: dict[tuple, set[str]] = {}
    for m in _ADDRESS_DIRECTION_RE.finditer(notes or ""):
        text = m.group(0)
        toks = street_tokens(text)
        if len(toks) < 3:
            continue
        # The first token is the house number; find the final direction token.
        dir_tok = None
        for tok in reversed(toks[1:]):
            if tok in STREET_DIRECTION.values():
                dir_tok = tok
                break
        if dir_tok is None:
            continue
        rest = [t for t in toks[1:] if t not in STREET_DIRECTION.values()]
        suffix = next((t for t in reversed(rest) if t in STREET_SUFFIX.values()), None)
        name = tuple(t for t in rest if t != suffix)
        key = (toks[0], name, suffix or "")
        seen.setdefault(key, set()).add(dir_tok)
    return any(len(v) > 1 for v in seen.values())


def has_conflict_or_closure_note(notes: str) -> bool:
    cleaned = _NEGATED_NOTE_RE.sub("", notes or "")
    return bool(CONFLICT_OR_CLOSURE_RE.search(cleaned)) or _direction_conflict_in_notes(notes)


def is_pre_2023_stale(notes: str, excerpts: str = "") -> bool:
    """True when the site's latest date or copyright is before 2023.

    If notes report a latest/newest date of 2023 or later, an older copyright
    notice does not mark the site stale. Year ranges like "© 2015-2024" take
    the highest year in the clause.
    """
    notes_text = notes or ""
    # Old Facebook dates in notes must not make a current own website stale: keep
    # every date/copyright year found and judge by the newest one (R6).
    years = [int(y) for y in LATEST_DATE_YEAR_RE.findall(notes_text)]
    combined = f"{notes_text}\n{excerpts or ''}"
    for match in _COPYRIGHT_AFTER_RE.finditer(combined):
        years.extend(int(y) for y in _YEAR_RE.findall(match.group(0)))
    for year in _COPYRIGHT_BEFORE_RE.findall(combined):
        years.append(int(year))
    if not years:
        return False
    return max(years) < CALL_FIRST_MIN_YEAR


def call_first_screen_flags(row: Mapping[str, str]) -> dict[str, str]:
    """Boolean seed flags ('true'/'false') for one raw Muse return row."""
    notes = row.get("notes") or ""
    excerpts = "\n".join(row.get(col) or "" for col in EXCERPT_COLUMNS if row.get(col))
    return {
        "call_first_note_blocked": "true" if has_conflict_or_closure_note(notes) else "false",
        "call_first_pre2023_stale": "true" if is_pre_2023_stale(notes, excerpts) else "false",
    }


def _norm_fp_part(value: object) -> str:
    return " ".join(str(value or "").split())


def call_first_live_fingerprint(
    street_address: object,
    service_times: object,
    address_source_url: object,
    service_source_url: object,
) -> str:
    """SHA-256 binding a live-page receipt to the exact verified facts and URLs.

    Returns '' if any of the four required inputs is blank so no receipt matches.
    """
    parts = (
        _norm_fp_part(street_address),
        _norm_fp_part(service_times),
        _norm_fp_part(address_source_url),
        _norm_fp_part(service_source_url),
    )
    if not all(parts):
        return ""
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def live_page_newest_year(text: str, *, max_year: int | None = None) -> int | None:
    """Return the newest explicit calendar date or copyright year on a live page.

    Founding/established phrases are masked so a church's founding year does not
    brand an otherwise undated page as stale. Returns None when no date or
    copyright year appears on the page.
    """
    if not text:
        return None
    upper = max_year if max_year is not None else datetime.now(timezone.utc).year + 1
    cleaned = _FOUNDING_DATE_RE.sub(" ", text)
    years: list[int] = []
    for pattern in _LIVE_DATE_PATTERNS:
        for match in pattern.finditer(cleaned):
            year = int(match.group(1))
            if 1900 <= year <= upper:
                years.append(year)
    for match in _COPYRIGHT_AFTER_RE.finditer(cleaned):
        for raw in _YEAR_RE.findall(match.group(0)):
            year = int(raw)
            if 1900 <= year <= upper:
                years.append(year)
    for match in _COPYRIGHT_BEFORE_LIVE_RE.finditer(cleaned):
        year = int(match.group(1))
        if 1900 <= year <= upper:
            years.append(year)
    return max(years) if years else None


def bare_clock_times(text: str) -> set[str]:
    """Normalized bare HH:MM tokens (e.g. '09:30' -> '9:30') for schedules without AM/PM."""
    return {m.group(1).lstrip("0") or "0:00" for m in _BARE_TIME_RE.finditer(text or "")}


def load_call_first_receipts(path: Path) -> dict[tuple[str, str], dict[str, str]]:
    """Load call-first live-page receipts keyed by (subject_type, subject_id).

    Returns {} when the receipt file does not exist yet.
    """
    if not path.is_file():
        return {}
    out: dict[tuple[str, str], dict[str, str]] = {}
    with path.open(encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            stype = (row.get("subject_type") or "").strip()
            sid = (row.get("subject_id") or "").strip()
            if stype and sid:
                out[(stype, sid)] = {col: (row.get(col) or "").strip() for col in RECEIPT_COLS}
    return out


def call_first_live_flags(
    subject_type: str,
    subject_id: str,
    row: Mapping[str, object],
    receipts: Mapping[tuple[str, str], Mapping[str, str]] | None,
) -> dict[str, str]:
    """Return ('call_first_live_verified', 'call_first_live_checked_at') for one seed row.

    Only a receipt whose verdict is 'verified' and whose SHA-256 fingerprint
    matches the current sanitized street address, service times, and cited URLs
    sets call_first_live_verified='true'. Freshness (max age) is checked in dbt
    against as_of_date.
    """
    default = {"call_first_live_verified": "false", "call_first_live_checked_at": ""}
    if not receipts:
        return default
    rec = receipts.get((subject_type, str(subject_id)))
    if not rec or rec.get("verdict") != "verified":
        return default
    checked_at = (rec.get("checked_at") or "").strip()
    if not checked_at:
        return default
    fp = call_first_live_fingerprint(
        row.get("street_address"),
        row.get("service_times_verbatim"),
        row.get("address_source_url"),
        row.get("service_source_url"),
    )
    if not fp or rec.get("fingerprint") != fp:
        return default
    return {"call_first_live_verified": "true", "call_first_live_checked_at": checked_at}
