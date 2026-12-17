#!/usr/bin/env python3
"""Live-page verification for the "call first" group (Proposal 3).

Before a church or new congregation can enter ``call_first``, its cited own-site
pages must currently be reachable and show:

  1. the verified street address,
  2. every verified service clock time, and
  3. no pre-2023-only date or copyright year (when a date or copyright year is
     present on the live page, the newest one must be >= 2023).

Reuses ``recheck_sources.Fetcher`` (ChurchMapBot user agent, robots.txt, public
IP checks on every redirect hop, 2 s per-host delay, never-fetch hosts) and
``validate_returns`` address/service matchers.

Writes a compact, private receipt CSV at
``muse_handoff/returns/recheck/call_first_live.csv`` containing NO page text,
excerpts, church names, addresses, phones, or URLs — only the subject key,
SHA-256 fingerprint of the checked facts/URLs, verdict, booleans, newest year,
HTTP status codes, and UTC timestamp. Only a matching, current receipt lets a
row become ``call_first`` in dbt.

Bounded by ``--timeout-seconds`` so a slow or failing check never blocks intake:
when the deadline is reached, completed receipts are flushed atomically and a
counts-only JSON summary is printed to stdout.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Mapping

import httpx

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parents[1]
for p in (str(SCRIPT_DIR), str(ROOT / "muse_handoff"), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from muse_handoff.dataless_io import allow_dataless_materialization  # noqa: E402

allow_dataless_materialization()

from call_first_screen import (  # noqa: E402
    CALL_FIRST_MIN_YEAR,
    RECEIPT_COLS,
    RECEIPT_FILENAME,
    bare_clock_times,
    call_first_live_fingerprint,
    live_page_newest_year,
    load_call_first_receipts,
)
import recheck_sources  # noqa: E402
from validate_returns import excerpt_supports_street, service_times_of  # noqa: E402

DEFAULT_SEEDS_DIR = ROOT / "analytics" / "dbt" / "seeds"
DEFAULT_OUTPUT = ROOT / "muse_handoff" / "returns" / "recheck" / RECEIPT_FILENAME
TRANSIENT_VERDICTS = frozenset({"fetch_failed"})


@dataclass(frozen=True)
class Subject:
    subject_type: str
    subject_id: str
    street_address: str
    service_times: str
    address_source_url: str
    service_source_url: str
    fingerprint: str


def check_live_service_times(page_text: str, service_times: str) -> bool:
    """True when every verified service clock time appears on the live page.

    Uses ``validate_returns.service_times_of`` when parseable AM/PM or CJK
    times exist, falling back to bare ``HH:MM`` tokens for schedules recorded
    without AM/PM.
    """
    if not page_text or not service_times:
        return False
    want = service_times_of(service_times)
    if want:
        return want <= service_times_of(page_text)
    bare_want = bare_clock_times(service_times)
    if bare_want:
        return bare_want <= bare_clock_times(page_text)
    return False


def evaluate_live_pages(
    subject: Subject,
    addr_res: Mapping[str, object],
    svc_res: Mapping[str, object],
    *,
    checked_at: str | None = None,
    max_year: int | None = None,
) -> dict[str, str]:
    """Produce one receipt row (no page text) from two Fetcher results."""
    ts = checked_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    addr_verdict = str(addr_res.get("verdict") or "fetch_failed")
    svc_verdict = str(svc_res.get("verdict") or "fetch_failed")
    addr_text = str(addr_res.get("text") or "") if addr_verdict == "fetched" else ""
    svc_text = str(svc_res.get("text") or "") if svc_verdict == "fetched" else ""

    addr_ok = addr_verdict == "fetched" and excerpt_supports_street(addr_text, subject.street_address)
    svc_ok = svc_verdict == "fetched" and check_live_service_times(svc_text, subject.service_times)

    texts = [t for t in dict.fromkeys((addr_text, svc_text)) if t]
    years = [y for y in (live_page_newest_year(t, max_year=max_year) for t in texts) if y is not None]
    newest = max(years) if years else None

    if addr_verdict != "fetched":
        verdict = addr_verdict
    elif svc_verdict != "fetched":
        verdict = svc_verdict
    elif not addr_ok or not svc_ok:
        verdict = "mismatch"
    elif newest is not None and newest < CALL_FIRST_MIN_YEAR:
        verdict = "stale_pre2023"
    else:
        verdict = "verified"

    def _status(res: Mapping[str, object]) -> str:
        val = res.get("http_status")
        return "" if val is None or val == "" else str(val)

    return {
        "subject_type": subject.subject_type,
        "subject_id": subject.subject_id,
        "fingerprint": subject.fingerprint,
        "verdict": verdict,
        "address_ok": "true" if addr_ok else "false",
        "service_ok": "true" if svc_ok else "false",
        "newest_year": "" if newest is None else str(newest),
        "address_http_status": _status(addr_res),
        "service_http_status": _status(svc_res),
        "checked_at": ts,
    }


def _parse_ts(raw: str) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_receipt_fresh(
    receipt: Mapping[str, str] | None,
    fingerprint: str,
    *,
    now: datetime,
    max_age_days: int = 30,
    retry_failed_hours: int = 24,
) -> bool:
    """True when an existing receipt matches fingerprint and has not expired."""
    if not receipt or not fingerprint or receipt.get("fingerprint") != fingerprint:
        return False
    checked = _parse_ts(receipt.get("checked_at", ""))
    if checked is None:
        return False
    age = now - checked
    if age < timedelta(seconds=-3600):
        return False
    if receipt.get("verdict") in TRANSIENT_VERDICTS:
        return age <= timedelta(hours=retry_failed_hours)
    return age <= timedelta(days=max_age_days)


def _subject_from_row(subject_type: str, subject_id: str, row: Mapping[str, str]) -> Subject | None:
    street = (row.get("street_address") or "").strip()
    svc = (row.get("service_times_verbatim") or row.get("service_times") or "").strip()
    au = (row.get("address_source_url") or "").strip()
    su = (row.get("service_source_url") or "").strip()
    fp = call_first_live_fingerprint(street, svc, au, su)
    if not fp:
        return None
    return Subject(
        subject_type=subject_type,
        subject_id=subject_id,
        street_address=street,
        service_times=svc,
        address_source_url=au,
        service_source_url=su,
        fingerprint=fp,
    )


def load_subjects_from_input(path: Path) -> list[Subject]:
    out: list[Subject] = []
    with path.open(encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            stype = (row.get("subject_type") or "").strip()
            sid = (row.get("subject_id") or "").strip()
            if not stype or not sid:
                continue
            subj = _subject_from_row(stype, sid, row)
            if subj is not None:
                out.append(subj)
    return out


def _verified_groups(seeds_dir: Path) -> set[tuple[str, str, str]]:
    path = seeds_dir / "source_checks.csv"
    if not path.is_file():
        return set()
    verified: set[tuple[str, str, str]] = set()
    with path.open(encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            if (row.get("verdict") or "").strip() == "verified":
                verified.add((
                    (row.get("subject_type") or "").strip(),
                    (row.get("subject_id") or "").strip(),
                    (row.get("fact_group") or "").strip(),
                ))
    return verified


def _seed_row_eligible(row: Mapping[str, str], subject_type: str, sid: str, verified: set[tuple[str, str, str]]) -> bool:
    if (row.get("status") or "").strip() != "unresolved":
        return False
    if (row.get("address_source_type") or "").strip() != "own_site":
        return False
    if (row.get("service_source_type") or "").strip() != "own_site":
        return False
    if (row.get("address_is_worship_location") or "").strip().lower() != "yes":
        return False
    if (row.get("call_first_note_blocked") or "").strip().lower() == "true":
        return False
    if (row.get("call_first_pre2023_stale") or "").strip().lower() == "true":
        return False
    has_website = bool((row.get("official_url") or "").strip()) and (row.get("url_evidence") or "name_only").strip() != "name_only"
    has_phone = (
        bool((row.get("phone") or "").strip())
        and (row.get("phone_source_type") or "").strip() == "own_site"
        and (subject_type, sid, "phone") in verified
    )
    if not (has_website or has_phone):
        return False
    if (subject_type, sid, "address") not in verified:
        return False
    if (subject_type, sid, "service") not in verified:
        return False
    return True


def load_subjects_from_seeds(seeds_dir: Path) -> list[Subject]:
    verified = _verified_groups(seeds_dir)
    if not verified:
        return []
    out: list[Subject] = []
    for filename, stype, id_col in (
        ("muse_results.csv", "church", "church_id"),
        ("muse_candidates.csv", "candidate", "candidate_id"),
    ):
        path = seeds_dir / filename
        if not path.is_file():
            continue
        with path.open(encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                sid = (row.get(id_col) or "").strip()
                if not sid or not _seed_row_eligible(row, stype, sid, verified):
                    continue
                subj = _subject_from_row(stype, sid, row)
                if subj is not None:
                    out.append(subj)
    return out


def write_receipts_atomic(path: Path, receipts: Mapping[tuple[str, str], Mapping[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(RECEIPT_COLS), lineterminator="\n")
            writer.writeheader()
            for key in sorted(receipts):
                row = receipts[key]
                writer.writerow({col: row.get(col, "") for col in RECEIPT_COLS})
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


async def run_check(
    subjects: list[Subject],
    existing: Mapping[tuple[str, str], dict[str, str]],
    *,
    timeout_seconds: float = 600.0,
    max_age_days: int = 30,
    retry_failed_hours: int = 24,
    max_subjects: int | None = None,
    concurrency: int | None = None,
    force: bool = False,
    fetcher_factory=None,
    now: datetime | None = None,
) -> tuple[dict[tuple[str, str], dict[str, str]], dict[str, object]]:
    started = time.monotonic()
    deadline = started + max(0.0, float(timeout_seconds))
    current_time = now or datetime.now(timezone.utc)
    receipts: dict[tuple[str, str], dict[str, str]] = {k: dict(v) for k, v in existing.items()}

    pending: list[Subject] = []
    cached = 0
    for subj in subjects:
        key = (subj.subject_type, subj.subject_id)
        if not force and is_receipt_fresh(
            receipts.get(key),
            subj.fingerprint,
            now=current_time,
            max_age_days=max_age_days,
            retry_failed_hours=retry_failed_hours,
        ):
            cached += 1
        else:
            pending.append(subj)

    total_pending = len(pending)
    if max_subjects is not None and max_subjects >= 0:
        pending = pending[:max_subjects]

    if not pending:
        return receipts, {
            "step": "call_first_live",
            "status": "ok",
            "eligible": len(subjects),
            "cached": cached,
            "checked": 0,
            "updated": 0,
            "remaining": 0,
            "verdicts": {},
            "elapsed_s": round(time.monotonic() - started, 2),
        }

    # Deduplicate URLs across pending subjects; sort for deterministic runs.
    urls = sorted({u for s in pending for u in (s.address_source_url, s.service_source_url) if u})
    fetched: dict[str, dict] = {}
    timed_out = False

    async def _fetch_all(fetcher) -> None:
        nonlocal timed_out
        if concurrency is not None and concurrency > 0 and hasattr(fetcher, "sem"):
            fetcher.sem = asyncio.Semaphore(concurrency)
        max_in_flight = max(1, (concurrency or recheck_sources.HOST_CONCURRENCY) * 2)
        queue = list(urls)
        in_flight: dict[asyncio.Task, str] = {}

        def _schedule() -> None:
            while queue and len(in_flight) < max_in_flight and time.monotonic() < deadline:
                u = queue.pop(0)
                task = asyncio.create_task(fetcher.fetch(u))
                in_flight[task] = u

        _schedule()
        while in_flight:
            remaining_s = deadline - time.monotonic()
            if remaining_s <= 0:
                timed_out = True
                break
            done, _ = await asyncio.wait(
                in_flight.keys(),
                timeout=remaining_s,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                timed_out = True
                break
            for task in done:
                u = in_flight.pop(task)
                try:
                    fetched[u] = task.result()
                except Exception as exc:
                    fetched[u] = {"verdict": "fetch_failed", "note": type(exc).__name__}
            _schedule()

        if in_flight:
            for task in in_flight:
                task.cancel()
            await asyncio.gather(*in_flight.keys(), return_exceptions=True)

        if queue:
            timed_out = True

    if fetcher_factory is not None:
        await _fetch_all(fetcher_factory())
    else:
        async with httpx.AsyncClient(headers={"User-Agent": recheck_sources.USER_AGENT}) as client:
            await _fetch_all(recheck_sources.Fetcher(client))

    checked_at = current_time.strftime("%Y-%m-%dT%H:%M:%SZ")
    max_year = current_time.year + 1
    checked = 0
    updated = 0
    verdicts: Counter[str] = Counter()
    for subj in pending:
        ar = fetched.get(subj.address_source_url)
        sr = fetched.get(subj.service_source_url)
        if ar is None or sr is None:
            continue
        rec = evaluate_live_pages(subj, ar, sr, checked_at=checked_at, max_year=max_year)
        key = (subj.subject_type, subj.subject_id)
        if receipts.get(key) != rec:
            updated += 1
        receipts[key] = rec
        checked += 1
        verdicts[rec["verdict"]] += 1

    remaining = max(0, total_pending - checked)
    summary: dict[str, object] = {
        "step": "call_first_live",
        "status": "timed_out" if timed_out and remaining > 0 else "ok",
        "eligible": len(subjects),
        "cached": cached,
        "checked": checked,
        "updated": updated,
        "remaining": remaining,
        "verdicts": dict(sorted(verdicts.items())),
        "elapsed_s": round(time.monotonic() - started, 2),
    }
    return receipts, summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Live-page verification for call-first churches.")
    ap.add_argument("--seeds-dir", type=Path, default=Path(os.environ.get("CHURCHMAP_SEEDS_DIR", str(DEFAULT_SEEDS_DIR))))
    ap.add_argument("--input", type=Path, default=None, help="Optional CSV of subjects to check instead of generated seeds.")
    ap.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help=f"Receipt CSV path (default: {DEFAULT_OUTPUT}).")
    ap.add_argument("--timeout-seconds", type=float, default=600.0, help="Wall-clock deadline in seconds (default: 600).")
    ap.add_argument("--max-age-days", type=int, default=30, help="Reuse matching decisive receipts up to this many days old.")
    ap.add_argument("--retry-failed-hours", type=int, default=24, help="Reuse matching transient fetch_failed receipts for this many hours.")
    ap.add_argument("--max-subjects", type=int, default=None, help="Cap subjects checked in this run.")
    ap.add_argument("--concurrency", type=int, default=None, help="Max concurrent hosts (default: recheck_sources.HOST_CONCURRENCY).")
    ap.add_argument("--force", action="store_true", help="Ignore cached receipts and re-fetch all subjects.")
    args = ap.parse_args(argv)

    subjects = load_subjects_from_input(args.input) if args.input else load_subjects_from_seeds(args.seeds_dir)
    existing = load_call_first_receipts(args.output)
    receipts, summary = asyncio.run(
        run_check(
            subjects,
            existing,
            timeout_seconds=args.timeout_seconds,
            max_age_days=args.max_age_days,
            retry_failed_hours=args.retry_failed_hours,
            max_subjects=args.max_subjects,
            concurrency=args.concurrency,
            force=args.force,
        )
    )
    if summary["updated"] or (not args.output.exists() and receipts):
        write_receipts_atomic(args.output, receipts)
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
