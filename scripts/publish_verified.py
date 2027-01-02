"""Publish the analytics sidecar's verified facts to production (plan workstream B2).

Reads two dbt marts from the analytics database and writes the production
`churches` table (migration 0006):

  * mart_publish_churches: directory churches. The D-1 scope flag, and for
    in-scope churches the facts that pass the display rule, each with its source.
  * mart_publish_new: congregations Muse found, ready for the map. Inserted with
    source = 'muse' and external_id = the candidate ref; a re-run updates them.

Dry run by default: prints a summary and writes analytics/exports/publish_diff_<run>.csv.
Nothing is written to production without --apply.

    DATABASE_URL=<production> python -m scripts.publish_verified            # dry run
    DATABASE_URL=<production> python -m scripts.publish_verified --apply
    DATABASE_URL=<production> python -m scripts.publish_verified --revert <run_id>

Write rules:
  * fill a blank freely; replace a different value only with a verified one (every
    mart value is), logging the old value in publish_log;
  * never blank a field: a NULL in the mart means "write nothing";
  * a changed address carries its city and state from the same source; if the
    source has no city, hold the row rather than show the new street beside the old
    city, and never publish a city or state change without an address change;
  * never write a Facebook URL into `website` (the crawler reads it);
  * one transaction per 50 churches; church_fact_sources gets the source of each
    written fact (no excerpts);
  * this command never hides a church visitors can see: such a row is set aside and
    counted. It needs the Clear test (scripts/publish_gate.py) and a person's
    approval by name (scripts/publish_approved.py --full-review-file).
  * a D-1 write (a `scope_status` replacement, a fill to a hiding label, or any
    `display_tradition` write) is likewise set aside and counted; it needs a
    person's approval by name. A directory church's fill from no label to a
    visible label (including `pending`) stays routine in section E and is not
    set aside here;
  * readiness status writes are limited per run: 200 ordinary downgrades/clears,
    200 positive removals (closed/out_of_scope/duplicate), and 200 upgrades of
    existing churches; a new-church insert with its first label is counted as a
    routine section A insert, not an upgrade. Every row over a limit is set aside,
    named in the output and listed in publish_set_aside_<run>.json beside the diff.

This is an out-of-band script like scripts/migrate_data.py, so it uses psycopg
directly; routers never do.
"""
from __future__ import annotations

import argparse
import collections
import csv
import datetime as dt
import math
import json
import os
import re
import sys
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from analytics.scripts.call_first_screen import call_first_enabled_from_env
from backend.db.lock_retry import with_lock_retry_sync
from scripts import scope_clear
from scripts.call_first_publish import (
    READINESS_CLEAR_REASON_FIELD,
    READINESS_DOWNGRADE_LIMIT,
    READINESS_DOWNGRADE_REASON,
    READINESS_FIELD,
    READINESS_REMOVE_LIMIT,
    READINESS_REMOVE_REASON,
    READINESS_UPGRADE_LIMIT,
    READINESS_UPGRADE_REASON,
    READINESS_VALUES,
    can_clear_readiness,
    is_readiness_downgrade_or_clear,
    is_readiness_ordinary_downgrade_or_clear,
    is_readiness_positive_removal,
    is_readiness_upgrade,
)

ROOT = Path(__file__).resolve().parents[1]
EXPORTS = ROOT / "analytics" / "exports"
ANALYTICS_URL = os.environ.get("ANALYTICS_DATABASE_URL", "postgresql://analytics@localhost:5433/churchmap_analytics")
VERIFIED_BY = "muse+recheck"
BATCH = 50

# Production column -> SQL type, for the fields this script may write.
COLUMNS = {
    "name": "text", "denomination": "text", "address": "text", "city": "text", "state": "text",
    "zip_code": "text", "phone": "text", "service_times": "text", "service_languages": "text",
    "kids_program": "text", "website": "text", "facebook_url": "text",
    "latitude": "double precision", "longitude": "double precision",
    "scope_status": "text", "display_tradition": "text", "readiness_status": "text",
    "verified_at": "timestamptz", "verified_by": "text",
}
CHURCH_FIELDS = ["scope_status", "display_tradition", "readiness_status", "address", "city", "state", "zip_code", "phone",
                 "service_times", "service_languages", "kids_program", "website", "facebook_url",
                 "latitude", "longitude"]
