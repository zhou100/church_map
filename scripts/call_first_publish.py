"""Publishing helpers for ``readiness_status`` ("call first" / "visit ready").

Kept in its own module so edits to ``scripts/publish_gate.py``,
``scripts/publish_verified.py``, and ``scripts/publish_approved.py`` stay small.

Allowed ``readiness_status`` writes:
  * ``fill``:    blank -> 'call_first' | 'visit_ready'
  * ``replace``: 'call_first' <-> 'visit_ready' (updates only)
  * ``clear``:   'call_first' | 'visit_ready' -> blank/None (updates only)
                 Clearing 'call_first' requires a positive reason (closed,
                 out_of_scope, not_a_congregation, or duplicate); missing,
                 expired, or failed evidence preserves 'call_first'.

Every other value or action is rejected as ``invalid_change`` by the gate.
Rows whose only change is a valid ``readiness_status`` write are exempt from
``FACT_ROW_LIMIT`` (200) so the initial bulk fill never stalls routine
publishing. If a run would clear or downgrade more than 200 rows, the
clear/downgrade rows are held with reason ``readiness_downgrade_limit`` while
upgrade and fill rows keep their normal section-R path.
"""
from __future__ import annotations

from typing import Mapping, Sequence

READINESS_FIELD = "readiness_status"
READINESS_CLEAR_REASON_FIELD = "readiness_clear_reason"
READINESS_VALUES = frozenset({"call_first", "visit_ready"})
HIDDEN_SCOPE_STATUSES = frozenset({"out_of_scope", "not_a_congregation", "duplicate"})
POSITIVE_CLEAR_REASONS = frozenset({"closed", "out_of_scope", "not_a_congregation", "duplicate"})
READINESS_DOWNGRADE_LIMIT = 200
READINESS_AUTO_LIMIT = 200
READINESS_DOWNGRADE_REASON = "readiness_downgrade_limit"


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
    """Whether ``old`` readiness_status may be cleared to NULL given ``desired``.

    * ``visit_ready`` whose proof expired is replaced by ``call_first`` when it
      qualifies, or cleared to NULL otherwise.
    * ``call_first`` is cleared ONLY when there is a positive reason (closed,
      out_of_scope, not_a_congregation, or duplicate). Missing, expired, or
      failed evidence keeps ``call_first``.
    """
    if old == "visit_ready":
        return True
    if old == "call_first":
        return positive_clear_reason(desired) is not None
    return False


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


def has_readiness_write(entry: Mapping[str, object]) -> bool:
    """True when a plan entry or gate decision writes ``readiness_status``."""
    return any(len(c) == 4 and c[0] == READINESS_FIELD for c in (entry.get("changes") or ()))


def is_readiness_only_row(entry: Mapping[str, object]) -> bool:
    """True when an update entry writes only allowed ``readiness_status`` change(s)."""
    if entry.get("kind") != "update":
        return False
    changes = entry.get("changes") or []
    return bool(changes) and all(is_readiness_transition(c, kind="update") for c in changes)
