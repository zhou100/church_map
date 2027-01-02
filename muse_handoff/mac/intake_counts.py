#!/usr/bin/env python3
"""Counts-only helpers for the unattended macOS Muse intake.

The intake cycle must never print package names, subjects, URLs, excerpts or
credentials. This helper emits only integer/status counts consumed by
``muse_handoff/intake_cycle.sh``.

    intake_counts.py status <muse_handoff/outbox/status.csv>
    intake_counts.py web-queue <muse_handoff/outbox/status.csv>
    intake_counts.py sections <publish-run-dir>
    intake_counts.py verify-approval <publish-run-dir>
    intake_counts.py readiness-lists

``sections`` deliberately re-implements the gate's A/B/E/C/D classification
instead of importing it: it is the independent count the cycle compares with
``scripts/publish_approved.py approve`` before applying anything.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from muse_handoff.dataless_io import allow_dataless_materialization  # noqa: E402

allow_dataless_materialization()

OPEN_STATES = ("queued", "started", "needs_fix")
ALL_STATES = OPEN_STATES + ("delivered", "pending_build", "build_failed", "ingested", "withdrawn")
READINESS_AUTO_LIMIT = 200
READINESS_BUCKETS = ("R_upgrade", "R_remove", "R_downgrade")
POSITIVE_CLEAR_REASONS = frozenset({"closed", "out_of_scope", "not_a_congregation", "duplicate"})


def _rows(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def status(path: Path) -> int:
    rows = _rows(path)
    counts = {state: 0 for state in ALL_STATES}
    for row in rows:
        state = row.get("state", "")
        counts[state] = counts.get(state, 0) + 1
    print(f"packages={len(rows)}")
    for state in ALL_STATES:
        print(f"{state}={counts[state]}")
    print(f"open={sum(counts[state] for state in OPEN_STATES)}")
    return 0


def web_queue(path: Path) -> int:
    """Count open web-lane packages (everything except Facebook second pass)."""
    rows = _rows(path)
    open_rows = [row for row in rows
                 if row.get("state", "") in OPEN_STATES
                 and "Facebook second pass" not in (row.get("title") or "")]
    print(f"web_packages={len(open_rows)}")
    print(f"web_queued={sum(1 for row in open_rows if row.get('state') == 'queued')}")
    print(f"web_started={sum(1 for row in open_rows if row.get('state') == 'started')}")
    return 0


def _own_reasons(row: dict, run_reasons: set[str]) -> set[str]:
    return set(row.get("reasons") or []) - run_reasons


def _section(row: dict, run_reasons: set[str]) -> str:
    """A/B/C/D/E/full_review/other, matching scripts/publish_approved.section."""
    own = _own_reasons(row, run_reasons)
    fields = [(change[0], change[1]) for change in row.get("changes") or []]
    d1 = {"scope_status", "display_tradition"}
    if row.get("kind") == "insert":
        if not own and not any(field in d1 for field, _ in fields):
            return "A"
        if own == {"low_match_confidence"}:
            return "B"
        if own == {"shared_address"} or own == {"low_match_confidence", "shared_address"}:
            return "C"
        return "full_review"
    if row.get("kind") == "update" and row.get("church_id") is not None:
        directory = row.get("subject") == str(row.get("church_id"))
        if fields == [("denomination", "replace")] and own == {"replace"} and not directory:
            return "D"
        new_label = row["changes"][0][3]
        new_label = new_label.strip() if isinstance(new_label, str) else new_label
        if fields == [("scope_status", "fill")] and not own and directory \
                and new_label in ("in_scope", "in_scope_labeled", "pending"):
            # Visible-label fills are routine and have no d1_write reason; a label
            # that hides the church is never routine.
            return "E"
        readiness_vals = {"call_first", "visit_ready"}
        changes = row.get("changes") or []
        if changes and not own and all(
            c[0] == "readiness_status" and (
                (c[1] == "fill" and (c[2] is None or str(c[2]).strip() == "") and c[3] in readiness_vals)
                or (c[1] == "replace" and c[2] in readiness_vals and c[3] in readiness_vals and c[2] != c[3])
                or (c[1] == "clear" and c[2] in readiness_vals and (c[3] is None or str(c[3]).strip() == ""))
            )
            for c in changes
        ):
            return "R"
    return "full_review"


def _readiness_bucket(row: dict) -> str:
    """upgrade / remove / downgrade for one section-R readiness row.

    Inserts are section A rows, never an existing-church upgrade bucket.
    """
    if row.get("kind") == "insert":
        return "insert"
    evidence = row.get("evidence") or {}
    for change in row.get("changes") or []:
        if not change or change[0] != "readiness_status" or len(change) != 4:
            continue
        _, action, old, new = change
        old_blank = old is None or (isinstance(old, str) and not old.strip())
        new_blank = new is None or (isinstance(new, str) and not new.strip())
        if action == "fill" and old_blank and not new_blank:
            return "R_upgrade"
        if action == "replace" and old == "call_first" and new == "visit_ready":
            return "R_upgrade"
        if action == "clear" and not old_blank and new_blank:
            reason = evidence.get("readiness_clear_reason") or row.get("readiness_clear_reason")
            if reason in POSITIVE_CLEAR_REASONS:
                return "R_remove"
            return "R_downgrade"
        return "R_downgrade"
    return "R_downgrade"


def _counts(run_dir: Path) -> dict[str, int]:
    run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    rows = json.loads((run_dir / "rows.json").read_text(encoding="utf-8"))
    run_reasons = set(run.get("run_reasons") or [])
    counts = {key: 0 for key in ("A", "B", "C", "D", "E", "R", "full_review")}
    counts.update({key: 0 for key in READINESS_BUCKETS})
    for row in rows.get("rows") or []:
        section = _section(row, run_reasons)
        counts[section] += 1
        if section == "R":
            counts[_readiness_bucket(row)] += 1
    counts["rows"] = len(rows.get("rows") or [])
    counts["run_blocked"] = int(bool(run_reasons))
    return counts


def sections(run_dir: Path) -> int:
    counts = _counts(run_dir)
    for key in ("A", "B", "E", "C", "D", "R", "R_upgrade", "R_remove", "R_downgrade",
                "full_review", "rows", "run_blocked"):
        print(f"{key}={counts[key]}")
    return 0


def verify_approval(run_dir: Path) -> int:
    """Exit 0 only if the recorded approval matches the expected routine set.

    Includes section R alongside A, B, E when each of its three readiness
    buckets (upgrades, positive removals, ordinary downgrades/clears) is at
    most 200; a larger bucket waits for explicit approval.
    """
    expected = _counts(run_dir)
    approval = json.loads((run_dir / "approval.json").read_text(encoding="utf-8"))
    got = approval.get("counts") or {}
    want_r = (expected["R"] > 0
              and sum(expected[key] for key in READINESS_BUCKETS) == expected["R"]
              and all(expected[key] <= READINESS_AUTO_LIMIT for key in READINESS_BUCKETS))
    expected_sections = ("A", "B", "E", "R") if want_r else ("A", "B", "E")
    problems = []
    for key in expected_sections:
        if int(got.get(key, -1)) != expected[key]:
            problems.append(f"{key}: approved {got.get(key, 'missing')}, dry run {expected[key]}")
    approved_total = len(approval.get("subjects") or [])
    expected_total = sum(expected[key] for key in expected_sections)
    if approved_total != expected_total:
        problems.append(f"subjects: approved {approved_total}, dry run {expected_total}")
    if set((approval.get("sections") or [])) != set(expected_sections):
        problems.append(f"sections: {approval.get('sections')!r}")
    if approval.get("full_review_subjects"):
        problems.append("full-review subjects were approved by the unattended cycle")
    print(f"approved={approved_total} expected={expected_total}")
    for problem in problems:
        print(f"mismatch: {problem}", file=sys.stderr)
    return 1 if problems else 0


def readiness_lists() -> int:
    """Counts for the intake status line (B3 + R8 drift visibility).

    Reads only analytics views; emits no subjects/URLs. The cycle redirects
    stderr to its private log, so a missing analytics connection prints nothing.
    """
    url = os.environ.get("ANALYTICS_DATABASE_URL", "").strip()
    if not url:
        return 0
    try:
        import psycopg
        with psycopg.connect(url) as con:
            row = con.execute(
                "select "
                "(select count(*) from analytics.mart_readiness_recheck) as recheck, "
                "(select count(*) from analytics.mart_readiness_expired) as expired, "
                "(select count(*) from analytics.mart_pin_check_needed) as pin_check, "
                "(select count(*) from analytics.warn_readiness_label_drift) as drift"
            ).fetchone()
    except Exception:
        return 0
    if not row:
        return 0
    recheck, expired, pin_check, drift = (int(value or 0) for value in row)
    print(f"recheck={recheck}")
    print(f"expired={expired}")
    print(f"mart_pin_check_needed={pin_check}")
    print(f"warn_readiness_label_drift={drift}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("status")
    p.add_argument("path", type=Path)
    p.set_defaults(fn=lambda a: status(a.path))
    p = sub.add_parser("web-queue")
    p.add_argument("path", type=Path)
    p.set_defaults(fn=lambda a: web_queue(a.path))
    p = sub.add_parser("sections")
    p.add_argument("run_dir", type=Path)
    p.set_defaults(fn=lambda a: sections(a.run_dir))
    p = sub.add_parser("verify-approval")
    p.add_argument("run_dir", type=Path)
    p.set_defaults(fn=lambda a: verify_approval(a.run_dir))
    p = sub.add_parser("readiness-lists")
    p.set_defaults(fn=lambda a: readiness_lists())
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
