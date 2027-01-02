"""Publishing helpers for ``readiness_status`` ("call first" / "visit ready").

Kept in its own module so edits to ``scripts/publish_gate.py``,
``scripts/publish_verified.py``, and ``scripts/publish_approved.py`` stay small.

Allowed ``readiness_status`` writes:
  * ``fill``:    blank -> 'call_first' | 'visit_ready'
  * ``replace``: 'call_first' <-> 'visit_ready' (updates only)
  * ``clear``:   'call_first' | 'visit_ready' -> blank/None (updates only).
                 A label whose own conditions no longer hold is cleared; positive
                 reasons (closed/out_of_scope/duplicate) are recorded separately
                 so their removals have their own 200-row limit.

Every other value or action is rejected as ``invalid_change`` by the gate.
Rows whose only change is a valid ``readiness_status`` write are exempt from
``FACT_ROW_LIMIT`` (200) so the initial bulk fill never stalls routine
publishing. The gate applies separate 200-row limits to ordinary downgrades/
clears, positive removals (closed/out-of-scope/duplicate), and upgrades of
existing churches; a new church's first label is an insert and stays a routine
section A insert row rather than an upgrade. Over a limit those rows are held
and reported for manual review/publish.
"""
from __future__ import annotations

from typing import Mapping, Sequence

READINESS_FIELD = "readiness_status"
READINESS_CLEAR_REASON_FIELD = "readiness_clear_reason"
READINESS_VALUES = frozenset({"call_first", "visit_ready"})
HIDDEN_SCOPE_STATUSES = frozenset({"out_of_scope", "not_a_congregation", "duplicate"})
POSITIVE_CLEAR_REASONS = frozenset({"closed", "out_of_scope", "not_a_congregation", "duplicate"})
READINESS_DOWNGRADE_LIMIT = 200
READINESS_REMOVE_LIMIT = 200
READINESS_UPGRADE_LIMIT = 200
READINESS_AUTO_LIMIT = READINESS_UPGRADE_LIMIT
READINESS_DOWNGRADE_REASON = "readiness_downgrade_limit"
READINESS_REMOVE_REASON = "readiness_remove_limit"
READINESS_UPGRADE_REASON = "readiness_upgrade_limit"


def _is_blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def positive_clear_reason(row: Mapping[str, object] | None) -> str | None:
    """Return the positive reason to clear ``call_first``, or None if none applies."""
    if not row:
        return None
    explicit = row.get(READINESS_CLEAR_REASON_FIELD)
    if isinstance(explicit, str) and explicit.strip() in POSITIVE_CLEAR_REASONS:
        return explicit.strip()
    if str(row.get("muse_status") or "").strip() == "closed":
        return "closed"
    scope = row.get("scope_status")
    if isinstance(scope, str) and scope.strip() in HIDDEN_SCOPE_STATUSES:
        return scope.strip()
    return None


def can_clear_readiness(old: object, desired: Mapping[str, object] | None) -> bool:
    """Whether ``old`` readiness_status may be cleared to NULL.

    A keep stays until a check passes or an R7 removal reason is confirmed; B3
    never clears a kept label for age (it joins mart_readiness_expired instead).
    A visit_ready that no longer qualifies, or a call_first whose own conditions
    no longer hold, is cleared (or falls back to call_first when it qualifies).
    ``positive_clear_reason`` is still used to separate closed, out-of-scope and
    duplicate removals into their own limit.
    """
    return old in READINESS_VALUES


def is_readiness_transition(
    change: Sequence[object],
    *,
    kind: str = "update",
    row: Mapping[str, object] | None = None,
) -> bool:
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
        if old not in READINESS_VALUES or not _is_blank(new):
            return False
        if row is not None and not can_clear_readiness(old, row):
            return False
        return True
    return False


def is_readiness_upgrade(change: Sequence[object], *, kind: str = "update") -> bool:
    """An existing church fills a blank label, or moves call_first -> visit_ready.

    A new church with its first label is an insert, not an upgrade; the caller
    passes ``kind='insert'`` and this returns False.
    """
    if kind == "insert" or len(change) != 4:
        return False
    field, action, old, new = change
    if field != READINESS_FIELD:
        return False
    if action == "fill":
        return _is_blank(old) and new in READINESS_VALUES
    return action == "replace" and old == "call_first" and new == "visit_ready"


def is_readiness_downgrade_or_clear(change: Sequence[object]) -> bool:
    """True for any clear of readiness_status or downgrade visit_ready -> call_first."""
    if len(change) != 4:
        return False
    field, action, old, new = change
    if field != READINESS_FIELD:
        return False
    if action == "clear" and old in READINESS_VALUES and _is_blank(new):
        return True
    return action == "replace" and old == "visit_ready" and new == "call_first"


def is_readiness_positive_removal(change: Sequence[object],
                                  row: Mapping[str, object] | None = None) -> bool:
    """Closed, out-of-scope or duplicate removal: its own 200-row limit."""
    if len(change) != 4:
        return False
    field, action, old, new = change
    return (field == READINESS_FIELD and action == "clear"
            and old in READINESS_VALUES and _is_blank(new)
            and positive_clear_reason(row) is not None)


def is_readiness_ordinary_downgrade_or_clear(change: Sequence[object],
                                             row: Mapping[str, object] | None = None) -> bool:
    return (is_readiness_downgrade_or_clear(change)
            and not is_readiness_positive_removal(change, row))


def has_readiness_write(entry: Mapping[str, object]) -> bool:
    """True when a plan entry or gate decision writes ``readiness_status``."""
    return any(len(c) == 4 and c[0] == READINESS_FIELD for c in (entry.get("changes") or ()))


def is_readiness_only_row(entry: Mapping[str, object]) -> bool:
    """True when an update entry writes only allowed ``readiness_status`` change(s)."""
    if entry.get("kind") != "update":
        return False
    changes = entry.get("changes") or []
    return bool(changes) and all(is_readiness_transition(c, kind="update") for c in changes)
