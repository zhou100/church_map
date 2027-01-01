#!/usr/bin/env python3
"""Live-page verification for the "call first" group (Proposal 3).

Before a church or new congregation can enter ``call_first``, its cited own-site
pages must currently be reachable and show:

  1. the verified street address,
  2. every verified service clock time, and
  3. no pre-2023-only date or copyright year (when a date or copyright year is
     present on the live page, the newest one must be >= 2023).

Reuses ``recheck_sources.Fetcher`` (ChurchMapBot user agent, robots.txt, public
IP checks on every redirect hop, 2 s per-host delay, never-fetch hosts),
``validate_returns`` address/service matchers, and the incremental receipt
semantics of ``analytics/scripts/probe_websites.py``:

  * verified receipts live 30 days and are refreshed proactively before expiry
    (default: 5 days before expiry, i.e. starting at age 25 days);
  * non-verified receipts (mismatch, stale pre-2023, 404/410, robots) are
    reused for 7 days; temporary failures (timeout, 408/425/429, 5xx) for 1 day;
  * only new, changed, or due rows are fetched, oldest first;
  * a temporary failure preserves an earlier matching ``verified`` receipt
    (retaining its original ``checked_at`` and updating ``last_attempt_at``),
    while a loaded page that conflicts (mismatch / stale pre-2023) or a
    decisive non-temporary error replaces it;
  * completed rows are flushed atomically (temp file + fsync + ``os.replace``)
    as they finish, inside an internal time budget (default 540 s, leaving
    margin under the 600 s intake timeout).

Writes a compact, private receipt CSV at
``muse_handoff/returns/recheck/call_first_live.csv`` containing NO page text,
excerpts, church names, addresses, phones, or URLs. Prints a counts-only JSON
summary to stdout.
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
import probe_websites  # noqa: E402
import recheck_sources  # noqa: E402
from validate_returns import excerpt_supports_street, service_times_of  # noqa: E402

DEFAULT_SEEDS_DIR = ROOT / "analytics" / "dbt" / "seeds"
DEFAULT_OUTPUT = ROOT / "muse_handoff" / "returns" / "recheck" / RECEIPT_FILENAME
DEFAULT_TIME_BUDGET_S = probe_websites.DEFAULT_TIME_BUDGET_S
DEFAULT_VERIFIED_DAYS = probe_websites.VERIFIED_TTL.days
DEFAULT_NOT_VERIFIED_DAYS = probe_websites.NOT_VERIFIED_TTL.days
DEFAULT_RETRY_FAILED_HOURS = int(probe_websites.TEMPORARY_TTL.total_seconds() // 3600)
DEFAULT_REFRESH_BEFORE_EXPIRY_DAYS = 5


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


def is_temporary_live_failure(
    addr_res: Mapping[str, object],
    svc_res: Mapping[str, object],
) -> bool:
    """True when fetching failed temporarily (never when a decisive error occurred).

    Matches ``probe_websites.is_temporary_failure`` (timeout, 408/425/429, 5xx,
    or transient network error). If one page returned a decisive failure such as
    ``source_gone`` (404/410) or ``robots_blocked``, returns False so the error
    is recorded instead of hidden behind a transient failure on the other page.
    """
    av = str(addr_res.get("verdict") or "fetch_failed")
    sv = str(svc_res.get("verdict") or "fetch_failed")
    a_temp = probe_websites.is_temporary_failure(dict(addr_res))
    s_temp = probe_websites.is_temporary_failure(dict(svc_res))
    if not (a_temp or s_temp):
        return False
    if av != "fetched" and not a_temp:
        return False
    if sv != "fetched" and not s_temp:
        return False
    return True


def _receipt_is_temporary_failure(receipt: Mapping[str, str]) -> bool:
    if (receipt.get("verdict") or "").strip().casefold() != "fetch_failed":
        return False
    statuses = [
        (receipt.get("address_http_status") or "").strip(),
        (receipt.get("service_http_status") or "").strip(),
    ]
    non_empty = [s for s in statuses if s]
    if not non_empty:
        return True
    for s in non_empty:
        try:
            code = int(float(s))
        except (TypeError, ValueError):
            continue
        if code in (408, 425, 429) or 500 <= code <= 599:
            return True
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
        "last_attempt_at": ts,
    }


def apply_live_result(
    previous: Mapping[str, str] | None,
    subject: Subject,
    addr_res: Mapping[str, object],
    svc_res: Mapping[str, object],
    *,
    checked_at: str | None = None,
    max_year: int | None = None,
) -> tuple[dict[str, str], bool]:
    """Merge one live check with an earlier matching receipt.

    Returns ``(row, preserved)``. On a temporary failure, an earlier matching
    ``verified`` row is preserved with its original ``checked_at`` intact and
    only ``last_attempt_at`` updated. A loaded page that conflicts (``mismatch``
    or ``stale_pre2023``) or a decisive error always replaces the earlier row.
    """
    ts = checked_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if (
        previous is not None
        and previous.get("fingerprint") == subject.fingerprint
        and previous.get("verdict") == "verified"
        and is_temporary_live_failure(addr_res, svc_res)
    ):
        preserved = {col: str(previous.get(col) or "") for col in RECEIPT_COLS}
        preserved["last_attempt_at"] = ts
        return preserved, True
    return evaluate_live_pages(subject, addr_res, svc_res, checked_at=ts, max_year=max_year), False


def is_receipt_fresh(
    receipt: Mapping[str, str] | None,
    fingerprint: str,
    *,
    now: datetime,
    max_age_days: int = DEFAULT_VERIFIED_DAYS,
    refresh_before_expiry_days: int = DEFAULT_REFRESH_BEFORE_EXPIRY_DAYS,
    not_verified_days: int = DEFAULT_NOT_VERIFIED_DAYS,
    retry_failed_hours: int = DEFAULT_RETRY_FAILED_HOURS,
) -> bool:
    """True when a matching receipt does not need a live fetch yet."""
    if not receipt or not fingerprint or receipt.get("fingerprint") != fingerprint:
        return False
    now_utc = now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    checked = probe_websites.parse_time(receipt.get("checked_at"))
    attempted = probe_websites.parse_time(receipt.get("last_attempt_at"))
    if checked is not None and now_utc - checked < timedelta(seconds=-3600):
        return False
    verdict = (receipt.get("verdict") or "").strip().casefold()
    retry_ttl = timedelta(hours=max(0, retry_failed_hours))
    if verdict == "verified":
        refresh_after = max(timedelta(0), timedelta(days=max_age_days) - timedelta(days=max(0, refresh_before_expiry_days)))
        if checked is not None and now_utc - checked < refresh_after:
            return True
        if attempted is not None and now_utc - attempted < retry_ttl:
            return True
        return False
    times = [t for t in (checked, attempted) if t is not None]
    if not times:
        return False
    latest = max(times)
    ttl = retry_ttl if _receipt_is_temporary_failure(receipt) else timedelta(days=max(0, not_verified_days))
    return now_utc - latest < ttl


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
    if (row.get("status") or "").strip() not in ("unresolved", "active"):
        return False
    if (row.get("address_source_type") or "").strip() not in ("own_site", "denomination"):
        return False
    if (row.get("service_source_type") or "").strip() not in ("own_site", "denomination"):
        return False
    if (row.get("address_is_worship_location") or "").strip().lower() != "yes":
        return False
    if (row.get("call_first_note_blocked") or "").strip().lower() == "true":
        return False
    # Old Facebook dates do not block a live check: the live page decides
    # whether the own website is current (R6).
    has_website = (
        bool((row.get("official_url") or "").strip())
        and (
            (row.get("url_evidence") or "name_only").strip() != "name_only"
            or (row.get("website_live_verified") or "").strip().lower() == "true"
        )
    )
    has_phone = (
        bool((row.get("phone") or "").strip())
        and (row.get("phone_source_type") or "").strip() in ("own_site", "denomination")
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
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _plan_pending(
    subjects: list[Subject],
    receipts: Mapping[tuple[str, str], Mapping[str, str]],
    *,
    now: datetime,
    max_age_days: int,
    refresh_before_expiry_days: int,
    not_verified_days: int,
    retry_failed_hours: int,
    force: bool,
) -> tuple[list[tuple[Subject, Mapping[str, str] | None]], int]:
    """Return (oldest-first pending (subject, matching_previous) list, cached count)."""
    cached = 0
    queued: list[tuple[str, str, str, Subject, Mapping[str, str] | None]] = []
    for subj in subjects:
        key = (subj.subject_type, subj.subject_id)
        prev = receipts.get(key)
        matches = prev is not None and prev.get("fingerprint") == subj.fingerprint
        if matches and not force and is_receipt_fresh(
            prev,
            subj.fingerprint,
            now=now,
            max_age_days=max_age_days,
            refresh_before_expiry_days=refresh_before_expiry_days,
            not_verified_days=not_verified_days,
            retry_failed_hours=retry_failed_hours,
        ):
            cached += 1
            continue
        if matches and prev is not None:
            ts = probe_websites.parse_time(prev.get("checked_at")) or probe_websites.parse_time(prev.get("last_attempt_at"))
            sort_key = ts.isoformat() if ts is not None else ""
            queued.append((sort_key, subj.subject_type, subj.subject_id, subj, prev))
        else:
            queued.append(("", subj.subject_type, subj.subject_id, subj, None))
    queued.sort(key=lambda item: (item[0], item[1], item[2]))
    return [(subj, prev) for _, _, _, subj, prev in queued], cached


async def run_check(
    subjects: list[Subject],
    existing: Mapping[tuple[str, str], dict[str, str]],
    *,
    out_path: Path | None = None,
    timeout_seconds: float = DEFAULT_TIME_BUDGET_S,
    max_age_days: int = DEFAULT_VERIFIED_DAYS,
    refresh_before_expiry_days: int = DEFAULT_REFRESH_BEFORE_EXPIRY_DAYS,
    not_verified_days: int = DEFAULT_NOT_VERIFIED_DAYS,
    retry_failed_hours: int = DEFAULT_RETRY_FAILED_HOURS,
    max_subjects: int | None = None,
    concurrency: int | None = None,
    force: bool = False,
    fetcher_factory=None,
    now: datetime | None = None,
) -> tuple[dict[tuple[str, str], dict[str, str]], dict[str, object]]:
    started = time.monotonic()
    deadline = started + max(0.0, float(timeout_seconds))
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    else:
        current_time = current_time.astimezone(timezone.utc)
    receipts: dict[tuple[str, str], dict[str, str]] = {k: dict(v) for k, v in existing.items()}

    pending, cached = _plan_pending(
        subjects,
        receipts,
        now=current_time,
        max_age_days=max_age_days,
        refresh_before_expiry_days=refresh_before_expiry_days,
        not_verified_days=not_verified_days,
        retry_failed_hours=retry_failed_hours,
        force=force,
    )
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
            "preserved": 0,
            "remaining": total_pending,
            "verdicts": {},
            "elapsed_s": round(time.monotonic() - started, 2),
        }

    # Deduplicate URLs in oldest-first priority order so the budget serves
    # unseen and oldest-expiring subjects first.
    urls: list[str] = list(dict.fromkeys(
        u for subj, _ in pending for u in (subj.address_source_url, subj.service_source_url) if u
    ))
    by_url: dict[str, list[tuple[Subject, Mapping[str, str] | None]]] = {}
    for item in pending:
        subj, _ = item
        for u in dict.fromkeys((subj.address_source_url, subj.service_source_url)):
            by_url.setdefault(u, []).append(item)

    checked_at = current_time.strftime("%Y-%m-%dT%H:%M:%SZ")
    max_year = current_time.year + 1
    fetched: dict[str, dict] = {}
    completed_keys: set[tuple[str, str]] = set()
    checked = 0
    updated = 0
    preserved = 0
    verdicts: Counter[str] = Counter()
    timed_out = False

    def _record_ready(url: str) -> None:
        nonlocal checked, updated, preserved
        dirty = False
        for subj, prev in by_url.get(url, ()):
            key = (subj.subject_type, subj.subject_id)
            if key in completed_keys:
                continue
            ar = fetched.get(subj.address_source_url)
            sr = fetched.get(subj.service_source_url)
            if ar is None or sr is None:
                continue
            completed_keys.add(key)
            rec, was_preserved = apply_live_result(prev, subj, ar, sr, checked_at=checked_at, max_year=max_year)
            if receipts.get(key) != rec:
                updated += 1
                dirty = True
            receipts[key] = rec
            checked += 1
            if was_preserved:
                preserved += 1
            verdicts[rec["verdict"]] += 1
        if dirty and out_path is not None:
            write_receipts_atomic(out_path, receipts)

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
                in_flight[asyncio.create_task(fetcher.fetch(u))] = u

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
                except asyncio.CancelledError:
                    continue
                except Exception as exc:
                    fetched[u] = {"verdict": "fetch_failed", "note": type(exc).__name__}
                _record_ready(u)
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

    remaining = max(0, total_pending - checked)
    summary: dict[str, object] = {
        "step": "call_first_live",
        "status": "timed_out" if timed_out and remaining > 0 else "ok",
        "eligible": len(subjects),
        "cached": cached,
        "checked": checked,
        "updated": updated,
        "preserved": preserved,
        "remaining": remaining,
        "verdicts": dict(sorted(verdicts.items())),
        "elapsed_s": round(time.monotonic() - started, 2),
    }
    return receipts, summary


def default_time_budget() -> float:
    raw = os.environ.get("CHURCHMAP_CALL_FIRST_BUDGET")
    if raw:
        try:
            val = float(raw)
        except ValueError:
            val = 0.0
        if val > 0:
            return val
    outer = os.environ.get("CHURCHMAP_CALL_FIRST_TIMEOUT")
    if outer:
        try:
            val = float(outer)
        except ValueError:
            val = 0.0
        if val > 0:
            return probe_websites.budget_below(val)
    return DEFAULT_TIME_BUDGET_S


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Live-page verification for call-first churches.")
    ap.add_argument("--seeds-dir", type=Path, default=Path(os.environ.get("CHURCHMAP_SEEDS_DIR", str(DEFAULT_SEEDS_DIR))))
    ap.add_argument("--input", type=Path, default=None, help="Optional CSV of subjects to check instead of generated seeds.")
    ap.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help=f"Receipt CSV path (default: {DEFAULT_OUTPUT}).")
    ap.add_argument("--timeout-seconds", "--time-budget-seconds", "--time-budget", "--budget-seconds",
                    dest="timeout_seconds", type=float, default=None,
                    help=f"Wall-clock time budget in seconds (default: {int(DEFAULT_TIME_BUDGET_S)}).")
    ap.add_argument("--max-age-days", type=int, default=DEFAULT_VERIFIED_DAYS,
                    help="Verified receipt lifetime in days (default: 30).")
    ap.add_argument("--refresh-before-expiry-days", type=int, default=DEFAULT_REFRESH_BEFORE_EXPIRY_DAYS,
                    help="Proactively refresh verified receipts this many days before expiry (default: 5).")
    ap.add_argument("--not-verified-days", type=int, default=DEFAULT_NOT_VERIFIED_DAYS,
                    help="Reuse non-verified decisive receipts for this many days (default: 7).")
    ap.add_argument("--retry-failed-hours", type=int, default=DEFAULT_RETRY_FAILED_HOURS,
                    help="Wait this many hours before retrying a temporary failure (default: 24).")
    ap.add_argument("--max-subjects", type=int, default=None, help="Cap subjects checked in this run.")
    ap.add_argument("--concurrency", type=int, default=None, help="Max concurrent hosts (default: recheck_sources.HOST_CONCURRENCY).")
    ap.add_argument("--force", action="store_true", help="Ignore cached receipts and re-fetch all subjects.")
    args = ap.parse_args(argv)

    budget = args.timeout_seconds if args.timeout_seconds is not None else default_time_budget()
    subjects = load_subjects_from_input(args.input) if args.input else load_subjects_from_seeds(args.seeds_dir)
    existing = load_call_first_receipts(args.output)
    receipts, summary = asyncio.run(
        run_check(
            subjects,
            existing,
            out_path=args.output,
            timeout_seconds=budget,
            max_age_days=args.max_age_days,
            refresh_before_expiry_days=args.refresh_before_expiry_days,
            not_verified_days=args.not_verified_days,
            retry_failed_hours=args.retry_failed_hours,
            max_subjects=args.max_subjects,
            concurrency=args.concurrency,
            force=args.force,
        )
    )
    if not args.output.exists() and receipts:
        write_receipts_atomic(args.output, receipts)
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
