"""Publish the part of one reviewed dry run the owner approved.

The shadow run's dry run (scripts/publish_gate.py) leaves a private directory
with the reviewed diff, rows.json (the gate's decisions), run.json and plan.json
(the exact plan behind that diff, mart rows and sources included). This script
publishes an approved part of it without rebuilding the marts:

    python -m scripts.publish_approved approve --run-dir DIR --sections A,B,C
    python -m scripts.publish_approved approve --run-dir DIR --sections D,E --exclude-subjects 96132
    python -m scripts.publish_approved approve --run-dir DIR --sections A,B --full-review-file reviewed.txt
    PUBLISH_DATABASE_URL=... BACKEND_URL=... python -m scripts.publish_approved apply --run-dir DIR
    PUBLISH_DATABASE_URL=... BACKEND_URL=... python -m scripts.publish_approved apply --run-dir DIR --apply
    PUBLISH_DATABASE_URL=... python -m scripts.publish_verified --revert <run_id>

Sections, as in the owner's review list:
  A  a new congregation with no row-level gate reason;
  B  a new congregation whose only reason is a low match confidence;
  C  a new congregation sharing an address with another new one (with or without B);
  D  a published Muse congregation whose only change is replacing `denomination`
     with Muse's value (the extractor overwrote it before migration 0009);
  E  a directory church whose only change is filling an empty `scope_status` with
     a label that keeps it on the site (`in_scope`, `in_scope_labeled` or
     `pending`). A label that hides it is never in a section. These fills stay
     routine, have no `d1_write` reason, and count towards the 200-row limit
     except `pending` fills.
Anything else (coordinate moves, other replacements, several fields at once) stays
with publish_verified's full review. D-1 writes other than those visible-label
fills (any replacement, filling a hiding label, every display_tradition write and
any D-1 write by a new church) are set aside by the gate with reason d1_write
(rows.json d1_held) and are never in a routine section; they publish only when
full-review-file names them.
--exclude-subjects leaves named rows of an approved section out; the approval
records them.

--full-review-file names rows outside every section, one subject per line, that a
reviewer checked one by one against their sources. Only rows of the reviewed run
that no section covers can be named this way (a section row needs --sections), and
the approval records them apart from the sectioned ones.

`apply` writes nothing unless every check passes:
  * plan.json, rows.json, run.json, approval.json and the diff name one run, and
    plan.json regenerates the reviewed diff byte for byte;
  * the dry run is recent (--max-age-hours) and production has published nothing
    since it (publish_log unchanged apart from this run's own rows);
  * production is not READ_ONLY;
  * each approved row is still what the reviewed diff says: a new congregation is
    not yet published, an update still finds the reviewed old value, and the
    publisher plans exactly the reviewed change today. Rows this run already
    wrote are skipped, so a resumed apply finishes the rest.
The run keeps the reviewed run_id, so publish_log ties every write to the diff
the owner approved, and publish_verified --revert undoes it.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import tempfile
from pathlib import Path

from scripts import publish_verified as publisher
from scripts import scope_clear
from scripts.call_first_publish import READINESS_FIELD, is_readiness_only_row
from muse_handoff.dataless_io import allow_dataless_materialization

allow_dataless_materialization()

SECTION_REASONS = {"low_match_confidence", "shared_address"}
# Run-level reasons an owner approval cannot override.
BLOCKING = {"dbt_not_passed", "read_only", "health_unavailable", "revert_since_publish", "pending_fill_limit"}
D1_FIELDS = {"scope_status", "display_tradition"}


def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _digest(data: bytes) -> str:
    from scripts.muse_state_store import digest
    return digest(data)


def section(row: dict, run_reasons: set[str]) -> str | None:
    """The review section of one gate decision, or None if it cannot be approved here.

    A published Muse congregation's subject is its candidate ref; a directory
    church's is its church_id (publish_verified.build_plan). apply re-checks both
    against production."""
    own = set(row["reasons"]) - run_reasons
    fields = [(f, a) for f, a, *_ in row["changes"]]
    if row["kind"] == "insert":
        if not own <= SECTION_REASONS or any(f in D1_FIELDS for f, _ in fields):
            return None
        if "shared_address" in own:
            return "C"
        return "B" if own else "A"
    if row["kind"] == "update" and row["church_id"] is not None:
        directory = row["subject"] == str(row["church_id"])
        if fields == [("denomination", "replace")] and own == {"replace"} and not directory:
            return "D"
        if fields == [("scope_status", "fill")] and not own and directory \
                and not scope_clear.hides_visible(row):
            return "E"
        if is_readiness_only_row(row) and not own:
            return "R"
    return None


def read_subjects(path: Path) -> frozenset:
    """One subject per line; blank lines and '#' comments are ignored."""
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.append(line)
    if len(out) != len(set(out)):
        raise SystemExit(f"{path}: a subject is listed twice")
    return frozenset(out)


def approve(run_dir: Path, sections: set[str], exclude: frozenset = frozenset(),
            full_review: frozenset = frozenset()) -> dict:
    run, rows = _load(run_dir / "run.json"), _load(run_dir / "rows.json")
    if run["run_id"] != rows["run_id"] or run["diff_sha256"] != rows["diff_sha256"]:
        raise SystemExit("run.json and rows.json describe different runs")
    run_reasons = set(run["run_reasons"])
    if run_reasons & BLOCKING:
        raise SystemExit(f"this run cannot be approved: {sorted(run_reasons & BLOCKING)}")
    if full_review & exclude:
        raise SystemExit(f"both approved and excluded: {sorted(full_review & exclude)}")
    picked, excluded, reviewed = {}, set(), set()
    for row in rows["rows"]:
        s = section(row, run_reasons)
        if row["subject"] in full_review:
            if s is not None:
                raise SystemExit(f"{row['subject']} is in section {s}; approve it with --sections")
            reviewed.add(row["subject"])
            picked[row["subject"]] = "full_review"
        elif s in sections:
            if row["subject"] in exclude:
                excluded.add(row["subject"])
            else:
                picked[row["subject"]] = s
    if full_review - reviewed:
        raise SystemExit(f"not a row of this run: {sorted(full_review - reviewed)}")
    if exclude - excluded:
        raise SystemExit(f"not in an approved section of this run: {sorted(exclude - excluded)}")
    if not picked and not excluded:
        raise SystemExit("nothing to approve")
    counts = {s: sum(v == s for v in picked.values()) for s in sorted(sections)}
    if full_review:
        counts["full_review"] = len(reviewed)
    approval = {"run_id": run["run_id"], "diff_sha256": run["diff_sha256"], "sections": sorted(sections),
                "subjects": sorted(picked), "excluded": sorted(excluded),
                "full_review_subjects": sorted(reviewed), "counts": counts,
                "approved_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    path = run_dir / "approval.json"
    with path.open("x", encoding="utf-8") as out:
        os.chmod(path, 0o600)
        json.dump(approval, out, sort_keys=True, indent=2)
    return {"run_id": run["run_id"], "approved": len(picked), "excluded": len(excluded), **counts}


def _changes(entry: dict) -> list[tuple]:
    return [tuple(c) for c in entry["changes"]]


def verified_entries(run_dir: Path, max_age_hours: float, now: dt.datetime | None = None) -> tuple[dict, list[dict]]:
    """The approved plan entries, after checking that every file names the reviewed diff."""
    run, rows, plan, approval = (_load(run_dir / n) for n in ("run.json", "rows.json", "plan.json", "approval.json"))
    run_id, sha = run["run_id"], run["diff_sha256"]
    if any(d["run_id"] != run_id or d["diff_sha256"] != sha for d in (rows, plan, approval)):
        raise SystemExit("run, rows, plan and approval do not describe the same reviewed diff")
    diff = run_dir / f"publish_diff_{run_id}.csv"
    if _digest(diff.read_bytes()) != sha:
        raise SystemExit("the diff on disk is not the reviewed diff")
    entries = [{**e, "changes": _changes(e)} for e in plan["plan"]]
    with tempfile.TemporaryDirectory() as tmp:
        again = publisher.write_diff(entries, run_id, Path(tmp))
        if _digest(again.read_bytes()) != sha:
            raise SystemExit("plan.json does not reproduce the reviewed diff")
    observed = dt.datetime.fromisoformat(run["observed_at"])
    age = (now or dt.datetime.now(dt.timezone.utc)) - observed
    if age > dt.timedelta(hours=max_age_hours):
        raise SystemExit(f"the dry run is {age} old; run a new one and review it")
    run_reasons = set(run["run_reasons"])
    if run_reasons & BLOCKING:
        raise SystemExit(f"this run cannot be applied: {sorted(run_reasons & BLOCKING)}")
    decisions = {r["subject"]: r for r in rows["rows"]}
    by_subject = {e["subject"]: e for e in entries}
    if set(approval["subjects"]) & set(approval.get("excluded", [])):
        raise SystemExit("approval both includes and excludes a subject")
    reviewed = set(approval.get("full_review_subjects", []))
    if not reviewed <= set(approval["subjects"]):
        raise SystemExit("a full-review subject is missing from the approved subjects")
    approved = []
    for subject in approval["subjects"]:
        entry, decision = by_subject.get(subject), decisions.get(subject)
        if entry is None or decision is None:
            raise SystemExit(f"approved subject {subject} is not in the reviewed run")
        s = section(decision, run_reasons)
        if subject in reviewed:
            if s is not None:
                raise SystemExit(f"approved subject {subject} is in section {s}, not a full-review row")
        elif s not in set(approval["sections"]):
            raise SystemExit(f"approved subject {subject} is not in an approved section")
        if _changes(decision) != entry["changes"]:
            raise SystemExit(f"{subject}: the gate decision and the plan disagree")
        approved.append(entry)
    return run, approved


def check_production(prod, run: dict, approved: list[dict]) -> tuple[list[dict], int]:
    """Entries still to write, and how many this run already wrote."""
    publisher.check_schema(prod)
    publisher.check_visibility(prod)
    has_readiness = publisher._has_readiness_column(prod)
    cols = ", ".join(["church_id", "source", "external_id"]
                     + [f for f in publisher.COLUMNS if f not in ("verified_at", "verified_by")
                        and (has_readiness or f != "readiness_status")])
    church_fields = publisher.CHURCH_FIELDS if has_readiness else [f for f in publisher.CHURCH_FIELDS if f != "readiness_status"]
    new_fields = publisher.NEW_FIELDS if has_readiness else [f for f in publisher.NEW_FIELDS if f != "readiness_status"]
    with prod.cursor() as cur:
        logs = cur.execute("select id, action, run_id from publish_log order by id").fetchall()
        reviewed = {r["id"]: r["action"] for r in run["publish_log"]}
        others = {i: a for i, a, rid in logs if rid != run["run_id"]}
        if others != reviewed:
            raise SystemExit("production has published or reverted since this dry run; run a new one and review it")
        if any(rid == run["run_id"] and a == "revert" for _, a, rid in logs):
            raise SystemExit("this run was reverted; run a new dry run and review it")
        written = {(a, c) for a, c in cur.execute(
            "select action, church_id from publish_log where run_id = %s", (run["run_id"],)).fetchall()}
        muse = dict(cur.execute("select external_id, church_id from churches where source = 'muse'").fetchall())
        ids = [e["church_id"] for e in approved if e["kind"] == "update"]
        names = [d.name for d in cur.execute(f"select {cols} from churches limit 0").description]
        current = {r[0]: dict(zip(names, r)) for r in cur.execute(
            f"select {cols} from churches where church_id = any(%s)", (ids,)).fetchall()}
    todo, done = [], 0
    for entry in approved:
        row, subject = entry["row"], entry["subject"]
        if entry["kind"] == "insert":
            if entry["church_id"] is not None:
                raise SystemExit(f"{subject}: an insert cannot name a church")
            if row["external_id"] in muse:
                if ("insert", muse[row["external_id"]]) in written:
                    done += 1
                    continue
                raise SystemExit(f"{subject} is already published by another run")
            if publisher.plan_fields(None, row, new_fields) != entry["changes"]:
                raise SystemExit(f"{subject}: the publisher would write different fields today")
            todo.append(entry)
            continue
        now = current.get(entry["church_id"])
        if now is None:
            raise SystemExit(f"{subject}: church {entry['church_id']} is not in production")
        is_muse = now["source"] == "muse"
        if is_muse != (subject != str(entry["church_id"])) or (is_muse and now["external_id"] != subject):
            raise SystemExit(f"{subject}: production row is not the reviewed church")
        planned = publisher.plan_fields(
            now,
            row,
            new_fields if is_muse else church_fields,
            clear_readiness=has_readiness and READINESS_FIELD in row,
        )
        if planned == entry["changes"]:
            todo.append({**entry, "current": now})
        elif not planned and ("update", entry["church_id"]) in written:
            done += 1
        else:
            raise SystemExit(f"{subject}: production changed since the review; run a new dry run")
    return todo, done


def apply_approved(
    run_dir: Path,
    url: str,
    write: bool,
    max_age_hours: float,
    *,
    max_rows: int | None = None,
) -> dict:
    import psycopg
    from scripts.publish_gate import fetch_health
    if max_rows is not None and max_rows <= 0:
        raise SystemExit("--max-rows must be a positive integer")
    run, approved = verified_entries(run_dir, max_age_hours)
    health = fetch_health(os.environ.get("BACKEND_URL", ""))
    if not isinstance(health, dict) or health.get("read_only") is not False:
        raise SystemExit("production health is unavailable or READ_ONLY")
    with psycopg.connect(url, autocommit=True, prepare_threshold=None) as prod:
        todo, done = check_production(prod, run, approved)
        batch = todo[:max_rows] if max_rows is not None else todo
        counts = {
            "approved": len(approved),
            "already_done": done,
            "to_write": len(todo),
            "batch_size": len(batch),
            "remaining": len(todo) - len(batch),
        }
        if write and batch:
            counts.update(publisher.apply(prod, batch, run["run_id"]))
    if write:
        receipt = run_dir / f"apply-{dt.datetime.now(dt.timezone.utc):%Y%m%dT%H%M%S.%fZ}.json"
        with receipt.open("x", encoding="utf-8") as out:
            os.chmod(receipt, 0o600)
            json.dump({"run_id": run["run_id"], **counts}, out, sort_keys=True, indent=2)
    return {"run_id": run["run_id"], "mode": "apply" if write else "dry_run", **counts}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="command", required=True)
    a = sub.add_parser("approve", help="record the owner's approval of whole review sections")
    a.add_argument("--run-dir", type=Path, required=True)
    a.add_argument("--sections", default="", help="comma-separated, e.g. A,B,C or D,E")
    a.add_argument("--exclude-subjects", default="", help="comma-separated subjects to leave out")
    a.add_argument("--full-review-file", type=Path, default=None,
                   help="file of reviewed full-review subjects (rows outside every section), one per line")
    p = sub.add_parser("apply", help="check (default) or publish the approved rows")
    p.add_argument("--run-dir", type=Path, required=True)
    p.add_argument("--apply", action="store_true", help="write to production (default: checks only)")
    p.add_argument("--max-age-hours", type=float, default=96)
    p.add_argument("--max-rows", type=int, default=None,
                   help="apply at most this many remaining rows per run (for batched bulk fills)")
    args = ap.parse_args(argv)
    if args.command == "approve":
        sections = {s.strip().upper() for s in args.sections.split(",") if s.strip()}
        full_review = read_subjects(args.full_review_file) if args.full_review_file else frozenset()
        if not sections and not full_review:
            raise SystemExit("give --sections, --full-review-file or both")
        if not sections <= {"A", "B", "C", "D", "E", "R"}:
            raise SystemExit("sections must be among A, B, C, D, E, R")
        exclude = frozenset(x.strip() for x in args.exclude_subjects.split(",") if x.strip())
        print(json.dumps(approve(args.run_dir, sections, exclude, full_review), sort_keys=True))
        return 0
    url = os.environ.get("PUBLISH_DATABASE_URL")
    if not url:
        raise SystemExit("PUBLISH_DATABASE_URL (the publisher role) is not set")
    print(json.dumps(apply_approved(args.run_dir, url, args.apply, args.max_age_hours, max_rows=args.max_rows), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