NEW_FIELDS = ["name", "denomination", "readiness_status", "address", "city", "state", "zip_code", "phone", "service_times",
              "service_languages", "kids_program", "website", "facebook_url", "latitude", "longitude"]
# A written fact -> the mart columns holding where it was stated.
SOURCES = {"address": "address", "phone": "phone", "service_times": "service", "kids_program": "kids"}
# A fact group carries its own check date (a carried old fact keeps its old date).
FIELD_GROUP = {"address": "address", "city": "address", "state": "address", "zip_code": "address",
               "phone": "phone", "service_times": "service", "service_languages": "service",
               "kids_program": "kids", "website": "website", "facebook_url": "facebook",
               "latitude": "address", "longitude": "address", "readiness_status": "status"}
FACTS = set(CHURCH_FIELDS) - {"scope_status", "display_tradition", "readiness_status"}
# --revert also undoes scripts/restore_denomination.py, which logs this column too.
REVERT_TYPES = COLUMNS | {"extracted_denomination": "text"}


def _blank(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _same(old, new, field: str = "") -> bool:
    """Equal for this field: phones by their last 10 digits, URLs ignoring scheme,
    www. and a trailing slash, numbers within 1e-6, text ignoring case and spacing."""
    if field == "phone":
        digits = lambda v: re.sub(r"\D", "", str(v))[-10:]
        if len(digits(old)) == 10 and digits(old) == digits(new):
            return True
    if field in ("website", "facebook_url"):
        url = lambda v: re.sub(r"^(https?://)?(www\.)?", "", str(v).strip().lower()).rstrip("/")
        if url(old) == url(new):
            return True
    if isinstance(new, float) or isinstance(old, float):
        try:
            return math.isclose(float(old), float(new), abs_tol=1e-6)
        except (TypeError, ValueError):
            return False
    norm = lambda v: " ".join(str(v).split()).casefold()
    return norm(old) == norm(new)


def _address_changes(current: dict | None, desired: dict, fields: list[str]) -> bool:
    if "address" not in fields:
        return False
    new = desired.get("address")
    if _blank(new):
        return False
    old = (current or {}).get("address")
    return _blank(old) or not _same(old, new, "address")


def plan_fields(
    current: dict | None,
    desired: dict,
    fields: list[str],
    *,
    clear_readiness: bool = False,
) -> list[tuple[str, str, object, object]]:
    """(field, action, old, new) for every field this run would write: 'fill' a blank,
    'replace' a different value. Unchanged, empty and unsafe values are skipped.

    A new address is written together with the source's city and (when different)
    state. If the source has no city, the whole row is held (no changes) rather than
    guessing it; city/state are not written without an address change.
    """
    address_changes = _address_changes(current, desired, fields)
    if address_changes and ("city" not in fields or _blank(desired.get("city"))):
        # Hold the address/contact row rather than guessing a city, but a
        # readiness_status clear is independent and still removes a label
        # whose rule no longer qualifies (R7).
        if (clear_readiness and READINESS_FIELD in fields
                and READINESS_FIELD in desired and _blank(desired.get(READINESS_FIELD))):
            old = (current or {}).get(READINESS_FIELD)
            if can_clear_readiness(old, desired):
                return [(READINESS_FIELD, "clear", old, None)]
        return []
    out = []
    for field in fields:
        if field in ("city", "state") and not address_changes:
            continue
        new = desired.get(field)
        if _blank(new):
            if clear_readiness and field == READINESS_FIELD and field in desired:
                old = (current or {}).get(field)
                if can_clear_readiness(old, desired):
                    out.append((field, "clear", old, None))
            continue  # never blank a field
        if field == "website" and "facebook.com" in str(new).lower():
            continue  # a Page goes to facebook_url, never into website
        old = (current or {}).get(field)
        if not _blank(old) and _same(old, new, field):
            continue
        out.append((field, "fill" if _blank(old) else "replace", old, new))
    return out


def _group_checked_at(row: dict, group: str):
    key = f"{group}_checked_at"
    if key in row:
        value = row.get(key)
        return None if _blank(value) else value
    return row.get("checked_at")


def _verified_at(row: dict, fields) -> object:
    """Newest own check date among the groups actually written in this row."""
    dates = []
    has_group_cols = any(f"{g}_checked_at" in row for g in
                         ("status", "address", "phone", "service", "kids", "website", "facebook"))
    for field in fields:
        group = FIELD_GROUP.get(field)
        if group:
            value = row.get(f"{group}_checked_at")
            if not _blank(value):
                dates.append(str(value))
    if dates:
        return max(dates)
    return None if has_group_cols else row.get("checked_at")


def _text(value) -> str | None:
    if value is None:
        return None
    return value.isoformat() if isinstance(value, (dt.datetime, dt.date)) else str(value)


def load_marts(con) -> tuple[list[dict], list[dict]]:
    with con.cursor(row_factory=dict_row) as cur:
        churches = cur.execute("select * from analytics.mart_publish_churches order by church_id").fetchall()
        new = cur.execute("select * from analytics.mart_publish_new order by external_id").fetchall()
    return churches, new


def readiness_source_available(con) -> bool:
    """False when the snapshot could not refresh or predates the date columns.

    The build may still run, but no readiness_status change may be planned or
    published from that snapshot. Old sidecars without the metadata column keep
    the historical default (available).
    """
    with con.cursor() as cur:
        present = cur.execute(
            "select exists (select 1 from information_schema.columns "
            "where table_schema = 'raw' and table_name = 'snapshot_meta' "
            "and column_name = 'readiness_source_available')"
        ).fetchone()[0]
        if not present:
            return True
        row = cur.execute(
            "select readiness_source_available from raw.snapshot_meta "
            "order by loaded_at desc nulls last limit 1"
        ).fetchone()
    return True if row is None or row[0] is None else bool(row[0])


def load_readiness_clear_reasons(con) -> dict[tuple[str, str], str]:
    """Positive reasons to clear call_first: closed, out_of_scope, not_a_congregation, duplicate."""
    reasons: dict[tuple[str, str], str] = {}
    with con.cursor() as cur:
        for cid, reason in cur.execute(
            "select church_id::text, readiness_clear_reason "
            "from analytics.int_call_first_readiness "
            "where readiness_clear_reason is not null"
        ).fetchall():
            reasons[("church", cid)] = reason
        for cid, reason in cur.execute(
            "select candidate_id, readiness_clear_reason "
            "from analytics.int_call_first_candidates "
            "where readiness_clear_reason is not null"
        ).fetchall():
            reasons[("candidate", cid)] = reason
    return reasons


def _has_readiness_column(prod) -> bool:
    return bool(prod.execute(
        "select exists (select 1 from information_schema.columns "
        "where table_schema = 'public' and table_name = 'churches' and column_name = 'readiness_status')"
    ).fetchone()[0])


def check_schema(prod, *, require_readiness: bool | None = None) -> None:
    if require_readiness is None:
        require_readiness = call_first_enabled_from_env()
    have = {r[0] for r in prod.execute(
        "select column_name from information_schema.columns where table_schema = 'public' and table_name = 'churches'").fetchall()}
    tables = {r[0] for r in prod.execute(
        "select table_name from information_schema.tables where table_schema = 'public' and table_name in ('church_fact_sources', 'publish_log')").fetchall()}
    required = set(COLUMNS) if require_readiness else (set(COLUMNS) - {"readiness_status"})
    missing = (required - have) | ({"church_fact_sources", "publish_log"} - tables)
    if missing:
        migration = "0015" if missing == {"readiness_status"} else "0006"
        raise SystemExit(f"production is missing {sorted(missing)}: deploy migration {migration} first")


# Read completely or not at all: a row RLS hides would be planned as missing.
FULLY_READ = ("churches", "publish_log")


def check_visibility(prod) -> None:
    """Stop if row-level security hides production rows from this connection.

    Under RLS a role without a matching policy reads zero rows and gets no error:
    build_plan would then skip every directory update and plan every congregation
    already published as a new insert, and a hidden revert would let publish_gate
    pass a run it must hold. Row counts cannot prove completeness when the log
    itself may be hidden, so where RLS applies to this connection, a permissive
    SELECT policy USING (true) must apply to it and no restrictive one may.
    """
    with prod.cursor() as cur:
        for table in FULLY_READ:
            active, full, restricted = cur.execute(
                """
                select row_security_active(%(t)s::regclass),
                       exists (select 1 from pg_policies p
                               where p.schemaname = 'public' and p.tablename = %(name)s
                                 and p.permissive = 'PERMISSIVE' and p.cmd in ('SELECT', 'ALL')
                                 and p.qual = 'true'
                                 and exists (select 1 from unnest(p.roles) r
                                             where r = 'public' or pg_has_role(current_user, r, 'USAGE'))),
                       exists (select 1 from pg_policies p
                               where p.schemaname = 'public' and p.tablename = %(name)s
                                 and p.permissive = 'RESTRICTIVE' and p.cmd in ('SELECT', 'ALL')
                                 and exists (select 1 from unnest(p.roles) r
                                             where r = 'public' or pg_has_role(current_user, r, 'USAGE')))
                """, {"t": f"public.{table}", "name": table}).fetchone()
            if active and (not full or restricted):
                raise SystemExit(f"row-level security may hide rows of {table} from this role: it needs a "
                                 "SELECT policy USING (true) and no restrictive policy before planning")
        if not cur.execute("select exists (select 1 from churches)").fetchone()[0]:
            raise SystemExit("no churches visible: check this role's row-level security policies")
        hidden = cur.execute(
            "select count(*) from (select distinct church_id from publish_log where action = 'insert' "
            "and run_id not in (select run_id from publish_log where action = 'revert')) l "
            "where not exists (select 1 from churches c where c.church_id = l.church_id and c.source = 'muse')"
        ).fetchone()[0]
        if hidden:
            raise SystemExit(f"{hidden} published congregations are not visible: check row-level "
                             "security policies before planning (they would be inserted again)")


def build_plan(
    prod,
    churches: list[dict],
    new: list[dict],
    *,
    call_first_enabled: bool | None = None,
    clear_reasons: dict[tuple[str, str], str] | None = None,
    readiness_source_available: bool = True,
) -> list[dict]:
    """One entry per church to write: kind ('update' / 'insert'), ids, field changes, sources."""
    check_visibility(prod)
    enabled = call_first_enabled_from_env() if call_first_enabled is None else bool(call_first_enabled)
    readiness_enabled = enabled and bool(readiness_source_available)
    has_readiness = _has_readiness_column(prod)
    if enabled and not has_readiness:
        raise SystemExit("production is missing ['readiness_status']: deploy migration 0015 first")
    ids = [c["church_id"] for c in churches]
    select_fields = [f for f in COLUMNS if f not in ("verified_at", "verified_by")
                     and (has_readiness or f != "readiness_status")]
    cols = ", ".join(["church_id"] + select_fields)
    church_fields = CHURCH_FIELDS if readiness_enabled else [f for f in CHURCH_FIELDS if f != "readiness_status"]
    new_fields = NEW_FIELDS if readiness_enabled else [f for f in NEW_FIELDS if f != "readiness_status"]
    with prod.cursor(row_factory=dict_row) as cur:
        current = {r["church_id"]: r for r in cur.execute(
            f"select {cols} from churches where church_id = any(%s)", (ids,)).fetchall()}
        muse = {r["external_id"]: r for r in cur.execute(
            f"select external_id, {cols} from churches where source = 'muse'").fetchall()}
    plan = []
    for c in churches:
        if c["church_id"] not in current:
            continue  # not in this production database (a different snapshot); nothing to update
        row_c = c
        if readiness_enabled and clear_reasons and READINESS_CLEAR_REASON_FIELD not in c:
            reason = clear_reasons.get(("church", str(c["church_id"])))
            if reason:
                row_c = {**c, READINESS_CLEAR_REASON_FIELD: reason}
        changes = plan_fields(current[c["church_id"]], row_c, church_fields, clear_readiness=readiness_enabled)
        if changes:
            plan.append({"kind": "update", "church_id": c["church_id"], "subject": str(c["church_id"]),
                         "changes": changes, "row": row_c, "current": current[c["church_id"]]})
    for n in new:
        if not readiness_enabled and n.get("readiness_status") == "call_first":
            continue
        existing = muse.get(n["external_id"])
        row_n = n
        if readiness_enabled and existing is not None and clear_reasons and READINESS_CLEAR_REASON_FIELD not in n:
            reason = clear_reasons.get(("candidate", n["external_id"]))
            if reason:
                row_n = {**n, READINESS_CLEAR_REASON_FIELD: reason}
        changes = plan_fields(existing, row_n, new_fields, clear_readiness=readiness_enabled and existing is not None)
        if existing is None:
            if changes:
                plan.append({"kind": "insert", "church_id": None, "subject": n["external_id"], "changes": changes, "row": row_n, "current": existing or {}})
        elif changes:
            plan.append({"kind": "update", "church_id": existing["church_id"], "subject": n["external_id"],
                         "changes": changes, "row": row_n, "current": existing or {}})
    if readiness_enabled and has_readiness:
        # Clear readiness_status on production rows dropped from the publish marts.
        # B3: a kept label does not clear for age; expired keeps stay in the
        # marts and are listed in mart_readiness_expired. Clear here only when a
        # rule/keep no longer holds after a check confirms an R7 removal reason
        # (or the label is missing from the marts); visit_ready whose own
        # conditions no longer hold falls through to the
        # desired call_first/visit_ready write above).
        mart_church_ids = {c["church_id"] for c in churches}
        mart_new_ids = {n["external_id"] for n in new}
        with prod.cursor(row_factory=dict_row) as cur:
            stale = cur.execute(
                "select church_id, source, external_id, readiness_status "
                "from churches where readiness_status is not null order by church_id"
            ).fetchall()
        for sr in stale:
            if sr["readiness_status"] not in READINESS_VALUES:
                continue
            is_muse = sr["source"] == "muse"
            if (not is_muse and sr["church_id"] in mart_church_ids) or (is_muse and sr["external_id"] in mart_new_ids):
                continue
            subject = sr["external_id"] if is_muse else str(sr["church_id"])
            reason = (clear_reasons or {}).get(("candidate" if is_muse else "church", subject))
            row = (
                {"external_id": sr["external_id"], READINESS_FIELD: None}
                if is_muse
                else {"church_id": sr["church_id"], READINESS_FIELD: None}
            )
            if reason:
                row[READINESS_CLEAR_REASON_FIELD] = reason
            if not can_clear_readiness(sr["readiness_status"], row):
                continue
            plan.append({
                "kind": "update",
                "church_id": sr["church_id"],
                "subject": subject,
                "changes": [(READINESS_FIELD, "clear", sr["readiness_status"], None)],
                "row": row,
                "current": sr,
            })
    return plan


def d1_held(entry: dict) -> bool:
    """True when a direct publisher plan entry writes a D-1 field outside the
    routine fills: pending or a directory church's fill to a visible label.
    Those rows need approval by name through the gate."""
    for field, action, old, new in entry.get("changes") or []:
        if field not in ("scope_status", "display_tradition"):
            continue
        if (entry.get("kind") == "update" and field == "scope_status"
                and action == "fill" and _blank(old) and new == "pending"):
            continue
        if scope_clear.is_directory_visible_fill(entry, (field, action, old, new)):
            continue
        return True
    return False


def write_diff(plan: list[dict], run_id: str, diff_dir: Path | None = None) -> Path:
    directory = diff_dir if diff_dir is not None else EXPORTS
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / f"publish_diff_{run_id}.csv"
    with path.open("w", newline="", encoding="utf-8") as f:
        os.chmod(path, 0o600)
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["run_id", "kind", "subject", "church_id", "field", "action", "old_value", "new_value"])
        for p in plan:
            for field, action, old, new in p["changes"]:
                w.writerow([run_id, p["kind"], p["subject"], p["church_id"] or "", field, action, _text(old), _text(new)])
    return path


