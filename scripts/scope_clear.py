"""The Clear test for a scope label that would hide a visible church.

A visible church is shown on the public site while its scope is NULL, in_scope,
in_scope_labeled or pending. When a publish plan would move one of those churches
to duplicate, not_a_congregation or out_of_scope, this module decides whether the
record is Clear enough to keep the hidden label in the held list for a person to
approve. Everything else becomes pending, which stays visible.

The test uses the same criteria as the 928-row decision sheet:

* Muse status is settled (active or closed, never unresolved);
* the Muse notes raise no doubt;
* a primary source (own site or denomination) supports the record; and
* for a duplicate, the kept record is still visible and matches on name or
  address plus phone, website or street.

Clear rows keep their hidden label but are marked held; they never publish
automatically. A failed row is proposed as pending instead. When a duplicate and
its kept record would both be hidden, the kept record is never left as an
automatically hidden row: it is either pending (visible) or held.
"""
from __future__ import annotations

import csv
import re
from pathlib import Path

HIDDEN_SCOPE = frozenset({"duplicate", "not_a_congregation", "out_of_scope"})
VISIBLE_SCOPE = frozenset({"", "in_scope", "in_scope_labeled", "pending"})
PRIMARY_SOURCE_TYPES = frozenset({"own_site", "denomination"})
SETTLED_STATUSES = frozenset({"active", "closed"})
HELD_REASON = "scope_clear_held"

# Doubt markers from the decision sheet. A note containing any of these is not
# settled enough for a person to leave the church hidden without a review.
DOUBT_TERMS = (
    "identity flag", "identity uncertainty", "identity with", "identity conflict",
    "not settled", "entity classification", "entity question", "needs ruling",
    "needs a ruling", "ruling needed", "ruling requested", "flag for intake",
    "flagged for intake ruling", "flag: entity_type", "flag entity_type",
    "entity_type for map-only", "entity_type flagged", "entity_type interpretation",
    "entity_type religious_house needs", "ruling flag: whether", "ruling flag: entity",
    "ruling flag: office", "ruling flags: entity", "ruling flag: record name",
    "ruling flag: merger", "merger/successor", "merger, successor",
    "rename and successor", "rename pattern", "successor pattern",
    "duplicate inference needs", "possible duplicate", "likely duplicate",
    "likely same", "appears to duplicate", "appears to be", "probable", "uncertain",
    "not proven", "unproven", "unresolved", "not resolved", "future-dated",
    "status rests on", "no source opened settles", "only map", "map-only",
    "name suggests", "name indicates", "ruling flag: duplicate", "flag duplicate",
    "duplicate flag", "duplicate-row status handling",
)


def label(value):
    return "" if value is None else str(value).strip()


def is_visible(value):
    return label(value) in VISIBLE_SCOPE


def is_hidden(value):
    return label(value) in HIDDEN_SCOPE


def settled_status(value):
    return str(value or "").strip().casefold() in SETTLED_STATUSES


def notes_raise_doubt(notes):
    """True when notes are missing or carry an unresolved-doubt marker."""
    if notes is None or not str(notes).strip():
        return True
    text = str(notes).casefold()
    return any(term in text for term in DOUBT_TERMS)


def has_primary_source(evidence):
    def primary(url_key, type_key):
        url = str((evidence or {}).get(url_key) or "").strip()
        kind = str((evidence or {}).get(type_key) or "").strip().casefold()
        return bool(url) and kind in PRIMARY_SOURCE_TYPES

    return primary("status_source_url", "status_source_type") or primary(
        "address_source_url", "address_source_type")


def _norm(value):
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def _digits(value):
    digits = re.sub(r"\D", "", str(value or ""))
    return digits[-10:] if len(digits) >= 10 else ""


def _website_host(value):
    text = str(value or "").strip().lower()
    text = re.sub(r"^https?://", "", text)
    text = re.sub(r"^www\.", "", text)
    return text.split("/")[0]


