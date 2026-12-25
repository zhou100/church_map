"""Turn private identity routing records into Muse review packages (offline, dry-run).

Reads the C0-C7 private records produced by
`scripts/check_website_identity.py --routing-output`, keeps only
`disposition == "muse_review"`, orders P1 -> P2 -> P3, splits each subject type
into packages of at most `--batch-size` (default 50), drops subjects already in
an unfinished local package or dispatched recently with unchanged fingerprints,
and writes private inputs under `--out-dir` (0700 dir, 0600 files).

With `--build-packages` it calls `drive_sync.py new-verify` (directory records,
`--reference-csv`) and `new-recheck --conflict-rows` (candidate records) to
create local `muse_handoff/outbox/WP-xxxx/` packages. It never calls `publish`,
never writes Google Drive, and never touches the network.

stdout is one aggregate JSON object only:
total_conflicts, skipped_already_queued, skipped_recently_verified,
church_rows, candidate_rows, packages_created.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import re
import sys

from muse_handoff import drive_sync

FINISHED_STATES = {"ingested", "withdrawn"}
PRIORITY_RANK = {"P1": 1, "P2": 2, "P3": 3}
SUBJECT_TYPES = ("church", "candidate")
_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.:-]+")


def _read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig") as f:
        return [{str(k): ("" if v is None else v) for k, v in row.items() if k}
                for row in csv.DictReader(f)]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _history_stamp(entry: dict) -> datetime | None:
    return _parse_ts(entry.get("dispatched_at") or entry.get("resolved_at") or "")


def _safe_token(value: object) -> str:
    text = _TOKEN_RE.sub("_", str(value or "")).strip("_.:-")
    return text[:80] or "conflict"


def conflict_code(record: dict) -> str:
    """Stable C-code for a routing record (never a free-form value)."""
    conflict_class = record.get("conflict_class", "")
    reason = record.get("reason", "")
    kind = record.get("collision_kind", "")
    if conflict_class == "two_channel_contradiction":
        return "C2"
    if conflict_class == "cross_state_or_country_mismatch":
        return "C3"
    if conflict_class == "multi_church_collision":
        return "C4b" if kind == "matches_other_subject" else "C4a"
    if conflict_class == "mixed_or_self_contradictory":
        return {"multi_campus_ambiguous": "C5b", "name_mismatch_contact_match": "C5c"}.get(
            reason, "C5")
    if conflict_class == "non_congregation_site":
        return "C1"
    return "C7"


def conflict_label(record: dict) -> str:
    """`C2: address_and_phone_contradict` — code plus an objective trigger only."""
    return f"{conflict_code(record)}: {_safe_token(record.get('reason'))}"


def read_routing(path: Path) -> list[dict]:
    """Only muse_review records; malformed rows fail without echoing content."""
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError("invalid routing record")
        if row.get("disposition") != "muse_review":
            continue
        subject_id = row.get("subject_id")
        if not isinstance(subject_id, str) or not subject_id:
            raise ValueError("invalid routing subject")
        if row.get("subject_type") not in SUBJECT_TYPES:
            raise ValueError("invalid routing subject type")
        records.append(row)
    return records


def queued_subjects(outbox: Path, status: dict[str, dict]) -> set[str]:
    """Subject ids in local packages that are not ingested yet."""
    queued: set[str] = set()
    if not outbox.exists():
        return queued
    for package in sorted(outbox.glob("WP-*")):
        if not package.is_dir() or not re.match(r"^WP-\d{4}$", package.name):
            continue
        if (status.get(package.name) or {}).get("state") in FINISHED_STATES:
            continue
        for name, column in (("verify_input.csv", "church_id"),
                             ("recheck_input.csv", "candidate_ref")):
            for row in _read_csv(package / name):
                value = (row.get(column) or "").strip()
                if value:
                    queued.add(value)
    return queued


def load_history(path: Path | None) -> dict[str, dict]:
    """Latest dispatch/solve record per subject id."""
    latest: dict[str, dict] = {}
    if path is None or not path.exists():
        return latest
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            continue
        subject_id = row.get("subject_id")
        if not isinstance(subject_id, str) or not subject_id:
            continue
        previous = latest.get(subject_id)
        floor = datetime.min.replace(tzinfo=timezone.utc)
        if previous is None or (_history_stamp(row) or floor) >= (_history_stamp(previous) or floor):
            latest[subject_id] = row
    return latest


def recently_dispatched(record: dict, history: dict[str, dict], now: datetime,
                        recent_days: int) -> bool:
    """Same subject, same page/reference fingerprints, dispatched within the window."""
    entry = history.get(record.get("subject_id", ""))
    if not entry:
        return False
    if entry.get("raw_sha256") != record.get("raw_sha256"):
        return False
    if entry.get("reference_sha256") != record.get("reference_sha256"):
        return False
    dispatched = _history_stamp(entry)
    return dispatched is not None and now - dispatched <= timedelta(days=recent_days)


def split_batches(rows: list[dict], size: int) -> list[list[dict]]:
    if size < 1:
        raise ValueError("batch size must be positive")
    return [rows[i:i + size] for i in range(0, len(rows), size)]


def _write_private_csv(path: Path, columns: list[str], rows: list[dict]) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", newline="", encoding="utf-8") as out:
        writer = csv.DictWriter(out, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _write_private_jsonl(path: Path, rows: list[dict]) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as out:
        for row in rows:
            out.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def _drive_sync(argv: list[str]) -> int:
    """Call drive_sync with both streams captured so no private detail escapes."""
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        try:
            return int(drive_sync.main(argv))
        except SystemExit as exc:
            return exc.code if isinstance(exc.code, int) else 1


def build_packages(directory_batches: list[list[dict]], candidate_batches: list[list[dict]],
                   out_dir: Path, outbox: Path, status_path: Path, references: Path | None,
                   seeds: Path, title: str) -> tuple[int, list[str]]:
    """Create local WP packages; returns (count, wp_ids) and never publishes."""
    drive_sync.OUTBOX = outbox
    drive_sync.STATUS = status_path
    outbox.mkdir(parents=True, exist_ok=True)
    before = {p.name for p in outbox.glob("WP-*") if p.is_dir()}
    if directory_batches and references is None:
        raise ValueError("--build-packages with directory rows needs --references")
    for index, batch in enumerate(directory_batches, 1):
        rows_file = out_dir / f"build_dir_{index:03d}.csv"
        _write_private_csv(rows_file, drive_sync.VERIFY_INPUT_COLS,
                           [{"church_id": row["church_id"], "handling": "full", "why": row["why"]}
                            for row in batch])
        rc = _drive_sync(["new-verify", "--title", f"{title} (directory {index})",
                          "--rows", str(rows_file), "--reference-csv", str(references)])
        if rc != 0:
            raise RuntimeError("drive_sync refused a directory package")
    for index, batch in enumerate(candidate_batches, 1):
        rows_file = out_dir / f"build_cand_{index:03d}.csv"
        _write_private_csv(rows_file, ["candidate_ref", "origin_task", "identity_conflict"],
                           [{"candidate_ref": row["candidate_ref"],
                             "origin_task": row.get("origin_task", ""),
                             "identity_conflict": row["identity_conflict"]} for row in batch])
        rc = _drive_sync(["new-recheck", "--title", f"{title} (candidates {index})",
                          "--conflict-rows", str(rows_file), "--size", str(len(batch)),
                          "--seeds", str(seeds)])
        if rc != 0:
            raise RuntimeError("drive_sync refused a candidate package")
    created = sorted({p.name for p in outbox.glob("WP-*") if p.is_dir()} - before)
    return len(created), created


def run(args) -> dict:
    records = read_routing(Path(args.routing))
    records.sort(key=lambda row: (PRIORITY_RANK.get(row.get("muse_priority"), 4),
                                  str(row.get("subject_id"))))
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, mode=0o700, exist_ok=False)
    try:
        os.chmod(out_dir, 0o700)
    except OSError:
        pass
    outbox = Path(args.outbox_dir)
    status = {row.get("wp_id", ""): row for row in _read_csv(Path(args.status_csv))}
    queued = queued_subjects(outbox, status)
    history = load_history(Path(args.history_jsonl) if args.history_jsonl else None)
    now = _now()

    skipped_queued = skipped_recent = 0
    remaining = []
    for record in records:
        if record["subject_id"] in queued:
            skipped_queued += 1
            continue
        if recently_dispatched(record, history, now, args.recent_days):
            skipped_recent += 1
            continue
        remaining.append(record)

    directory = [record for record in remaining if record["subject_type"] == "church"]
    candidates = [record for record in remaining if record["subject_type"] == "candidate"]
    directory_rows = [{"church_id": record["subject_id"], "handling": "full",
                       "why": conflict_label(record)} for record in directory]
    candidate_fields = {}
    if args.candidates:
        for row in _read_csv(Path(args.candidates)):
            ref = (row.get("candidate_id") or row.get("candidate_ref") or "").strip()
            if ref:
                candidate_fields[ref] = row
    candidate_columns = (drive_sync.RECHECK_INPUT_COLS + ["origin_task", "identity_conflict"]
                         if candidate_fields else ["candidate_ref", "origin_task", "identity_conflict"])
    candidate_rows = []
    for record in candidates:
        merged = {column: candidate_fields.get(record["subject_id"], {}).get(column, "")
                  for column in drive_sync.RECHECK_INPUT_COLS}
        merged.update({"candidate_ref": record["subject_id"],
                       "origin_task": candidate_fields.get(record["subject_id"], {}).get("task", ""),
                       "identity_conflict": conflict_label(record)})
        candidate_rows.append(merged)

    _write_private_csv(out_dir / "directory_conflicts.csv",
                       ["church_id", "handling", "why", "directory_denomination", "website_reading"],
                       directory_rows)
    _write_private_csv(out_dir / "candidate_conflicts.csv", candidate_columns, candidate_rows)

    directory_batches = split_batches(directory_rows, args.batch_size)
    candidate_batches = split_batches(candidate_rows, args.batch_size)
    packages_created, wp_ids = 0, []
    if args.build_packages:
        packages_created, wp_ids = build_packages(
            directory_batches, candidate_batches, out_dir, outbox, Path(args.status_csv),
            Path(args.references) if args.references else None,
            Path(args.seeds) if args.seeds else drive_sync.ROOT / "analytics/dbt/seeds",
            args.title)

    wp_by_subject: dict[str, str] = {}
    for index, batch in enumerate(directory_batches):
        for row in batch:
            wp_by_subject[row["church_id"]] = wp_ids[index] if index < len(wp_ids) else ""
    offset = len(directory_batches)
    for index, batch in enumerate(candidate_batches):
        for row in batch:
            position = offset + index
            wp_by_subject[row["candidate_ref"]] = wp_ids[position] if position < len(wp_ids) else ""

    if args.build_packages:
        # Only a real dispatch updates the fingerprint history; a dry run must
        # not make a later run skip subjects that were never sent.
        dispatched_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        history_rows = []
        for record in remaining:
            history_rows.append({**{key: record.get(key) for key in
                                    ("subject_id", "subject_type", "raw_sha256", "reference_sha256",
                                     "conflict_class", "reason", "muse_priority")},
                                 "dispatched_at": dispatched_at,
                                 "wp_id": wp_by_subject.get(record["subject_id"], "")})
        _write_private_jsonl(out_dir / "dispatched.jsonl", history_rows)

    return {
        "total_conflicts": len(records),
        "skipped_already_queued": skipped_queued,
        "skipped_recently_verified": skipped_recent,
        "church_rows": len(directory_rows),
        "candidate_rows": len(candidate_rows),
        "packages_created": packages_created,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--routing", required=True, type=Path,
                        help="private JSONL from check_website_identity --routing-output")
    parser.add_argument("--out-dir", required=True, type=Path,
                        help="new private directory for the CSV/JSONL inputs (0700/0600)")
    parser.add_argument("--references", default=None,
                        help="CSV of current directory fields keyed by church_id (for new-verify)")
    parser.add_argument("--candidates", default=None,
                        help="optional muse_candidates CSV to fill recheck fields from")
    parser.add_argument("--seeds", default=None,
                        help="analytics/dbt/seeds directory for candidate lookups")
    parser.add_argument("--outbox-dir", default=str(drive_sync.OUTBOX),
                        help="local muse_handoff/outbox; scanned for unfinished packages")
    parser.add_argument("--status-csv", default=None,
                        help="status.csv for the outbox (default <outbox-dir>/status.csv)")
    parser.add_argument("--history-jsonl", default=None,
                        help="previous dispatched.jsonl for fingerprint de-duplication")
    parser.add_argument("--recent-days", type=int, default=90,
                        help="skip unchanged fingerprints dispatched within this window")
    parser.add_argument("--batch-size", type=int, default=50,
                        help="maximum subjects per package")
    parser.add_argument("--title", default="Website identity conflicts")
    parser.add_argument("--build-packages", action="store_true",
                        help="create local outbox/WP-xxxx packages (never publishes)")
    args = parser.parse_args(argv)
    if args.status_csv is None:
        args.status_csv = str(Path(args.outbox_dir) / "status.csv")
    try:
        summary = run(args)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, json.JSONDecodeError):
        print("Identity conflict routing failed; check private inputs and output directory.",
              file=sys.stderr)
        return 1
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