def summarize(plan: list[dict]) -> str:
    kinds = collections.Counter(p["kind"] for p in plan)
    fields = collections.Counter((p["kind"], f, a) for p in plan for f, a, _, _ in p["changes"])
    lines = [f"churches to update: {kinds['update']}; new congregations to insert: {kinds['insert']}"]
    for (kind, field, action), n in sorted(fields.items()):
        lines.append(f"  {kind:6} {field:18} {action:7} {n}")
    return "\n".join(lines)


def _log(cur, run_id, church_id, field, action, old, new) -> None:
    cur.execute("insert into publish_log (run_id, church_id, field, action, old_value, new_value) "
                "values (%s, %s, %s, %s, %s, %s)", (run_id, church_id, field, action, _text(old), _text(new)))


def _sources(cur, run_id: str, church_id: int, row: dict, written: set[str]) -> None:
    """church_fact_sources for the facts written now; for a new congregation also the
    evidence it is active (field 'active')."""
    groups = [(f, g) for f, g in SOURCES.items() if f in written]
    if row.get("status_source_url"):
        groups.append(("active", "status"))
    for field, group in groups:
        url, kind = row.get(f"{group}_source_url"), row.get(f"{group}_source_type")
        if not url:
            continue
        cur.execute(
            "insert into church_fact_sources (church_id, field, source_url, source_type, checked_at, recheck_verdict, run_id) "
            "values (%s, %s, %s, %s, %s, %s, %s) on conflict (church_id, field) do update set "
            "source_url = excluded.source_url, source_type = excluded.source_type, checked_at = excluded.checked_at, "
            "recheck_verdict = excluded.recheck_verdict, run_id = excluded.run_id",
            (church_id, field, url, kind, _group_checked_at(row, group),
             "facebook_page" if kind == "fb_page" else "verified", run_id))