def _integer(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def duplicate_kept_visible(target_current, target_id, target_in_moving):
    """The kept record exists, is visible today, and is not itself being hidden."""
    if target_current is None or target_id is None or target_in_moving:
        return False
    return is_visible(target_current.get("scope_status"))


def duplicate_matches(source_current, evidence, target_current):
    """Name or address plus phone, website or street must match the kept record."""
    if not target_current:
        return False
    source_current = source_current or {}
    evidence = evidence or {}
    names = [source_current.get("name"), evidence.get("current_name")]
    addresses = [source_current.get("address"), evidence.get("street_address")]
    phones = [source_current.get("phone"), evidence.get("phone")]
    websites = [source_current.get("website"), evidence.get("official_url")]
    name_same = any(_norm(x) and _norm(x) == _norm(target_current.get("name")) for x in names)
    address_same = any(_norm(x) and _norm(x) == _norm(target_current.get("address")) for x in addresses)
    phone_match = any(_digits(x) and _digits(x) == _digits(target_current.get("phone")) for x in phones)
    website_match = any(_website_host(x) and _website_host(x) == _website_host(target_current.get("website"))
                        for x in websites)
    return (name_same or address_same) and (phone_match or website_match or address_same)


def is_clear(evidence, label_value, source_current, target_current=None, target_in_moving=False):
    """The Clear test for one proposed visible->hidden transition."""
    evidence = evidence or {}
    if not settled_status(evidence.get("muse_status")):
        return False
    if notes_raise_doubt(evidence.get("notes")):
        return False
    if not has_primary_source(evidence):
        return False
    if label(label_value) == "duplicate":
        target_id = _integer(evidence.get("duplicate_of_church_id"))
        if not duplicate_kept_visible(target_current, target_id, target_in_moving):
            return False
        if not duplicate_matches(source_current, evidence, target_current):
            return False
    return True


def evidence_from_rows(rows, returns_dir):
    """Join the analytics verdict rows with the raw Muse notes by source_file.

    Raw returns are only read; nothing is written. Missing files/rows leave notes
    unset, which fails the Clear test closed.
    """
    returns_dir = Path(returns_dir)
    cache = {}
    out = {}
    for row in rows:
        cid = _integer(row.get("church_id"))
        if cid is None:
            continue
        notes = None
        source_file = str(row.get("source_file") or "").strip()
        if source_file:
            if source_file not in cache:
                path = returns_dir / source_file
                try:
                    with path.open(newline="", encoding="utf-8-sig") as fh:
                        cache[source_file] = {
                            str(item.get("church_id")): item for item in csv.DictReader(fh)
                            if item.get("church_id") is not None
                        }
                except OSError:
                    cache[source_file] = {}
            raw = cache[source_file].get(str(cid))
            if raw is not None:
                notes = raw.get("notes")
        out[cid] = {
            "muse_status": row.get("muse_status"),
            "status_source_type": row.get("status_source_type"),
            "status_source_url": row.get("status_source_url"),
            "address_source_type": row.get("address_source_type"),
            "address_source_url": row.get("address_source_url"),
            "duplicate_of_church_id": row.get("duplicate_of_church_id"),
            "current_name": row.get("current_name"),
            "street_address": row.get("street_address"),
            "phone": row.get("phone"),
            "official_url": row.get("official_url"),
            "notes": notes,
        }
    return out


def _copy_entry(entry):
    return {**entry, "changes": list(entry.get("changes") or [])}


def apply_scope_clear(plan, evidence_by_church, production_by_id):
    """Apply the Clear test to a publisher plan.

    Returns the rewritten plan plus the held and pending lists. Only entries
    that move a currently visible church to a hidden label are tested. Entries
    whose proposed pending label already equals production are removed as no-ops.
    """
    production_by_id = production_by_id or {}
    evidence_by_church = evidence_by_church or {}
    moving = set()
    candidates = []
    for index, entry in enumerate(plan):
        if entry.get("kind") != "update":
            continue
        changes = entry.get("changes") or []
        scope_at = next((i for i, change in enumerate(changes) if change and change[0] == "scope_status"), None)
        if scope_at is None:
            continue
        change = changes[scope_at]
        old_label, new_label = label(change[2]), label(change[3])
        if is_visible(old_label) and is_hidden(new_label):
            church_id = entry.get("church_id")
            moving.add(church_id)
            candidates.append((index, scope_at, church_id, old_label, new_label, entry, change))

    rewritten = []
    held = []
    pending = []
    removed_noop = 0
    candidate_by_index = {item[0]: item for item in candidates}
    for index, entry in enumerate(plan):
        match = candidate_by_index.get(index)
        if match is None:
            rewritten.append(entry)
            continue
        _, scope_at, church_id, old_label, new_label, _, change = match
        current = production_by_id.get(church_id) or entry.get("current") or {}
        source_current = current
        evidence = evidence_by_church.get(church_id) or {}
        target_id = _integer(evidence.get("duplicate_of_church_id"))
        target_current = production_by_id.get(target_id) if target_id is not None else None
        clear = is_clear(
            evidence, new_label, source_current,
            target_current=target_current,
            target_in_moving=target_id in moving if target_id is not None else False,
        )
        if clear:
            copy = _copy_entry(entry)
            copy["held_reason"] = HELD_REASON
            rewritten.append(copy)
            held.append({
                "subject": entry.get("subject"),
                "church_id": church_id,
                "label": new_label,
                "reason": HELD_REASON,
            })
            continue

        pending.append({
            "subject": entry.get("subject"),
            "church_id": church_id,
            "from_label": label(current.get("scope_status")) or old_label,
            "label": new_label,
            "reason": "scope_clear_failed",
            "already_pending": old_label == "pending",
        })
        if old_label == "pending":
            changes = [c for i, c in enumerate(entry.get("changes") or []) if i != scope_at]
            if changes:
                copy = _copy_entry(entry)
                copy["changes"] = changes
                rewritten.append(copy)
            else:
                removed_noop += 1
            continue
        copy = _copy_entry(entry)
        replacement = list(change)
        replacement[3] = "pending"
        copy["changes"][scope_at] = tuple(replacement) if isinstance(change, tuple) else replacement
        if isinstance(entry.get("row"), dict):
            copy["row"] = {**entry["row"], "scope_status": "pending"}
        rewritten.append(copy)

    return {
        "plan": rewritten,
        "held": held,
        "pending": pending,
        "removed_noop": removed_noop,
        "counts": {
            "tested": len(candidates),
            "held": len(held),
            "pending": len(pending),
            "pending_changed": len(pending) - sum(1 for row in pending if row["already_pending"]),
            "already_pending": sum(1 for row in pending if row["already_pending"]),
            "removed_noop": removed_noop,
        },
    }
