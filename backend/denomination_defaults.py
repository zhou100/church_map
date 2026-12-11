"""Denomination defaults (#133): what churches of a family *generally* hold.

``backend/data/denomination_defaults.json`` is the mapping table. The detail
API returns :func:`defaults_for` as ``denomination_defaults``, which the
profile shows under "Inferred from denomination", never as the church's own
statement. Not used for fit, ranking, filters or scope (AGENTS: theology is
not inferred from a denomination for any decision; this is display context
the owner asked for, labelled as inference).

Only the directory or verified tradition is used (``display_tradition``, then
``denomination``), never the extractor's reading of a website. A label with
no family (``Christian``, ``Evangelical``, ``Protestant``, non-Christian
labels) returns None: unknown stays unknown.
"""
from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path
import re
from typing import Any, Mapping

DATA_PATH = Path(__file__).resolve().parent / "data" / "denomination_defaults.json"
BASIS_LABEL = "Inferred from denomination"


def _norm(text: Any) -> str:
    return " " + re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip() + " "


@lru_cache(maxsize=1)
def _families() -> tuple[dict[str, Any], ...]:
    payload = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    out = []
    for fam in payload["families"]:
        out.append({
            **fam,
            "_patterns": tuple(_norm(p) for p in fam["patterns"]),
            "_exclude": tuple(_norm(p) for p in fam.get("exclude") or []),
        })
    return tuple(out)


def family_for(denomination: Any) -> dict[str, Any] | None:
    text = _norm(denomination)
    if not text.strip():
        return None
    for fam in _families():
        if any(p in text for p in fam["_exclude"]):
            continue
        if any(p in text for p in fam["_patterns"]):
            return fam
    return None


def defaults_for(church: Mapping[str, Any]) -> dict[str, Any] | None:
    """The block the detail API returns, or None when the tradition is unknown."""
    source = church.get("display_tradition") or church.get("denomination")
    fam = family_for(source)
    if fam is None:
        return None
    return {
        "family": fam["key"],
        "label": fam["label"],
        "from_denomination": str(source).strip(),
        "basis": BASIS_LABEL,
        "traits": [dict(t) for t in fam["traits"]],
    }