def apply(prod, plan: list[dict], run_id: str) -> dict:
    counts = collections.Counter()
    for i in range(0, len(plan), BATCH):
        with prod.transaction(), prod.cursor() as cur:
            for p in plan[i:i + BATCH]:
                row, changes = p["row"], p["changes"]
                written = {f for f, _, _, _ in changes}
                stamp = {}
                stamp_at = _verified_at(row, written)
                if written & (FACTS | set(NEW_FIELDS)) and not _blank(stamp_at):
                    stamp = {"verified_at": stamp_at, "verified_by": VERIFIED_BY}
                if p["kind"] == "insert":
                    values = {f: new for f, _, _, new in changes} | stamp | {"source": "muse", "external_id": row["external_id"]}
                    cols = list(values)
                    cur.execute(f"insert into churches ({', '.join(cols)}) values ({', '.join(['%s'] * len(cols))}) "
                                "returning church_id", [values[c] for c in cols])
                    church_id = cur.fetchone()[0]
                    _log(cur, run_id, church_id, "*", "insert", None, row["external_id"])
                    counts["inserted"] += 1
                else:
                    church_id = p["church_id"]
                    if stamp:
                        old_stamp = cur.execute("select verified_at, verified_by from churches where church_id = %s",
                                                (church_id,)).fetchone()
                        changes = changes + [("verified_at", "stamp", old_stamp[0], stamp["verified_at"]),
                                             ("verified_by", "stamp", old_stamp[1], stamp["verified_by"])]
                    sets = ", ".join(f"{f} = %s" for f, _, _, _ in changes)
                    # A fetch batch keeps its churches row-locked through minutes
                    # of network I/O (#113): wait a bounded time, then stop the
                    # run with ChurchRowBusy. This batch rolls back; earlier
                    # batches stay committed (publish_log), and a rerun is
                    # idempotent. No church_id in `what`: public logs.
                    with_lock_retry_sync(
                        prod,
                        lambda: cur.execute(f"update churches set {sets} where church_id = %s",
                                            [new for _, _, _, new in changes] + [church_id]),
                        what="publish update churches",
                    )
                    for f, _, old, new in changes:
                        _log(cur, run_id, church_id, f, "update", old, new)
                    counts["updated"] += 1
                _sources(cur, run_id, church_id, row, written)
    return dict(counts)


