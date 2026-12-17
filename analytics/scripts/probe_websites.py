"""Live-probe official websites whose Muse URL evidence is only name-only/blank.

Proposal 4: a website marked ``url_evidence = 'name_only'`` (or blank) is accepted
only when a live HTTP-200 fetch of the page shows the church's street address, or
its name and city, and no conflicting street address. The probe respects robots.txt,
public-IP and per-host rules through recheck_sources.Fetcher and writes only a
small receipt in analytics/exports/website_probes.csv (no page text or excerpts).

The receipt is incremental. A row is reused while its URL, expected name, street
and city still match: verified for 30 days, not verified for 7 days and temporary
failures (timeout, 429, 5xx) for 1 day. Only new, changed or expired rows are
fetched, oldest first. Results are saved atomically as they complete; a temporary
failure never overwrites an earlier verified row that still matches, while a page
that loads and shows a conflict does. The run has an internal time budget below
the outer intake timeout and exits cleanly after saving completed work.

Probe after build_seeds.py has created the seeds, then run build_seeds.py again so
the seed carries ``website_live_verified=true`` for verified rows::

    python analytics/scripts/probe_websites.py
    python analytics/scripts/build_seeds.py

The receipt stores the URL, expected name/address/city and the verdict so a later
address or URL change invalidates the proof in build_seeds.py.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import sys
import time

import httpx

ROOT = Path(__file__).resolve().parents[2]
EXPORTS = ROOT / "analytics" / "exports"
SEEDS = ROOT / "analytics" / "dbt" / "seeds"
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "muse_handoff"))

import recheck_sources as rs  # noqa: E402
from validate_returns import excerpt_supports_street, street_key  # noqa: E402

OUT_COLS = ["subject_type", "subject_id", "official_url", "expected_name", "expected_street",
            "expected_city", "verdict", "match", "http_status", "checked_at", "note",
            "last_attempt_at"]
IDENTITY_COLS = ("subject_type", "subject_id", "official_url", "expected_name",
                 "expected_street", "expected_city")
VERIFIED_TTL = timedelta(days=30)
NOT_VERIFIED_TTL = timedelta(days=7)
TEMPORARY_TTL = timedelta(days=1)
DEFAULT_TIME_BUDGET_S = 540.0

_SUFFIX = (r"(?:street|st|avenue|ave|road|rd|boulevard|blvd|drive|dr|lane|ln|court|ct|way|"
           r"place|pl|circle|cir|highway|hwy|parkway|pkwy|terrace|ter|plaza|plz|square|sq|"
           r"alley|aly|expressway|expy|center|ctr|real)")
_ADDRESS_RE = re.compile(
    r"(?<![A-Za-z0-9])(\d{1,6}[A-Za-z]?)\s+"
    r"((?:(?:N|S|E|W|NE|NW|SE|SW|North|South|East|West)\.?\s+)?"
    r"(?:[A-Za-z0-9][A-Za-z0-9'\-\.]*\s+){1,5}?" + _SUFFIX + r")\.?(?![A-Za-z0-9])",
    re.I)


def _compact(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (text or "").casefold())


def name_on_page(name: str, text: str) -> bool:
    key = _compact(name)
    return len(key) >= 3 and key in _compact(text)


def city_on_page(city: str, text: str) -> bool:
    tokens = re.findall(r"[a-z0-9]+", (city or "").casefold())
    if not tokens:
        return False
    pattern = r"(?<![a-z0-9])" + r"[\W_]*".join(map(re.escape, tokens)) + r"(?![a-z0-9])"
    return re.search(pattern, (text or "").casefold()) is not None


def extract_street_keys(text: str) -> list[tuple[str, tuple[str, ...]]]:
    """Normalized (house number, street tokens) for street addresses visible on a page."""
    keys = []
    for m in _ADDRESS_RE.finditer(text or ""):
        key = street_key(m.group(0))
        if key and key not in keys:
            keys.append(key)
    return keys


def _same_address(a: tuple[str, tuple[str, ...]], b: tuple[str, tuple[str, ...]]) -> bool:
    return a[0] == b[0] and a[1] == b[1]


def verify_website_text(text: str, name: str, street: str, city: str) -> dict:
    """Check one fetched page against the church's expected identity and address.

    Returns ``{"verdict": "verified"|"not_verified", "match": "street"|"name_city"|"",
    "note": reason}``. A conflicting street address on the page always fails, even when
    the expected street or the church name and city also appear.
    """
    expected = street_key(street or "")
    found = extract_street_keys(text)
    conflicting = [key for key in found if expected is None or not _same_address(key, expected)]
    if conflicting:
        return {"verdict": "not_verified", "match": "", "note": "conflicting_street"}
    if expected is not None and excerpt_supports_street(text or "", street or ""):
        return {"verdict": "verified", "match": "street", "note": ""}
    if name and city and name_on_page(name, text or "") and city_on_page(city, text or ""):
        return {"verdict": "verified", "match": "name_city", "note": ""}
    return {"verdict": "not_verified", "match": "", "note": "no_street_or_name_city"}


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _fmt_time(value: datetime) -> str:
    return _as_utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return _as_utc(parsed)


def _text_key(value) -> str:
    return " ".join(str(value or "").split()).casefold()


def _url_key(value) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower()
                  .replace("http://", "").replace("https://", "").replace("www.", ""))


def _subject_key(row: dict) -> tuple[str, str]:
    return (str(row.get("subject_type") or "").strip(), str(row.get("subject_id") or "").strip())


def identity_matches(row: dict, target: dict) -> bool:
    """True while URL, expected name, street and city still match the current row."""
    if not row or not target:
        return False
    if _subject_key(row) != _subject_key(target):
        return False
    return (
        _url_key(row.get("official_url")) == _url_key(target.get("official_url"))
        and _text_key(row.get("expected_name")) == _text_key(target.get("expected_name"))
        and _text_key(row.get("expected_street")) == _text_key(target.get("expected_street"))
        and _text_key(row.get("expected_city")) == _text_key(target.get("expected_city"))
    )


def is_temporary_failure(row: dict) -> bool:
    """Timeout, 429, 408/425 or any 5xx failed fetch (never a loaded page)."""
    if _text_key(row.get("verdict")) != "fetch_failed":
        return False
    status = str(row.get("http_status") or "").strip()
    if status:
        try:
            code = int(float(status))
        except (TypeError, ValueError):
            return False
        return code in (408, 425, 429) or 500 <= code <= 599
    note = _text_key(row.get("note"))
    return (note == "" or any(token in note for token in (
        "timeout", "timed out", "connect", "read", "transport", "remote")))


def row_ttl(row: dict) -> timedelta:
    if _text_key(row.get("verdict")) == "verified":
        return VERIFIED_TTL
    if is_temporary_failure(row):
        return TEMPORARY_TTL
    return NOT_VERIFIED_TTL


def is_reusable(row: dict, now: datetime) -> bool:
    """Whether a matching receipt row is still fresh enough to avoid a fetch."""
    if not row:
        return False
    now = _as_utc(now)
    checked = parse_time(row.get("checked_at"))
    attempted = parse_time(row.get("last_attempt_at"))
    if _text_key(row.get("verdict")) == "verified":
        if checked is not None and now - checked < VERIFIED_TTL:
            return True
        # A temporary failure after expiry keeps the earlier verified row, but
        # waits one day before trying that site again.
        if attempted is not None and now - attempted < TEMPORARY_TTL:
            return True
        return False
    times = [t for t in (checked, attempted) if t is not None]
    if not times:
        return False
    return now - max(times) < row_ttl(row)


def _read_seed(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def website_targets(seeds_dir: Path = SEEDS) -> list[dict]:
    """Name-only/blank official URLs of active, worship-located rows with a verified address.

    Only rows whose status and address are already re-check verified, active,
    worship-located, and have a street address/city are probed: a row needing
    some other fix stays for the normal pipeline rather than spending a live fetch.
    """
    manifest_names = {r.get("church_id", ""): (r.get("name") or "")
                      for r in _read_seed(seeds_dir / "muse_manifest.csv")}
    verified = {(r.get("subject_type", ""), r.get("subject_id", ""), r.get("fact_group", ""))
                for r in _read_seed(seeds_dir / "source_checks.csv")
                if (r.get("verdict") or "").strip() == "verified"}
    out = []
    for r in _read_seed(seeds_dir / "muse_results.csv"):
        sid = (r.get("church_id") or "").strip()
        url = (r.get("official_url") or "").strip()
        evidence = (r.get("url_evidence") or "").strip().casefold()
        street = (r.get("street_address") or "").strip()
        city = (r.get("city") or "").strip()
        name = (r.get("current_name") or manifest_names.get(sid, "")).strip()
        if (not url or evidence not in ("", "name_only") or (r.get("status") or "") != "active"
                or (r.get("address_is_worship_location") or "") != "yes"
                or not street or not city or (r.get("duplicate_of_church_id") or "").strip()):
            continue
        if ("church", sid, "status") not in verified or ("church", sid, "address") not in verified:
            continue
        out.append({"subject_type": "church", "subject_id": sid,
                    "official_url": url, "expected_name": name,
                    "expected_street": street, "expected_city": city})
    for r in _read_seed(seeds_dir / "muse_candidates.csv"):
        sid = (r.get("candidate_id") or "").strip()
        url = (r.get("official_url") or "").strip()
        evidence = (r.get("url_evidence") or "").strip().casefold()
        street = (r.get("street_address") or "").strip()
        city = (r.get("city") or "").strip()
        name = (r.get("candidate_name") or "").strip()
        if (not url or evidence not in ("", "name_only") or (r.get("status") or "") != "active"
                or (r.get("address_is_worship_location") or "") != "yes"
                or not street or not city
                or (r.get("possible_match_church_id") or "").strip()
                or (r.get("possible_match_candidate_id") or "").strip()
                or (r.get("duplicate_of_church_id") or "").strip()):
            continue
        if ("candidate", sid, "status") not in verified or ("candidate", sid, "address") not in verified:
            continue
        out.append({"subject_type": "candidate", "subject_id": sid,
                    "official_url": url, "expected_name": name,
                    "expected_street": street, "expected_city": city})
    return sorted(out, key=lambda row: (row["subject_type"], row["subject_id"]))


def load_probes(path: Path) -> list[dict]:
    """Read a receipt CSV; missing file is an empty receipt."""
    path = Path(path)
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = []
        for raw in csv.DictReader(f):
            if not any(str(v or "").strip() for v in raw.values()):
                continue
            rows.append({name: (raw.get(name) or "") for name in OUT_COLS})
        return rows


def plan_probes(targets: list[dict], existing_rows: list[dict] | None = None,
                now: datetime | None = None):
    """Return (receipt rows to keep, fetch jobs oldest first, pending targets).

    A matching row stays in ``rows`` even when expired until its fetch replaces
    it, so a temporary failure can preserve an earlier verified row and a
    timeout keeps the old receipt row for the next run. New/changed rows have no
    baseline row.
    """
    now = _as_utc(now or _utcnow())
    existing = {}
    for row in existing_rows or []:
        key = _subject_key(row)
        if key[0] and key[1]:
            existing[key] = row
    rows: dict[tuple[str, str], dict] = {}
    pending = []
    for target in targets:
        key = _subject_key(target)
        previous = existing.get(key)
        matches = previous is not None and identity_matches(previous, target)
        if matches:
            rows[key] = {name: (previous.get(name) if previous.get(name) is not None else "")
                         for name in OUT_COLS}
            if is_reusable(previous, now):
                continue
            checked = parse_time(previous.get("checked_at")) or parse_time(previous.get("last_attempt_at"))
            sort_key = checked.isoformat() if checked is not None else ""
            pending.append((sort_key, key, target, previous))
        else:
            pending.append(("", key, target, None))
    pending.sort(key=lambda item: (item[0], item[1][0], item[1][1]))
    jobs = []
    by_url: dict[str, dict] = {}
    for _, key, target, previous in pending:
        url = str(target.get("official_url") or "")
        job = by_url.get(url)
        if job is None:
            job = {"url": url, "targets": []}
            by_url[url] = job
            jobs.append(job)
        job["targets"].append((key, target, previous))
    return rows, jobs, pending


def _result_row(target: dict, result: dict, now_iso: str) -> dict:
    row = {name: str(target.get(name) or "") for name in IDENTITY_COLS}
    status = result.get("http_status")
    row.update(
        checked_at=now_iso,
        last_attempt_at=now_iso,
        http_status="" if status is None else str(status),
        verdict=str(result.get("verdict") or "fetch_failed"),
        match="",
        note=str(result.get("note") or ""),
    )
    if result.get("verdict") == "fetched":
        checked = verify_website_text(str(result.get("text") or ""),
                                      row["expected_name"], row["expected_street"],
                                      row["expected_city"])
        row.update(verdict=checked["verdict"], match=checked["match"], note=checked["note"])
    return row


def apply_probe_result(previous: dict | None, target: dict, result: dict,
                       now: datetime | None = None) -> dict:
    """Merge one fetch result, preserving an earlier verified row on temporary failure."""
    now = _as_utc(now or _utcnow())
    now_iso = _fmt_time(now)
    row = _result_row(target, result, now_iso)
    if (previous is not None and _text_key(previous.get("verdict")) == "verified"
            and is_temporary_failure(row)):
        preserved = {name: (previous.get(name) if previous.get(name) is not None else "")
                     for name in OUT_COLS}
        preserved["last_attempt_at"] = now_iso
        return preserved
    return row


def write_probes(rows: list[dict], out_path: Path) -> Path:
    """Atomically replace the receipt: write a sibling temp file, fsync, then os.replace."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(out_path.name + ".tmp")
    try:
        with tmp.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=OUT_COLS, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, out_path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return out_path


