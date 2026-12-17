"""Publishing helpers for ``readiness_status`` ("call first" / "visit ready").

Kept in its own module so edits to ``scripts/publish_gate.py``,
``scripts/publish_verified.py``, and ``scripts/publish_approved.py`` stay small.

Allowed ``readiness_status`` writes:
  * ``fill``:    blank -> 'call_first' | 'visit_ready'
  * ``replace``: 'call_first' <-> 'visit_ready' (updates only)
  * ``clear``:   'call_first' | 'visit_ready' -> blank/None (updates only)

Every other value or action is rejected as ``invalid_change`` by the gate.
Rows whose only change is a valid ``readiness_status`` write are exempt from
``FACT_ROW_LIMIT`` (200) so the initial bulk fill and status moves never stall
routine publishing.
"""
from __future__ import annotations

from typing import Mapping, Sequence

READINESS_FIELD = "readiness_status"
READINESS_VALUES = frozenset({"call_first", "visit_ready"})


def _is_blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def is_readiness_transition(change: Sequence[object], *, kind: str = "update") -> bool:
    """True when ``change`` is an explicitly allowed ``readiness_status`` write."""
    if len(change) != 4:
        return False
    field, action, old, new = change
    if field != READINESS_FIELD:
        return False
    if kind == "insert":
        return action == "fill" and _is_blank(old) and new in READINESS_VALUES
    if kind != "update":
        return False
    if action == "fill":
        return _is_blank(old) and new in READINESS_VALUES
    if action == "replace":
        return old in READINESS_VALUES and new in READINESS_VALUES and old != new
    if action == "clear":
        return old in READINESS_VALUES and _is_blank(new)
    return False


def is_readiness_only_row(entry: Mapping[str, object]) -> bool:
    """True when an update entry writes only allowed ``readiness_status`` change(s)."""
    if entry.get("kind") != "update":
        return False
    changes = entry.get("changes") or []
    return bool(changes) and all(is_readiness_transition(c, kind="update") for c in changes)