def revert(prod, run_id: str) -> dict:
    """Restore every value the run changed (latest first), delete the congregations it
    inserted, and drop the fact sources it wrote."""
    counts = collections.Counter()
    with prod.transaction(), prod.cursor() as cur:
        rows = cur.execute("select church_id, field, action, old_value from publish_log "
                           "where run_id = %s and action in ('update', 'insert') order by id desc", (run_id,)).fetchall()
        if not rows:
            raise SystemExit(f"no publish_log rows for run {run_id}")
        for church_id, field, action, old in rows:
            # Bounded lock wait (#113); ChurchRowBusy rolls the whole revert back.
            # No church_id in `what`: Muse logs are public (counts/status only).
            if action == "insert":
                with_lock_retry_sync(
                    prod,
                    lambda: cur.execute("delete from churches where church_id = %s and source = 'muse'", (church_id,)),
                    what="revert delete churches",
                )
                counts["deleted"] += 1
            else:
                with_lock_retry_sync(
                    prod,
                    lambda: cur.execute(f"update churches set {field} = %s::{REVERT_TYPES[field]} where church_id = %s",
                                        (old, church_id)),
                    what="revert update churches",
                )
                counts["restored"] += 1
        cur.execute("delete from church_fact_sources where run_id = %s", (run_id,))
        cur.execute("insert into publish_log (run_id, church_id, field, action) values (%s, 0, '*', 'revert')", (run_id,))
    return dict(counts)