async def run_probes(targets: list[dict], existing_rows: list[dict] | None = None,
                     out_path: Path | None = None, *, now: datetime | None = None,
                     budget_seconds: float | None = None,
                     max_in_flight: int | None = None) -> list[dict]:
    """Probe only new/changed/expired targets, saving each result atomically.

    ``budget_seconds`` bounds this run below the outer process timeout. The
    default 540 s leaves margin under the 600 s intake limit. When the budget is
    reached, in-flight fetches are cancelled, completed rows are already on disk,
    and the function returns cleanly; the next run resumes from the receipt.
    """
    now_dt = _as_utc(now or _utcnow())
    if existing_rows is None and out_path is not None:
        existing_rows = load_probes(out_path)
    rows, jobs, pending = plan_probes(targets, existing_rows or [], now_dt)
    budget = DEFAULT_TIME_BUDGET_S if budget_seconds is None else float(budget_seconds)
    deadline = time.monotonic() + max(0.0, budget)
    fetched_jobs = 0
    if jobs:
        try:
            concurrency = int(max_in_flight if max_in_flight is not None
                              else getattr(rs, "HOST_CONCURRENCY", 48) or 1)
        except (TypeError, ValueError):
            concurrency = 48
        concurrency = max(1, concurrency)

        async def write_current() -> None:
            if out_path is not None:
                ordered = [rows[key] for key in sorted(rows)]
                write_probes(ordered, out_path)

        async with httpx.AsyncClient(headers={"User-Agent": rs.USER_AGENT}) as client:
            fetcher = rs.Fetcher(client)
            in_flight: dict[asyncio.Task, dict] = {}
            next_job = 0
            while True:
                while next_job < len(jobs) and len(in_flight) < concurrency:
                    if time.monotonic() >= deadline:
                        break
                    job = jobs[next_job]
                    next_job += 1
                    in_flight[asyncio.create_task(fetcher.fetch(job["url"]))] = job
                if not in_flight:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    for task in list(in_flight):
                        task.cancel()
                    await asyncio.gather(*in_flight, return_exceptions=True)
                    in_flight.clear()
                    break
                done, _ = await asyncio.wait(list(in_flight), timeout=remaining,
                                             return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    for task in list(in_flight):
                        task.cancel()
                    await asyncio.gather(*in_flight, return_exceptions=True)
                    in_flight.clear()
                    break
                for task in done:
                    job = in_flight.pop(task)
                    try:
                        result = task.result()
                    except asyncio.CancelledError:
                        continue
                    except Exception as exc:  # a fetch bug never aborts the receipt
                        result = {"verdict": "fetch_failed", "note": type(exc).__name__}
                    for key, target, previous in job["targets"]:
                        rows[key] = apply_probe_result(previous, target, result, now_dt)
                    fetched_jobs += 1
                    await write_current()
    if out_path is not None and (fetched_jobs or not Path(out_path).exists()):
        ordered = [rows[key] for key in sorted(rows)]
        write_probes(ordered, out_path)
    return [rows[_subject_key(target)] for target in targets if _subject_key(target) in rows]


def budget_below(outer_timeout: float) -> float:
    """Internal budget that leaves margin under the outer process timeout."""
    outer = max(0.0, float(outer_timeout))
    margin = min(60.0, max(0.1, outer * 0.1))
    return max(0.0, outer - margin)


def default_time_budget() -> float:
    """CLI budget: explicit env override, else below the intake timeout env, else 540 s."""
    raw = os.environ.get("CHURCHMAP_WEBSITE_PROBE_BUDGET")
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = 0.0
        if value > 0:
            return value
    outer = os.environ.get("CHURCHMAP_WEBSITE_PROBE_TIMEOUT")
    if outer:
        try:
            value = float(outer)
        except ValueError:
            value = 0.0
        if value > 0:
            return budget_below(value)
    return DEFAULT_TIME_BUDGET_S


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--seeds-dir", type=Path, default=SEEDS)
    ap.add_argument("--out", type=Path, default=EXPORTS / "website_probes.csv")
    ap.add_argument("--time-budget-seconds", "--time-budget", "--budget-seconds",
                    dest="time_budget_seconds", type=float, default=None)
    args = ap.parse_args(argv)
    targets = website_targets(args.seeds_dir)
    budget = args.time_budget_seconds if args.time_budget_seconds is not None else default_time_budget()
    rows = asyncio.run(run_probes(targets, out_path=args.out, budget_seconds=budget))
    from collections import Counter
    counts = Counter(r["verdict"] for r in rows)
    print(f"{len(targets)} name-only/blank official URLs probed -> {args.out.name}: " +
          ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