def _set_aside_entry(entry: dict, reason: str) -> dict:
    return {
        "subject": entry.get("subject"),
        "church_id": entry.get("church_id"),
        "reason": reason,
        "fields": [c[0] for c in entry.get("changes") or []],
    }


def _readiness_category(entry: dict) -> str | None:
    """One limit category per row: upgrade, positive removal, or ordinary downgrade/clear.

    Inserts are section A rows with their own routine limits; a new church's
    first label never joins the existing-church upgrade group (B1).
    """
    changes = entry.get("changes") or []
    row = entry.get("row") or {}
    if entry.get("kind") == "insert":
        return None
    if any(is_readiness_upgrade(c, kind=entry.get("kind", "update")) for c in changes):
        return "upgrade"
    if any(is_readiness_positive_removal(c, row) for c in changes):
        return "remove"
    if any(is_readiness_ordinary_downgrade_or_clear(c, row) for c in changes):
        return "downgrade"
    return None


def partition_plan(plan: list[dict]) -> tuple[list[dict], list[dict]]:
    """Apply hiding/D-1 set-asides and the three 200-row readiness limits.

    Returns (plan_to_write, rows_set_aside). Every set-aside row is named.
    """
    set_aside = []
    active = []
    for p in plan:
        if scope_clear.hides_visible(p):
            set_aside.append(_set_aside_entry(p, "hiding"))
        elif d1_held(p):
            set_aside.append(_set_aside_entry(p, "d1_write"))
        else:
            active.append(p)
    categories = [_readiness_category(p) for p in active]
    groups = {"upgrade": [], "remove": [], "downgrade": []}
    for i, cat in enumerate(categories):
        if cat:
            groups[cat].append(i)
    over = {}
    if len(groups["downgrade"]) > READINESS_DOWNGRADE_LIMIT:
        over["downgrade"] = READINESS_DOWNGRADE_REASON
    if len(groups["remove"]) > READINESS_REMOVE_LIMIT:
        over["remove"] = READINESS_REMOVE_REASON
    if len(groups["upgrade"]) > READINESS_UPGRADE_LIMIT:
        over["upgrade"] = READINESS_UPGRADE_REASON
    held_indices = {i for cat, reason in over.items() for i in groups[cat]}
    kept = []
    for i, p in enumerate(active):
        cat = categories[i]
        if i in held_indices:
            set_aside.append(_set_aside_entry(p, over[cat]))
        else:
            kept.append(p)
    return kept, set_aside


def write_set_aside(set_aside: list[dict], run_id: str, diff_dir: Path | None = None) -> Path:
    directory = diff_dir if diff_dir is not None else EXPORTS
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / f"publish_set_aside_{run_id}.json"
    path.write_text(json.dumps({"run_id": run_id, "rows": set_aside}, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="write to production (default: dry run)")
    mode.add_argument("--revert", metavar="RUN_ID", help="undo a run")
    ap.add_argument("--diff-dir", type=Path, help="private diff directory")
    ap.add_argument("--json-summary", action="store_true", help="emit only integer counts")
    args = ap.parse_args(argv)
    url = os.environ.get("PUBLISH_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit("DATABASE_URL (production) is not set")
    # autocommit: each prod.transaction() block below is its own transaction (one per
    # 50 churches), not a savepoint of one long implicit transaction.
    # prepare_threshold=None: required by Supabase's transaction pooler (port 6543).
    with psycopg.connect(url, autocommit=True, prepare_threshold=None) as prod:
        check_schema(prod)
        if args.revert:
            result = revert(prod, args.revert)
            print(json.dumps(result) if args.json_summary else f"reverted {args.revert}: {result}")
            return 0
        with psycopg.connect(ANALYTICS_URL) as ana:
            churches, new = load_marts(ana)
            readiness_available = readiness_source_available(ana)
            clear_reasons = load_readiness_clear_reasons(ana) if call_first_enabled_from_env() else None
        run_id = "pub-" + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        plan = build_plan(prod, churches, new, clear_reasons=clear_reasons,
                          readiness_source_available=readiness_available)
        plan, set_aside = partition_plan(plan)
        diff = write_diff(plan, run_id, args.diff_dir)
        set_aside_path = write_set_aside(set_aside, run_id, args.diff_dir)
        side_counts = collections.Counter(row["reason"] for row in set_aside)
        counts = {"mart_churches": len(churches), "mart_new": len(new),
                  "update_rows": sum(p["kind"] == "update" for p in plan),
                  "insert_rows": sum(p["kind"] == "insert" for p in plan),
                  "set_aside_hiding": side_counts["hiding"],
                  "set_aside_d1": side_counts["d1_write"],
                  "set_aside_readiness_downgrade": side_counts[READINESS_DOWNGRADE_REASON],
                  "set_aside_readiness_remove": side_counts[READINESS_REMOVE_REASON],
                  "set_aside_readiness_upgrade": side_counts[READINESS_UPGRADE_REASON]}
        if not args.json_summary:
            print(f"{'APPLY' if args.apply else 'DRY RUN'} {run_id}: marts {len(churches)} churches, {len(new)} new\n"
                  f"{summarize(plan)}")
            for row in set_aside:
                print(f"set aside {row['reason']}: subject={row['subject']} church_id={row['church_id']} "
                      f"fields={','.join(row['fields'])}")
            print(f"set aside rows: {len(set_aside)} ({', '.join(f'{k}={v}' for k, v in sorted(side_counts.items())) or 'none'})\n"
                  f"set aside list: {set_aside_path}\ndiff: {diff}")
        if args.apply:
            result = apply(prod, plan, run_id)
            counts.update(result)
            if not args.json_summary:
                print(f"applied {run_id}: {result} (undo: --revert {run_id})")
        if args.json_summary:
            print(json.dumps(counts, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
