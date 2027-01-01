"""Work queue between ChurchMap and Muse through a shared Google Drive folder.

Muse has no API, but it reads and writes a Drive folder that Google Drive for
desktop mirrors locally (default /mnt/g/My Drive/churchmap-handoff; override with
CHURCHMAP_DRIVE). The protocol is in drive/README_FOR_MUSE.md. In short: we write
outbox/WP-xxxx/, status.csv, feedback/ and reference/; Muse writes only
returns/WP-xxxx/, and writes DONE.md (file names + sha256) last.

    python3 muse_handoff/drive_sync.py status
    python3 muse_handoff/drive_sync.py new-discovery --title "Marin County" --state CA \\
        --cities "San Rafael=25,Novato=20,Mill Valley=15" --other "Any other Marin County city=10"
    python3 muse_handoff/drive_sync.py new-leads --title "Bay Area IRS leads" --state CA \\
        --leads muse_handoff/outbox/irs_leads_bay_sample100.csv      # from analytics/scripts/irs_leads.py
    python3 muse_handoff/drive_sync.py new-service-fixes --title "Re-quote 20 schedules" --ids 76632,C-063
    python3 muse_handoff/drive_sync.py new-recheck --title "Unresolved congregations"   # 100 per package
    python3 muse_handoff/drive_sync.py publish WP-0001
    python3 muse_handoff/drive_sync.py pull [--no-recheck] [--no-build] [--no-geocode]

pull copies each newly delivered package into muse_handoff/returns/ as
<kind>_WP0001.csv (build_seeds.py picks those up), records when it arrived in
returns/received.csv, validates it, re-checks its sources, and rebuilds seeds and
dbt. A package that fails validation is not ingested: it goes back to Muse as
feedback/WP-xxxx.md with state needs_fix.

Packages, returns and the known list are built from Muse-derived data and stay
gitignored (muse_handoff/outbox/, muse_handoff/returns/).
"""
from __future__ import annotations

import argparse
import csv
import errno
import hashlib
import importlib.util
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

HANDOFF = Path(__file__).resolve().parent
ROOT = HANDOFF.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from muse_handoff.dataless_io import allow_dataless_materialization  # noqa: E402

# launchd starts pull with dataless-file materialization disabled; Google Drive
# placeholders then fail with EDEADLK. Set the policy before touching DRIVE or
# REGISTRY paths (children such as dbt inherit it).
allow_dataless_materialization()

DRIVE = Path(os.environ.get("CHURCHMAP_DRIVE", "/mnt/g/My Drive/churchmap-handoff"))
OUTBOX = HANDOFF / "outbox"
RET = HANDOFF / "returns"
# Registries can live in the shared private store (CHURCHMAP_REGISTRY_DIR), e.g. on
# Google Drive, so the desktop and the Mac mini read and write one status.csv and
# received.csv.  Unset means the historical local paths.  A registry file may also be
# a symlink into that store: resolve it so write_csv's tmp+rename replaces the real
# file rather than the symlink.
REGISTRY = Path(os.environ["CHURCHMAP_REGISTRY_DIR"]) if os.environ.get("CHURCHMAP_REGISTRY_DIR") else None


def _real(path: Path) -> Path:
    if path.is_symlink():
        try:
            return path.resolve()
        except OSError:
            return path
    return path


# ---------------------------------------------------------------- retries
# Google Drive's File Provider intermittently returns EDEADLK ("Resource
# deadlock avoided"), EINTR or EAGAIN while it hydrates or syncs a placeholder.
# rebuild_sidecar.sh's copy_one already retries those; these helpers do the same
# for this module's Drive calls, with backoff and no retry for any other errno.
TRANSIENT_FS_ERRNOS = frozenset({errno.EDEADLK, errno.EINTR, errno.EAGAIN})
FS_RETRY_ATTEMPTS = 6
FS_RETRY_DELAY = 2  # 2+4+6+8+10 s = 30 s of backoff across six attempts


def _retry_fs(op, *args, **kwargs):
    """Run one filesystem operation, retrying transient File Provider errors."""
    for attempt in range(1, FS_RETRY_ATTEMPTS + 1):
        try:
            return op(*args, **kwargs)
        except OSError as exc:
            if exc.errno not in TRANSIENT_FS_ERRNOS or attempt == FS_RETRY_ATTEMPTS:
                raise
            time.sleep(FS_RETRY_DELAY * attempt)


STATUS = _real((REGISTRY / "status.csv") if REGISTRY else (OUTBOX / "status.csv"))  # mirrored read-only to the Drive root
STATUS_COLS = ["wp_id", "title", "state", "published_at", "started_at", "delivered_at", "ingested_at",
               "done_sha256", "rechecked_sha256", "note", "build_error"]
RECEIVED_COLS = ["file", "wp_id", "received_at", "done_sha256"]
LATE_STAMP = "is after the file was received"

# What Muse returns (name inside returns/WP-xxxx/) -> local kind (<kind>_WP0001.csv).
OUTPUT_KINDS = {"results.csv": "results", "new_candidates.csv": "new_candidates",
                "service_fixes.csv": "service_fixes", "worship_location.csv": "worship_location",
                "lead_outcomes.csv": "lead_outcomes"}
RECHECKED = {"results", "new_candidates", "service_fixes", "worship_location"}  # files that cite sources
LEAD_OUTCOMES = {"active", "closed", "no_trace", "not_a_congregation", "out_of_scope", "already_known"}
LEAD_COLS = ["lead_id", "ein", "irs_name", "irs_street", "irs_city", "irs_zip", "ruling_year"]
OUTCOME_COLS = ["lead_id", "outcome", "known_id", "evidence_url", "evidence_type", "meets_at_irs_address",
                "checked_at", "minutes_spent", "notes"]
REFERENCE = ["BRIEF_v3.md", "results_TEMPLATE_v3.csv", "new_candidates_TEMPLATE_v3.csv",
             "service_fixes_S_TEMPLATE.csv", "worship_location_W_TEMPLATE.csv", "validate_returns.py"]
KNOWN_COLS = ["known_id", "kind", "name", "current_name", "city", "street_address", "website",
              "facebook_page_url", "note"]

WP_RE = re.compile(r"^WP-(\d{4})$")
SHA_RE = re.compile(r"\b([0-9a-f]{64})\b")
BBOX_MARGIN = 0.03  # degrees (~3 km) around the directory pins of the named cities


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def mtime_utc(path: Path) -> str:
    return datetime.fromtimestamp(_retry_fs(path.stat).st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256(path: Path) -> str:
    return hashlib.sha256(_retry_fs(path.read_bytes)).hexdigest()


def read_csv(path: Path) -> list[dict]:
    if not _retry_fs(path.exists):
        return []

    def read_rows():
        with path.open(encoding="utf-8-sig") as f:
            return list(csv.DictReader(f))

    return _retry_fs(read_rows)


SEARCH_EXTRACT_RE = re.compile(r"search[ -]extract", re.I)


def count_search_extract_rows(path: Path) -> int:
    """Rows whose facts were read from a search extract of the exact cited URL (v3.8).

    The citation is allowed because the source re-check is the gate; this count is
    reported on intake so the owner can see how much of a delivery rests on it.
    """
    return sum(1 for r in read_csv(path) if SEARCH_EXTRACT_RE.search(r.get("notes") or ""))


def write_csv(path: Path, cols: list[str], rows: list[dict]) -> None:
    """Write via a temp file and rename, so Drive never syncs a half-written file."""

    def write():
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with tmp.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        tmp.replace(path)

    _retry_fs(write)


def copy_if_changed(src: Path, dst: Path) -> bool:
    if _retry_fs(dst.exists) and sha256(dst) == sha256(src):
        return False

    def copy():
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".tmp")
        shutil.copyfile(src, tmp)
        tmp.replace(dst)

    _retry_fs(copy)
    return True


# ---------------------------------------------------------------- private store
# The Mac sidecar restores returns/outbox/exports from the private store. A pull
# writes returns and re-checks into this checkout's local tree, so copy them back
# into the store after a successful pull; otherwise a fresh Mac (or the next
# rebuild) only sees whatever the desktop left there.

def _private_store_root() -> Path | None:
    explicit = (os.environ.get("CHURCHMAP_PRIVATE_DIR")
                or os.environ.get("CHURCHMAP_PRIVATE_DRIVE"))
    if explicit:
        return Path(explicit)
    sibling = DRIVE.parent / "churchmap-private"
    if _retry_fs(sibling.is_dir):
        return sibling
    return None


def private_returns_target() -> Path | None:
    root = _private_store_root()
    if root is None:
        return None
    candidates = (
        root / "124-analytics" / "muse_handoff" / "returns",
        root / "124-analytics" / "returns",
        root / "muse_handoff" / "returns",
    )
    for candidate in candidates:
        if _retry_fs(candidate.is_dir):
            return candidate
    return root / "124-analytics" / "returns"


def _pull_input_files() -> list[tuple[Path, Path]]:
    """Local files produced by a pull: return files and re-checks with their history."""
    out: list[tuple[Path, Path]] = []
    if not _retry_fs(RET.is_dir):
        return out
    for path in sorted(_retry_fs(lambda: list(RET.iterdir()))):
        if (path.is_file() and not path.name.startswith(".")
                and path.suffix in (".csv", ".md") and not path.name.endswith(".tmp")):
            out.append((path, Path(path.name)))
    recheck = RET / "recheck"
    if _retry_fs(recheck.is_dir):
        for path in sorted(_retry_fs(lambda: list(recheck.rglob("*")))):
            if path.is_file() and not path.name.startswith(".") and not path.name.endswith(".tmp"):
                out.append((path, path.relative_to(RET)))
    return out


def copy_pull_inputs_to_private_store() -> int:
    """Copy local returns and re-checks into the private store; return files changed."""
    target = private_returns_target()
    if target is None:
        return 0
    copied = 0
    for src, rel in _pull_input_files():
        dst = target / rel
        try:
            if _retry_fs(dst.exists) and src.resolve() == dst.resolve():
                continue
        except OSError:
            pass
        _retry_fs(dst.parent.mkdir, parents=True, exist_ok=True)
        if copy_if_changed(src, dst):
            copied += 1
    return copied


# ---------------------------------------------------------------- status

def load_status() -> dict[str, dict]:
    return {r["wp_id"]: r for r in read_csv(STATUS)}


def save_status(status: dict[str, dict]) -> None:
    """Write the registry, merging with what is already on disk.

    A pull loads status.csv once and may save much later; a publisher can add
    packages in between. Merging by wp_id (the in-memory row wins for the rows it
    knows) means a stale snapshot can no longer drop rows, which is how the 685
    published packages were lost on 2026-12-12.
    """
    merged = load_status()
    merged.update(status)
    rows = sorted(merged.values(), key=lambda r: r["wp_id"])
    write_csv(STATUS, STATUS_COLS, rows)
    if _retry_fs(DRIVE.exists):
        copy_if_changed(STATUS, DRIVE / "status.csv")


def cmd_withdraw(args) -> int:
    """Withdraw queued packages without deleting their outbox folders or status rows.

    The caller must hold the shared intake lock (CHURCHMAP_LOCK_HELD=1). A direct
    invocation without that environment re-runs through withdraw_package.sh, which
    acquires the lock first. Any invalid target refuses the whole batch.
    """
    if os.environ.get("CHURCHMAP_LOCK_HELD") != "1":
        wrapper = HANDOFF / "withdraw_package.sh"
        if not wrapper.exists():
            raise SystemExit("withdraw must run under the intake lock (withdraw_package.sh missing)")
        extra = ["--note", args.note] if getattr(args, "note", "") else []
        proc = subprocess.run(["bash", str(wrapper), *args.wp_ids, *extra],
                              env={**os.environ, "CHURCHMAP_PYTHON": sys.executable})
        return proc.returncode
    status = load_status()
    errors, valid = [], []
    for wp in args.wp_ids:
        if not WP_RE.match(wp):
            errors.append(f"{wp}: invalid package id")
            continue
        row = status.get(wp)
        if row is None:
            errors.append(f"{wp}: not in status.csv")
            continue
        if row.get("state") != "queued":
            errors.append(f"{wp}: state is {row.get('state')!r}, not 'queued'")
            continue
        if (row.get("started_at") or "").strip():
            errors.append(f"{wp}: started_at is already set")
            continue
        if _retry_fs((DRIVE / "returns" / wp / "STARTED.md").exists):
            errors.append(f"{wp}: returns/{wp}/STARTED.md exists")
            continue
        valid.append(wp)
    if errors:
        for error in errors:
            print(f"withdraw refused: {error}", file=sys.stderr)
        return 1
    for wp in valid:
        status[wp]["state"] = "withdrawn"
        if getattr(args, "note", ""):
            status[wp]["note"] = args.note
    save_status(status)
    print(f"withdrawn {len(valid)} package(s): " + " ".join(valid))
    return 0


def next_wp_id() -> str:
    used = [int(m.group(1)) for p in OUTBOX.glob("WP-*") if (m := WP_RE.match(p.name))]
    used += [int(m.group(1)) for wp in load_status() if (m := WP_RE.match(wp))]
    return f"WP-{max(used, default=0) + 1:04d}"


def cmd_status(_args) -> int:
    status = load_status()
    if not status:
        print("no packages yet")
    for r in sorted(status.values(), key=lambda r: r["wp_id"]):
        print(f"{r['wp_id']}  {r['state']:10} {r['title'][:50]:50} {r['note']}")
    return 0


# ---------------------------------------------------------------- packages

def known_congregations(state: str, cities: list[str], db: Path, seeds: Path) -> list[dict]:
    """Directory churches around the named cities (bounding box of their pins plus a
    margin, since OSM city labels are often the neighbouring town), plus every Muse
    discovery in those cities."""
    want = {c.lower() for c in cities}
    rows: list[dict] = []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        pins = [(lat, lon) for city, lat, lon in con.execute(
            "select city, latitude, longitude from churches where state = ? and latitude is not null", (state,))
            if (city or "").lower() in want]
        if pins:
            # Trim the outer 2% so a few pins mislabeled with a far-away city name
            # don't stretch the box across the state.
            lats, lons = sorted(p[0] for p in pins), sorted(p[1] for p in pins)
            cut = len(pins) // 50
            lat0, lat1 = lats[cut] - BBOX_MARGIN, lats[-1 - cut] + BBOX_MARGIN
            lon0, lon1 = lons[cut] - BBOX_MARGIN, lons[-1 - cut] + BBOX_MARGIN
            q = ("select church_id, name, city, address, website from churches where state = ? and "
                 "((latitude between ? and ? and longitude between ? and ?) or lower(city) in (%s))"
                 % ",".join("?" * len(want)))
            found = con.execute(q, (state, lat0, lat1, lon0, lon1, *want))
        else:
            found = con.execute("select church_id, name, city, address, website from churches "
                                "where state = ? and lower(city) in (%s)" % ",".join("?" * len(want)),
                                (state, *want))
        for cid, name, city, address, website in found:
            rows.append(dict(known_id=str(cid), kind="directory", name=name or "", current_name="",
                             city=city or "", street_address=address or "", website=website or "",
                             facebook_page_url="", note="directory"))
    finally:
        con.close()
    for r in read_csv(seeds / "muse_candidates.csv"):
        if r["city"].lower() in want:
            rows.append(dict(known_id=r["candidate_id"], kind="candidate", name=r["candidate_name"],
                             current_name=r["current_name_native"], city=r["city"],
                             street_address=r["street_address"], website=r["official_url"],
                             facebook_page_url=r["facebook_page_url"],
                             note=f"found by Muse ({r['task']}); status {r['status']}"))
    rows.sort(key=lambda x: (x["city"], x["name"]))
    return rows


DISCOVERY_TASK = """# {wp_id} — find congregations: {title}

**Rules:** `reference/BRIEF_v3.md` (v3.9) applies in full. How to pick up and deliver: `README_FOR_MUSE.md`.

## What

Find Christian congregations that meet in the cities below and are **not** in `known_congregations.csv`. **A row we can use has dated activity within 12 months, an address, and a way to reach the church.** Search each one as brief section A requires (events, news, sermons, bulletin; Facebook when it helps) before marking it `unresolved` or leaving a fact blank. The caps are maximums, not targets.

- **Find candidates from web search, denomination locators, and IRS EO BMF leads (S3, S4, D12):** for every city, search the web and its denomination locators, and check IRS Exempt Organizations Business Master File (EO BMF) leads (**every page** of a locator you use). Skip the congregations already known, and research **every** new lead (section A) until the city's cap is reached; depth (A6) never means stopping below it. IRS filing addresses are leads only, never the church's address unless the church's own source says so. Use `found_via = web_search`, `denomination_directory`, or `irs_bmf_lead`, with the listing URL in `notes` as `lead: <url>`; never cite a directory or IRS filing as a source. **Do not use churchfinder.com or church.oursweb.net. These two sites must not be used.**
- Report every language the church states (N5).
- De-duplicate by name **and** by address (D4), against `known_congregations.csv` and against your own rows. A known congregation is worth a row only if you add language, service, or children's facts; then set `possible_match_id` to its `known_id`.
- Facts come from the congregation's own site or Page (S1/S2) or its denomination (S3); never from another congregation's site.
- Stay within the caps; report the best-sourced congregations first.

| City | Cap |
|---|---:|
{city_rows}
{note}
## Inputs

| File | Rows | sha256 |
|---|---:|---|
| `outbox/{wp_id}/known_congregations.csv` | {known_n} | `{known_sha}` |
| `reference/new_candidates_TEMPLATE_v3.csv` | — | |

## Output (in `returns/{wp_id}/`)

| File | Contents |
|---|---|
| `new_candidates.csv` | `new_candidates_TEMPLATE_v3.csv` columns; `task = {task}`; `candidate_ref` `{task}-001`, `{task}-002`, … |
| `run_log.md` | D9 manifest; **per city, the discovery sources searched (web search, denomination locators, IRS EO BMF leads), new leads found and reported, and what remains unresearched (D12)**; counts per city (found, already known, with kids program, by stated language, Facebook-only); blocked sites; hard rows |
| `DONE.md` | written last; see `README_FOR_MUSE.md` |

## Check before delivering

```bash
python3 reference/validate_returns.py ALL - returns/{wp_id}/new_candidates.csv
```

Zero `ERROR` lines is required. Warnings are fine; explain the unusual ones in `run_log.md`.
"""


def parse_caps(spec: str) -> list[tuple[str, int]]:
    out = []
    for part in filter(None, (p.strip() for p in spec.split(","))):
        name, _, cap = part.rpartition("=")
        if not name or not cap.strip().isdigit():
            raise SystemExit(f"bad city spec {part!r}: use 'City=cap'")
        out.append((name.strip(), int(cap)))
    return out


def cmd_new_discovery(args) -> int:
    cities = parse_caps(args.cities)
    other = parse_caps(args.other) if args.other else []
    wp_id = next_wp_id()
    task = wp_id.replace("-", "")
    pkg = OUTBOX / wp_id
    pkg.mkdir(parents=True)
    known = known_congregations(args.state, [c for c, _ in cities], Path(args.db), Path(args.seeds))
    write_csv(pkg / "known_congregations.csv", KNOWN_COLS, known)
    city_rows = "\n".join(f"| {c} | {n} |" for c, n in cities + other)
    (pkg / "TASK.md").write_text(DISCOVERY_TASK.format(
        wp_id=wp_id, task=task, title=args.title, city_rows=city_rows, known_n=len(known),
        note=f"\n## Why this package\n\n{args.note}\n" if args.note else "",
        known_sha=sha256(pkg / "known_congregations.csv")), encoding="utf-8")
    print(f"{wp_id}: {args.title}; {len(cities) + len(other)} areas, cap {sum(n for _, n in cities + other)}; "
          f"{len(known)} known congregations -> {pkg}")
    print(f"review {pkg / 'TASK.md'}, then: python3 muse_handoff/drive_sync.py publish {wp_id}")
    return 0


LEADS_TASK = """# {wp_id} — check leads: {title}

**Rules:** `reference/BRIEF_v3.md` (v3.8) applies in full. How to pick up and deliver: `README_FOR_MUSE.md`.

## What

`leads.csv` lists {n} congregations from the **IRS list of tax-exempt organizations** that are in neither our directory nor your earlier results. We want to know, for each one, **whether a congregation by that name meets today**, and if so, where. The answer "we can't find it" is just as useful as a find: this package measures how much of the IRS list is real.

The IRS gives a **name, a filing address, and a year**. Treat them as a lead only:
- The IRS address is where the paperwork goes: often a pastor's home, a treasurer, or a mailbox. **Never report it as the church's address** unless the church's own source (S1–S3) states it as the place it meets.
- Don't look up the people who live at an address, and never report a personal name, home, or phone (N1).
- Spend **at most about 5 minutes per lead**: search the name with the city, then the name alone, and check Facebook Pages. If nothing in S1–S4 shows the congregation, the outcome is `no_trace`.

## Output 1: `lead_outcomes.csv`, exactly one row per `lead_id`

| Column | Value |
|---|---|
| `lead_id` | from `leads.csv` |
| `outcome` | `active`: an S1–S3 source, or a Facebook Page post within 12 months, shows it meets now; `closed`: a source says it closed, merged, or dissolved; `no_trace`: nothing found in S1–S4; `not_a_congregation`: a ministry, school, or other organization that holds no regular worship; `out_of_scope`: not a Christian congregation (D-1); `already_known`: it is in `known_congregations.csv` |
| `known_id` | for `already_known`: its `known_id` |
| `evidence_url`, `evidence_type` | the page that decided the outcome (blank for `no_trace`; for `out_of_scope` it may be blank when the name alone shows it, and `notes` says so); `own_site` / `fb_page` / `denomination` / `other` |
| `meets_at_irs_address` | `yes` / `no` / `unknown`: does a source say it meets at the IRS street address? |
| `checked_at` | per-row UTC time, `YYYY-MM-DDTHH:MM:SSZ` (D7) |
| `minutes_spent`, `notes` | what you searched, and anything unusual |

## Output 2: `new_candidates.csv`

- For every `active` lead: one full v3 row (`new_candidates_TEMPLATE_v3.csv`) with `candidate_ref` = its `lead_id`, `task = {task}`, and `found_via` as usual.
- For an `already_known` lead: a row only if you add language, service, or children's facts, with `possible_match_id` = the `known_id`.
- Congregations you find along the way that are not leads: `{task}-901`, `{task}-902`, ….

The same source rules apply as always: facts come from the congregation's own site or Page, or its denomination; excerpts are verbatim (N9).

## Inputs

| File | Rows | sha256 |
|---|---:|---|
| `outbox/{wp_id}/leads.csv` | {n} | `{leads_sha}` |
| `outbox/{wp_id}/known_congregations.csv` | {known_n} | `{known_sha}` |

## Output files (in `returns/{wp_id}/`)

`lead_outcomes.csv`, `new_candidates.csv`, `run_log.md` (D9 manifest; counts per outcome; blocked sites), then `DONE.md` last.

## Check before delivering

```bash
python3 reference/validate_returns.py ALL - returns/{wp_id}/new_candidates.csv
```

Zero `ERROR` lines is required. We also check that every lead has exactly one outcome and that every `active` lead has a candidate row.
"""


def cmd_new_leads(args) -> int:
    leads = read_csv(Path(args.leads))
    if not leads:
        raise SystemExit(f"no leads in {args.leads}")
    wp_id = next_wp_id()
    task = wp_id.replace("-", "")
    pkg = OUTBOX / wp_id
    pkg.mkdir(parents=True)
    for i, r in enumerate(leads, 1):
        r["lead_id"] = f"{task}-{i:03d}"
    write_csv(pkg / "leads.csv", LEAD_COLS, leads)
    cities = sorted({r["irs_city"] for r in leads})
    known = known_congregations(args.state, cities, Path(args.db), Path(args.seeds))
    write_csv(pkg / "known_congregations.csv", KNOWN_COLS, known)
    (pkg / "TASK.md").write_text(LEADS_TASK.format(
        wp_id=wp_id, task=task, title=args.title, n=len(leads), leads_sha=sha256(pkg / "leads.csv"),
        known_n=len(known), known_sha=sha256(pkg / "known_congregations.csv")), encoding="utf-8")
    print(f"{wp_id}: {args.title}; {len(leads)} leads in {len(cities)} cities; {len(known)} known -> {pkg}")
    print(f"review {pkg / 'TASK.md'}, then: python3 muse_handoff/drive_sync.py publish {wp_id}")
    return 0


FIX_INPUT_COLS = ["subject_type", "subject_id", "name", "city", "official_url", "recorded_service_times",
                  "recorded_service_languages", "current_source_url", "reason"]

SERVICE_FIX_TASK = """# {wp_id} — re-quote service times: {title}

**Rules:** `reference/BRIEF_v3.md` (v3.8) applies in full. How to pick up and deliver: `README_FOR_MUSE.md`.
{note}
## What

These {n} congregations have a recorded weekend schedule that our map can't show yet, because the excerpt doesn't prove it. `reason` says exactly which times are missing, for example `Sun 10:00 English`. That means the excerpt doesn't state a Sunday 10:00 service in English.

Our rule: a time is shown only if the excerpt states that time **with its day**, for the same kind of gathering, and **in the language the schedule names**.

For each row:
1. **Scope:** keep the weekend worship services (Saturday vigil and Sunday) and every language-specific service. Leave out weekday Masses, classes, and youth nights.
2. **Excerpt:** from the church's own page (or its denomination's), copy a verbatim excerpt of **at most 200 characters** that states each kept time **next to its day and its language**.
   - If the heading and the times are in different places, join the pieces with ` … `, for example `Sunday Masses … 8:00 AM, 10:00 AM … 12:00 PM (Spanish)`.
   - Prefer the passage where each time sits right beside its own label. In lines like `8:00 AM English Mass 9:30 AM Sung Mass`, a label could belong to the time before it or after it, so we can't use them.
3. **Schedule:** `service_times_verbatim` is **only what that excerpt states**, verbatim. If the page states no language for a time, **leave the language out**; don't add one the excerpt doesn't say.
4. **Languages:** `service_languages` as stated (`Mandarin;English`).
5. **No usable text:** if no page states the schedule as text, leave the times blank and say why in `notes`.

## Input

| File | Rows | sha256 |
|---|---:|---|
| `outbox/{wp_id}/service_fix_input.csv` | {n} | `{sha}` |

## Output (in `returns/{wp_id}/`)

- `service_fixes.csv` (`reference/service_fixes_S_TEMPLATE.csv`), exactly one row per input `subject_id`.
- `run_log.md`.
- `DONE.md`, written last.

## Check before delivering

```bash
python3 reference/validate_returns.py --service-fixes returns/{wp_id}/service_fixes.csv
```

Zero `ERROR` lines is required. It applies the same rule as the map.
"""


def current_rows(ids: set[str]) -> list[dict]:
    """The latest returned row (overlays applied) for each id, read the way build_seeds reads it."""
    sys.path.insert(0, str(ROOT / "analytics" / "scripts"))
    import build_seeds as bs  # noqa: PLC0415
    overlays, latest = bs.load_overlays(), {}
    for fname, _ in bs.RESULT_FILES + bs.package_files("results"):
        for r in bs.read(fname) or []:
            if r["church_id"] in ids:
                latest[r["church_id"]] = ("church", bs.apply_overlays(r, "church", r["church_id"], overlays, {}))
    for fname, _ in bs.CANDIDATE_FILES + bs.package_files("new_candidates"):
        for r in bs.read(fname) or []:
            if r.get("candidate_ref") in ids:
                cid = r["candidate_ref"]
                latest[cid] = ("candidate", bs.apply_overlays(r, "candidate", cid, overlays, {}))
    names = {r["church_id"]: r["name"] for r in read_csv(ROOT / "analytics/dbt/seeds/muse_manifest.csv")}
    out = []
    for sid in sorted(ids):
        if sid not in latest:
            raise SystemExit(f"{sid}: no returned row found")
        st, r = latest[sid]
        out.append(dict(subject_type=st, subject_id=sid,
                        name=r.get("current_name") or r.get("candidate_name") or names.get(sid, ""),
                        city=r.get("city", ""), official_url=r.get("official_url", ""),
                        recorded_service_times=r.get("service_times_verbatim", ""),
                        recorded_service_languages=r.get("service_languages", ""),
                        current_source_url=r.get("service_source_url", ""),
                        reason=_reason(r.get("service_excerpt", ""), r.get("service_times_verbatim", ""))))
    return out


def _reason(excerpt: str, verbatim: str) -> str:
    from validate_returns import TIME_RE, unsupported_slots  # noqa: PLC0415
    if not TIME_RE.search(excerpt or ""):
        return "excerpt has no time"
    missing = unsupported_slots(excerpt, verbatim)
    if missing:
        return "excerpt does not state: " + "; ".join(missing)
    return "the excerpt states it, but our checker couldn't confirm it on the cited page"


def cmd_new_service_fixes(args) -> int:
    ids = {x.strip() for x in args.ids.split(",") if x.strip()}
    rows = current_rows(ids)
    wp_id = next_wp_id()
    pkg = OUTBOX / wp_id
    pkg.mkdir(parents=True)
    write_csv(pkg / "service_fix_input.csv", FIX_INPUT_COLS, rows)
    (pkg / "TASK.md").write_text(SERVICE_FIX_TASK.format(
        wp_id=wp_id, title=args.title, n=len(rows), sha=sha256(pkg / "service_fix_input.csv"),
        note=f"\n## Why these rows\n\n{args.note}\n" if args.note else ""), encoding="utf-8")
    print(f"{wp_id}: {args.title}; {len(rows)} rows -> {pkg}")
    print(f"review {pkg / 'TASK.md'}, then: python3 muse_handoff/drive_sync.py publish {wp_id}")
    return 0


VERIFY_HANDLING = {"full", "scope_check_only", "labeled_minimal"}
# build_seeds.MANIFEST_COLS: build_manifest reads outbox/WP-xxxx/manifest.csv into muse_manifest.
MANIFEST_COLS = ["church_id", "name", "known_city", "state", "latitude", "longitude", "known_street",
                 "known_website", "known_phone", "osm_ref", "denomination_hint", "gaps", "handling", "batch"]
VERIFY_INPUT_COLS = ["church_id", "handling", "name", "city", "state", "known_street", "known_website",
                     "directory_denomination", "website_reading", "why"]
# A caller-supplied current directory export can replace the 2026-05-08 snapshot
# (`--reference-csv`), so new-verify no longer depends on holyhub.db being current.
REFERENCE_COLS = ["church_id", "name", "city", "state", "latitude", "longitude", "address", "website",
                  "phone", "source", "external_id", "denomination"]
REFERENCE_ALIASES = {"subject_id": "church_id", "street_address": "address", "known_street": "address",
                     "known_city": "city", "known_website": "website", "known_phone": "phone",
                     "denomination_hint": "denomination"}

VERIFY_TASK = """# {wp_id} — verify directory records: {title}

**Rules:** `reference/BRIEF_v3.md` (v3.8) applies in full. How to pick up and deliver: `README_FOR_MUSE.md`.
{note}
## What

These {n} records are already in our directory, and we are not sure **what each one is**: which congregation the record names, whether it meets today, and whether it is a Christian congregation (D-1). Some are hidden from the map and may not belong there; some are shown and may not belong there. Your `entity_type` and `status` decide it, so each needs a source.

`verify_input.csv` says, per row, how deep to go (`handling`) and why the row is here (`why`). `directory_denomination` is what our directory says; `website_reading` is what our crawler read on the listed website. **Neither is evidence**: either can be wrong, and the listed website can belong to a different congregation.

| `handling` | Rows | What to do |
|---|---:|---|
| `full` | {n_full} | Identity first: find the congregation this record names (name, city, the address where it meets) and its own site or Page. Then `entity_type`, `status` with a dated source (section A), and the facts you can source. If the listed website is another congregation's, say so in `notes` and give the right `official_url`, or leave it blank. Name the tradition the congregation states about itself in `notes` (for example `own site: "a Messianic Jewish congregation"`). |
| `scope_check_only` | {n_scope} | Set `entity_type` and `status` only, citing the page that shows what it is in `status_source_url` / `status_excerpt`, then move on (N8). |
| `labeled_minimal` | {n_min} | Confirm the place exists and meets (`status`); don't search for service details. |

`entity_type`, as always, describes the entity the record names: `congregation`, `non_christian`, `religious_house`, `business`, or `unknown` when sources don't settle it (say why in `notes`).

## Input

| File | Rows | sha256 |
|---|---:|---|
| `outbox/{wp_id}/verify_input.csv` | {n} | `{sha}` |
| `outbox/{wp_id}/manifest.csv` | {n} | `{manifest_sha}` |

## Output (in `returns/{wp_id}/`)

| File | Contents |
|---|---|
| `results.csv` | `results_TEMPLATE_v3.csv` columns; **exactly one row per input `church_id`**; no other rows |
| `run_log.md` | D9 manifest; counts by `entity_type` and by `status`; records whose listed website belongs to another congregation; blocked sites; hard rows |
| `DONE.md` | written last; see `README_FOR_MUSE.md` |

## Check before delivering

```bash
python3 reference/validate_returns.py ALL returns/{wp_id}/results.csv - --redo --manifest outbox/{wp_id}/manifest.csv
```

Zero `ERROR` lines is required. We also check that every input `church_id` has exactly one row.
"""


def read_reference_csv(path: Path) -> dict[str, dict]:
    """Current directory fields keyed by church_id, for `new-verify --reference-csv`.

    Accepts `subject_id` for `church_id` and the known/street aliases, so a
    routing export and a directory export can both feed it. Missing columns stay
    blank; a repeated or blank church_id is refused rather than guessed.
    """
    rows = read_csv(path)
    if not rows:
        raise SystemExit(f"no directory records in {path}")
    out: dict[str, dict] = {}
    for raw in rows:
        row = {str(k).strip(): ("" if v is None else str(v)) for k, v in raw.items() if k}
        cid = (row.get("church_id") or row.get("subject_id") or "").strip()
        if not cid:
            raise SystemExit("reference csv row without church_id")
        if cid in out:
            raise SystemExit(f"{cid}: repeated in reference csv")
        merged = {col: "" for col in REFERENCE_COLS}
        for key, value in row.items():
            merged[REFERENCE_ALIASES.get(key, key)] = value
        merged["church_id"] = cid
        out[cid] = merged
    return out


def verify_rows(picks: list[dict], db: Path | None,
                reference_csv: Path | None = None) -> tuple[list[dict], list[dict]]:
    """(verify_input rows, manifest rows) for the picked church_ids.

    Directory fields come from `reference_csv` when given (the current export),
    else from the read-only `db` snapshot as before.
    """
    if reference_csv is not None:
        references = read_reference_csv(Path(reference_csv))

        def record(cid: str):
            row = references.get(str(cid))
            if row is None:
                raise SystemExit(f"{cid}: not in the reference csv")
            return (str(cid), row.get("name", ""), row.get("city", ""), row.get("state", ""),
                    row.get("latitude") or None, row.get("longitude") or None, row.get("address", ""),
                    row.get("website", ""), row.get("phone", ""), row.get("source", ""),
                    row.get("external_id", ""), row.get("denomination", ""))
    else:
        if db is None:
            raise SystemExit("new-verify needs --db or --reference-csv")
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            known = {str(r[0]): r for r in con.execute(
                "select church_id, name, city, state, latitude, longitude, address, website, phone, source, "
                "external_id, denomination "
                "from churches where church_id in (%s)" % ",".join("?" * len(picks)), [p["church_id"] for p in picks])}
        finally:
            con.close()

        def record(cid: str):
            if str(cid) not in known:
                raise SystemExit(f"{cid}: not in the directory snapshot")
            return known[str(cid)]

    inputs, manifest = [], []
    for p in picks:
        cid, handling = str(p["church_id"]), p["handling"]
        if handling not in VERIFY_HANDLING:
            raise SystemExit(f"{cid}: handling must be one of {sorted(VERIFY_HANDLING)}")
        _, name, city, state, lat, lon, street, website, phone, source, external_id, denomination = record(cid)
        inputs.append({"church_id": cid, "handling": handling, "name": name, "city": city or "", "state": state or "",
                       "known_street": street or "", "known_website": website or "",
                       "directory_denomination": p.get("directory_denomination", denomination or ""),
                       "website_reading": p.get("website_reading", ""), "why": p.get("why", "")})
        manifest.append({"church_id": cid, "name": name, "known_city": city or "", "state": state or "",
                         "latitude": "" if lat in (None, "") else lat,
                         "longitude": "" if lon in (None, "") else lon,
                         "known_street": street or "", "known_website": website or "",
                         "known_phone": phone or "", "osm_ref": f"{source}:{external_id}" if external_id else "",
                         "denomination_hint": denomination or "", "gaps": "", "handling": handling})
    return inputs, manifest


def cmd_new_verify(args) -> int:
    picks = read_csv(Path(args.rows))
    ids = [p["church_id"] for p in picks]
    if not picks or len(ids) != len(set(ids)):
        raise SystemExit("--rows needs one row per church_id (columns: church_id, handling, why, ...)")
    inputs, manifest = verify_rows(picks, Path(args.db), getattr(args, "reference_csv", None))
    wp_id = next_wp_id()
    pkg = OUTBOX / wp_id
    pkg.mkdir(parents=True)
    write_csv(pkg / "verify_input.csv", VERIFY_INPUT_COLS, inputs)
    batch = wp_id.replace("-", "")
    write_csv(pkg / "manifest.csv", MANIFEST_COLS, [{**m, "batch": batch} for m in manifest])
    count = lambda h: sum(r["handling"] == h for r in inputs)
    (pkg / "TASK.md").write_text(VERIFY_TASK.format(
        wp_id=wp_id, title=args.title, n=len(inputs), n_full=count("full"), n_scope=count("scope_check_only"),
        n_min=count("labeled_minimal"), sha=sha256(pkg / "verify_input.csv"),
        manifest_sha=sha256(pkg / "manifest.csv"),
        note=f"\n## Why this package\n\n{args.note}\n" if args.note else ""), encoding="utf-8")
    print(f"{wp_id}: {args.title}; {len(inputs)} records -> {pkg}")
    print(f"review {pkg / 'TASK.md'}, then: python3 muse_handoff/drive_sync.py publish {wp_id}")
    return 0


RECHECK_INPUT_COLS = ["candidate_ref", "origin_task", "candidate_name", "current_name_native", "denomination_stated",
                      "city", "zip", "official_url", "facebook_page_url", "fb_last_post_date", "status_source_url",
                      "street_address", "address_is_worship_location", "phone", "service_times_verbatim",
                      "service_languages", "kids_program_verbatim"]

RECHECK_TASK = """# {wp_id} — re-check unresolved congregations: {title}

**Rules:** `reference/BRIEF_v3.md` (v3.8) applies in full, **section A above all**. How to pick up and deliver: `README_FOR_MUSE.md`.

## What

You reported these {n} congregations earlier with `status = unresolved`, almost always because the homepage you fetched carried no date. That keeps them off the map. Re-check each one with the full section A search:

1. **Activity (A1–A3):** open the church's events, news, sermons/media and bulletin pages; its Facebook Page (newest posts, events, About) when the site shows nothing dated (A2 is optional from v3.7). Find a date tied to its activity within 12 months, cite that page in `status_source_url`, and copy the date into `status_excerpt`.
2. **Missing facts (A5):** from the same pages, fill what is blank: the street address where it meets (`address_is_worship_location`), service times and languages, children's program, office phone.
3. **Keep what was right:** re-cite every fact you keep, with its own source URL and a verbatim excerpt (the input shows our current values, without excerpts). Blank a fact only if its source no longer states it, and say so in `notes`.
4. **Still nothing dated:** `status = unresolved`, with the `activity checked:` line in `notes` (A4). If you find that it closed, merged, or moved away, keep it `unresolved` and say so in `notes`.

## Input

| File | Rows | sha256 |
|---|---:|---|
| `outbox/{wp_id}/recheck_input.csv` | {n} | `{sha}` |

`origin_task` is the package that first reported it; for reference only.

## Output (in `returns/{wp_id}/`)

| File | Contents |
|---|---|
| `new_candidates.csv` | `new_candidates_TEMPLATE_v3.csv` columns; **exactly one row per input `candidate_ref`, with the `candidate_ref` unchanged**; `task = {task}`; no other rows |
| `run_log.md` | D9 manifest; counts (now active, still unresolved, facts added by group, Facebook Pages opened); blocked sites; hard rows |
| `DONE.md` | written last; see `README_FOR_MUSE.md` |

## Check before delivering

```bash
python3 reference/validate_returns.py ALL - returns/{wp_id}/new_candidates.csv
```

Zero `ERROR` lines is required. We also check that every input `candidate_ref` has exactly one row and that there are no others.
"""


CONFLICT_RECHECK_COLS = RECHECK_INPUT_COLS + ["identity_conflict"]
_CONFLICT_SECTION = """## Identity conflict to settle

This package was selected because deterministic evidence from the archived site conflicts with this record or with another record. `identity_conflict` states the code and the objective trigger (for example `C2: address_and_phone_contradict` or `C4b: matches_other_subject`). **Neither the directory value nor our crawler's reading is evidence**: either can be wrong, and the listed website can belong to a different congregation. Open the pages yourself and decide which congregation this record names, whether it meets today, and whether it is a Christian congregation (D-1). If the listed website is another congregation's, say so in `notes` and give the right `official_url`, or leave it blank.
"""
CONFLICT_RECHECK_TASK = RECHECK_TASK.replace("## Input\n", _CONFLICT_SECTION + "\n## Input\n", 1)

ACTIVITY_INPUT_COLS = RECHECK_INPUT_COLS + ["activity_check"]
# Re-check verdicts Muse can fix by citing another page. fetch_failed (mostly HTTP 403 to
# our checker) and skipped_facebook are ours to fix, so those rows are not sent back.
FIXABLE_ACTIVITY = {"not_found", "partial", "not_an_excerpt", "unsupported", "robots_blocked", "source_gone"}
ACTIVITY_TASK = RECHECK_TASK.replace(
    "re-check unresolved congregations: {title}", "re-check congregations: {title}").replace(
    """You reported these {n} congregations earlier with `status = unresolved`, almost always because the homepage you fetched carried no date. That keeps them off the map.""",
    """You reported these {n} congregations as `active`, but our re-check could not verify the dated quote you cited. `activity_check` says what happened: `not_found` (the quote isn't on that page; most often a metadata timestamp, a homepage item that has since rotated off, or a YouTube channel page), `partial`, `not_an_excerpt`, `unsupported`, `robots_blocked` (our checker obeys robots.txt, so cite a page it may read), `source_gone`, or `other_source` (an aggregator, not the church's own source). That keeps them off the map. Read brief A3 and F6 (v3.5) before starting: cite a stable page whose visible text carries the date, never a metadata timestamp or a video channel.""").replace(
    "(the input shows our current values, without excerpts).",
    "(the input shows our current values, without excerpts). `status_source_url` in the input is the page that failed; cite a different one unless you are sure the quote is on it.")

FB_RECHECK_INPUT_COLS = RECHECK_INPUT_COLS + ["previous_notes"]
FB_RECHECK_TASK = """# {wp_id} — Facebook second pass: unresolved congregations ({title})

**Rules:** `reference/BRIEF_v3.md` (v3.8) applies in full, **section A above all**. How to pick up and deliver: `README_FOR_MUSE.md`.

## Why this package

This is the **Facebook second pass**. These unresolved congregations have a known Facebook Page lead: `facebook_page_url` when present, or the Page named in `previous_notes`. Open that Page and decide. Do not write `facebook lead` in `notes` again: that only loops the row back to another pass. Inspect the Page's newest posts, events and About section, then record a dated activity finding or exactly what you checked.

## What

1. **Open the Page and decide activity:** read the newest posts, events and About section. If a post within the last 12 months shows the congregation meeting, write `status = active` with that dated Page post as `status_source_url` and copy a dated excerpt into `status_excerpt`; if the Page shows it closed, merged or moved away, keep `status = unresolved` and say so in `notes`. If the Page is gone, unreachable or has no post within 12 months, keep `status = unresolved`, include the A4 `activity checked:` line naming what you opened, and state the Page result. Never write `facebook lead` in `notes` again; this is already the second pass.
2. **Fill facts from the Page:** add what the Page itself states for the street address where it meets (`address_is_worship_location`), office phone, service times and languages, and children's program, each with its own source URL and verbatim excerpt. Do not infer a fact the Page does not state.
3. **Keep what was right:** re-cite every fact you keep, with its own source URL and a verbatim excerpt (the input shows our current values, without excerpts). Blank a fact only if its source no longer states it, and say so in `notes`.

## Input

| File | Rows | sha256 |
|---|---:|---|
| `outbox/{wp_id}/recheck_input.csv` | {n} | `{sha}` |

`previous_notes` is the earlier research note that pointed to a Facebook Page lead; `facebook_page_url` is the known Page when populated; `origin_task` is the package that first reported the candidate, for reference only.

## Output (in `returns/{wp_id}/`)

| File | Contents |
|---|---|
| `new_candidates.csv` | `new_candidates_TEMPLATE_v3.csv` columns; **exactly one row per input `candidate_ref`, with the `candidate_ref` unchanged**; `task = {task}`; no other rows |
| `run_log.md` | D9 manifest; counts (now active, still unresolved, facts added by group, Facebook Pages opened); blocked sites; hard rows |
| `DONE.md` | written last; see `README_FOR_MUSE.md` |

## Check before delivering

```bash
python3 reference/validate_returns.py ALL - returns/{wp_id}/new_candidates.csv
```

Zero `ERROR` lines is required. We also check that every input `candidate_ref` has exactly one row and that there are no others.
"""


def recheck_rows(seeds: Path, tasks: set[str] | None = None, unverified_active: bool = False) -> list[dict]:
    """Unresolved new congregations (the dbt rule: no duplicate, no possible match), the
    ones closest to the map first: an address, then a website. With unverified_active,
    the active ones whose dated quote our re-check could not verify (FIXABLE_ACTIVITY, or
    cited from an aggregator) instead. tasks limits both to these origin tasks."""
    verdicts = {r["subject_id"]: r["verdict"] for r in read_csv(seeds / "source_checks.csv")
                if r["subject_type"] == "candidate" and r["fact_group"] == "status"}

    def activity_check(r: dict) -> str:
        if r.get("status_source_type") == "other":
            return "other_source"
        v = verdicts.get(r["candidate_id"], "")
        return v if v in FIXABLE_ACTIVITY else ""

    rows = [r for r in read_csv(seeds / "muse_candidates.csv")
            if not r["duplicate_of_church_id"]
            and not r["possible_match_church_id"] and not r["possible_match_candidate_id"]
            and (not tasks or r["task"] in tasks)
            and (r["status"] == "active" and activity_check(r) if unverified_active else r["status"] == "unresolved")]
    rows.sort(key=lambda r: (not r["street_address"], not r["official_url"], r["candidate_id"]))
    return [{**{c: r.get(c, "") for c in RECHECK_INPUT_COLS}, "candidate_ref": r["candidate_id"],
             "origin_task": r["task"], **({"activity_check": activity_check(r)} if unverified_active else {})}
            for r in rows]


def conflict_recheck_rows(seeds: Path, conflict_rows: list[dict]) -> list[dict]:
    """Recheck input rows for an explicit candidate_ref conflict list.

    A row may carry its own recheck fields (so a router can pass them); anything
    missing is filled from the local muse_candidates.csv. `identity_conflict`
    keeps the deterministic code/reason, never a crawler value as fact.
    """
    candidates = {r.get("candidate_id", ""): r for r in read_csv(seeds / "muse_candidates.csv")}
    out, seen = [], set()
    for row in conflict_rows:
        ref = (row.get("candidate_ref") or row.get("candidate_id") or "").strip()
        if not ref:
            raise SystemExit("conflict row without candidate_ref")
        if ref in seen:
            raise SystemExit(f"{ref}: repeated conflict row")
        seen.add(ref)
        base = candidates.get(ref, {})
        item = {col: (row.get(col) or base.get(col) or "") for col in RECHECK_INPUT_COLS}
        item["candidate_ref"] = ref
        item["origin_task"] = (row.get("origin_task") or base.get("task") or "").strip()
        item["identity_conflict"] = (row.get("identity_conflict") or "").strip()
        out.append(item)
    return out


def cmd_new_recheck(args) -> int:
    conflict_rows = getattr(args, "conflict_rows", "")
    if conflict_rows:
        if args.unverified_active or (args.tasks or "").strip():
            raise SystemExit("--conflict-rows cannot be combined with --tasks/--unverified-active")
        rows = conflict_recheck_rows(Path(args.seeds), read_csv(Path(conflict_rows)))
        if not rows:
            raise SystemExit("no congregations to re-check")
        cols, template = CONFLICT_RECHECK_COLS, CONFLICT_RECHECK_TASK
    else:
        tasks = {t.strip() for t in args.tasks.split(",") if t.strip()} or None
        rows = recheck_rows(Path(args.seeds), tasks, args.unverified_active)
        if not rows:
            raise SystemExit("no congregations to re-check")
        cols, template = ((ACTIVITY_INPUT_COLS, ACTIVITY_TASK) if args.unverified_active
                          else (RECHECK_INPUT_COLS, RECHECK_TASK))
    parts = [rows[i:i + args.size] for i in range(0, len(rows), args.size)]
    for i, part in enumerate(parts, 1):
        wp_id = next_wp_id()
        pkg = OUTBOX / wp_id
        pkg.mkdir(parents=True)
        write_csv(pkg / "recheck_input.csv", cols, part)
        title = f"{args.title} (part {i} of {len(parts)})" if len(parts) > 1 else args.title
        (pkg / "TASK.md").write_text(template.format(
            wp_id=wp_id, task=wp_id.replace("-", ""), title=title, n=len(part),
            sha=sha256(pkg / "recheck_input.csv")), encoding="utf-8")
        print(f"{wp_id}: {title}; {len(part)} congregations -> {pkg}")
    print("review each TASK.md, then publish them")
    return 0


SWEEP_FROM = 20  # brief D12 discovery run log applies to discovery packages from WP-0020


def is_discovery(wp_id: str) -> bool:
    pkg = OUTBOX / wp_id
    return (pkg / "known_congregations.csv").exists() and not (pkg / "leads.csv").exists() \
        and not (pkg / "recheck_input.csv").exists()


def check_sweep(run_log: Path) -> str:
    """Whether a discovery package has its D12 run log ("" when present)."""
    if not _retry_fs(run_log.exists):
        return "run_log.md is missing"
    text = _retry_fs(run_log.read_text, encoding="utf-8", errors="replace").strip()
    return "" if text else "run_log.md is empty"


def page_key(url: str | None) -> str:
    """The page a URL fetches: scheme and host case, the fragment, and an empty path don't
    change it ("HTTPS://A.example#oct" is https://a.example/)."""
    p = urlsplit((url or "").strip())
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path or "/", p.query, ""))


def check_recheck(wp_id: str, cands: Path) -> list[str]:
    """Exactly one row per input candidate_ref, nothing else, all under this package's task
    (so the v3.3 section A checks apply to every row). An active row may not cite the page
    our checker is barred from by robots.txt: that quote can never verify (WP-0039)."""
    inputs = {r["candidate_ref"]: r for r in read_csv(OUTBOX / wp_id / "recheck_input.csv")}
    want = set(inputs)
    rows = read_csv(cands)
    seen = Counter(r.get("candidate_ref", "") for r in rows)
    task = wp_id.replace("-", "")
    errs = [f"ERROR {ref}: {n} rows (want exactly 1)" for ref, n in sorted(seen.items()) if n > 1]
    errs += [f"ERROR {ref}: no row in new_candidates.csv" for ref in sorted(want - set(seen))]
    errs += [f"ERROR {ref}: not in recheck_input.csv (this package takes no new congregations)"
             for ref in sorted(set(seen) - want)]
    errs += [f"ERROR {r.get('candidate_ref', '')}: task={r.get('task', '')!r}, want {task}"
             for r in rows if r.get("task") != task]
    for r in rows:
        # A short row gives None, not the .get() default (csv.DictReader).
        given = inputs.get(r.get("candidate_ref") or "", {})
        if (r.get("status") == "active" and given.get("activity_check") == "robots_blocked"
                and r.get("status_source_url")
                and page_key(r["status_source_url"]) == page_key(given.get("status_source_url"))):
            errs.append(f"ERROR {r['candidate_ref']}: status_source_url is the page robots.txt bars our "
                        "checker from (activity_check = robots_blocked); cite another page or the Facebook Page")
    return errs


def check_leads(wp_id: str, outcomes: Path, cands: Path | None) -> list[str]:
    sys.path.insert(0, str(HANDOFF))
    from validate_returns import is_directory_url  # noqa: PLC0415
    """Every lead exactly once with a known outcome; every active lead has a candidate row."""
    leads = {r["lead_id"] for r in read_csv(OUTBOX / wp_id / "leads.csv")}
    rows = read_csv(outcomes)
    errs = []
    if rows and set(OUTCOME_COLS) - set(rows[0]):
        errs.append(f"ERROR lead_outcomes.csv is missing columns: {sorted(set(OUTCOME_COLS) - set(rows[0]))}")
    seen = Counter(r.get("lead_id", "") for r in rows)
    errs += [f"ERROR {lid}: {n} outcome rows (want exactly 1)" for lid, n in sorted(seen.items()) if n > 1]
    errs += [f"ERROR {lid}: no outcome row" for lid in sorted(leads - set(seen))]
    errs += [f"ERROR {lid}: not a lead in leads.csv" for lid in sorted(set(seen) - leads)]
    refs = {r["candidate_ref"] for r in read_csv(cands)} if cands else set()
    for r in rows:
        lid, outcome = r.get("lead_id", ""), r.get("outcome", "")
        if outcome not in LEAD_OUTCOMES:
            errs.append(f"ERROR {lid}: outcome={outcome!r} not allowed")
        if outcome == "active" and lid not in refs:
            errs.append(f"ERROR {lid}: outcome active but no new_candidates row with candidate_ref {lid}")
        if outcome == "already_known" and not r.get("known_id"):
            errs.append(f"ERROR {lid}: outcome already_known needs known_id")
        if is_directory_url(r.get("evidence_url", "")):
            errs.append(f"ERROR {lid}: evidence_url is a church directory (brief S5: locate-only); cite the church's own page")
        if outcome in ("active", "closed", "not_a_congregation") and not r.get("evidence_url"):
            fallback = " (if no source can be found again, the outcome is no_trace)" if outcome == "closed" else ""
            errs.append(f"ERROR {lid}: outcome {outcome} needs evidence_url{fallback}")
        # The name alone can show a lead isn't Christian (a Baha'i assembly), and N8 says
        # not to search further; we decide D-1 by name the same way. The note says so.
        if outcome == "out_of_scope" and not r.get("evidence_url") and not r.get("notes", "").strip():
            errs.append(f"ERROR {lid}: outcome out_of_scope needs evidence_url, or notes saying the name shows it")
    return errs


def sync_reference() -> None:
    copy_if_changed(HANDOFF / "drive" / "README_FOR_MUSE.md", DRIVE / "README_FOR_MUSE.md")
    for name in REFERENCE:
        copy_if_changed(HANDOFF / name, DRIVE / "reference" / name)


def cmd_publish(args) -> int:
    wp_id = args.wp_id
    src, dst = OUTBOX / wp_id, DRIVE / "outbox" / wp_id
    if not WP_RE.match(wp_id) or not (src / "TASK.md").exists():
        raise SystemExit(f"{src}/TASK.md not found")
    if not _retry_fs(DRIVE.exists):
        raise SystemExit(f"Drive folder {DRIVE} not mounted")
    if _retry_fs(dst.exists):
        raise SystemExit(f"{dst} already exists; Muse may have started it. Publish a new package instead.")
    status = load_status()
    if wp_id in status:
        raise SystemExit(f"{wp_id} is already in status.csv ({status[wp_id]['state']})")
    sync_reference()
    for f in sorted(src.iterdir()):
        if f.is_file():
            copy_if_changed(f, dst / f.name)
    title = (src / "TASK.md").read_text(encoding="utf-8").splitlines()[0].lstrip("# ").strip()
    status[wp_id] = dict(wp_id=wp_id, title=title, state="queued", published_at=now_utc())
    save_status(status)
    print(f"published {wp_id} to {dst}")
    return 0


# ---------------------------------------------------------------- pull

def parse_done(text: str) -> tuple[dict[str, str], bool]:
    """{file name: sha256} for every listed file, and whether the delivery is partial."""
    files = {}
    for line in text.splitlines():
        m = SHA_RE.search(line)
        if not m:
            continue
        for name in list(OUTPUT_KINDS) + ["run_log.md"]:
            if re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w.-])", line):
                files[name] = m.group(1)
    partial = bool(re.search(r"^\s*partial\s*:\s*yes\b", text, re.I | re.M))
    return files, partial


def validate(kind: str, path: Path, received: str, wp_id: str) -> tuple[bool, str]:
    """wp_id is the package folder name (WP-0001), which is where its manifest lives."""
    validator = HANDOFF / "validate_returns.py"
    if kind == "new_candidates":
        argv = ["ALL", "-", str(path)]
    elif kind == "results":
        manifest = OUTBOX / wp_id / "manifest.csv"
        if not manifest.exists():
            return False, f"ERROR results.csv returned but {wp_id} has no manifest; this package expects no results.csv\n"
        argv = ["ALL", str(path), "-", "--redo", "--manifest", str(manifest)]
    elif kind == "service_fixes":
        argv = ["--service-fixes", str(path)]
    else:
        return True, ""  # W answers are gated by recheck and build_seeds; lead outcomes by check_leads
    p = subprocess.run([sys.executable, "-I", str(validator), *argv, "--received-at", received],
                       capture_output=True, text=True)
    return p.returncode == 0, p.stdout + p.stderr


def write_feedback(wp_id: str, problems: list[str]) -> None:
    body = (f"# Feedback on {wp_id} ({now_utc()})\n\n"
            "We did not ingest this delivery. Please fix the files in "
            f"`returns/{wp_id}/` in place and then rewrite `DONE.md` with the new hashes. "
            "Never edit an excerpt to pass a check (N9): copy a new verbatim excerpt or blank the fact.\n\n")
    body += "\n".join(problems) + "\n"
    out = DRIVE / "feedback" / f"{wp_id}.md"

    def write():
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(body, encoding="utf-8")

    _retry_fs(write)


def received_path() -> Path:
    """received.csv beside status.csv when the registries live outside the repo."""
    return _real((REGISTRY / "received.csv") if REGISTRY else (RET / "received.csv"))


def record_received(entries: list[dict]) -> None:
    path = received_path()
    rows = {r["file"]: r for r in read_csv(path)}
    rows.update({e["file"]: e for e in entries})
    write_csv(path, RECEIVED_COLS, sorted(rows.values(), key=lambda r: r["file"]))


def pull_package(wp_dir: Path, status: dict[str, dict], recheck: bool) -> str:
    """Process one returns/WP-xxxx/ folder. Returns what happened."""
    wp_id = wp_dir.name
    row = status.get(wp_id)
    if row is None:
        return "unknown package (not in status.csv); left alone"
    if row["state"] == "withdrawn":
        if _retry_fs((wp_dir / "DONE.md").exists):
            return "withdrawn: unexpected DONE.md not processed (reported)"
        if _retry_fs((wp_dir / "STARTED.md").exists):
            return "withdrawn: unexpected STARTED.md ignored (reported)"
        return "withdrawn"
    if row["state"] == "queued" and _retry_fs((wp_dir / "STARTED.md").exists):
        row.update(state="started", started_at=mtime_utc(wp_dir / "STARTED.md"))
    done = wp_dir / "DONE.md"
    if not _retry_fs(done.exists):
        return row["state"]
    if row.get("done_sha256") and sha256(done) == row.get("done_sha256"):
        return f"{row['state']} (no new DONE.md)"
    stage = RET / "staging" / wp_id
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    # Pin DONE.md and every listed file into local staging before hashing or
    # validating, so a Drive sync update between check and copy cannot swap
    # bytes under an already-checked manifest (#244).
    staged_done = stage / "DONE.md"
    try:
        received = mtime_utc(done)
        _retry_fs(shutil.copyfile, done, staged_done)
    except FileNotFoundError:
        shutil.rmtree(stage, ignore_errors=True)
        return row["state"]
    done_sha = sha256(staged_done)
    if row.get("done_sha256") == done_sha:
        shutil.rmtree(stage, ignore_errors=True)
        return f"{row['state']} (no new DONE.md)"
    listed, partial = parse_done(staged_done.read_text(encoding="utf-8", errors="replace"))
    outputs = {n: s for n, s in listed.items() if n in OUTPUT_KINDS}
    if not outputs:
        shutil.rmtree(stage, ignore_errors=True)
        row.update(state="needs_fix", done_sha256=done_sha, note="DONE.md lists no output file with its sha256")
        write_feedback(wp_id, [f"- `DONE.md` must list each output file with its sha256 (see README_FOR_MUSE.md)."])
        return row["state"]
    tag = wp_id.replace("-", "")
    staged_by_name: dict[str, Path] = {}
    for name in sorted(listed):
        src = wp_dir / name
        if not _retry_fs(src.exists):
            shutil.rmtree(stage, ignore_errors=True)
            return f"waiting: {name} missing or its sha256 differs from DONE.md (Drive may still be syncing)"
        dst = (stage / f"{OUTPUT_KINDS[name]}_{tag}.csv") if name in OUTPUT_KINDS else (stage / f"run_log_{tag}.md")
        try:
            _retry_fs(shutil.copyfile, src, dst)
        except FileNotFoundError:
            shutil.rmtree(stage, ignore_errors=True)
            return f"waiting: {name} missing or its sha256 differs from DONE.md (Drive may still be syncing)"
        staged_by_name[name] = dst
    for name, want in sorted(listed.items()):
        if sha256(staged_by_name[name]) != want:
            shutil.rmtree(stage, ignore_errors=True)
            return f"waiting: {name} missing or its sha256 differs from DONE.md (Drive may still be syncing)"
    staged_run_log = staged_by_name.get("run_log.md")
    if staged_run_log is None and _retry_fs((wp_dir / "run_log.md").exists):
        run_log_dst = stage / f"run_log_{tag}.md"
        try:
            _retry_fs(shutil.copyfile, wp_dir / "run_log.md", run_log_dst)
            staged_run_log = run_log_dst
        except FileNotFoundError:
            staged_run_log = None
    row.update(state="delivered", delivered_at=received)
    problems, staged, notes = [], [], []
    for name in sorted(outputs):
        kind = OUTPUT_KINDS[name]
        local = staged_by_name[name]
        ok, out = validate(kind, local, received, wp_id)
        errors = [ln for ln in out.splitlines() if ln.startswith("ERROR")]
        # A stamp later than the delivery is not a real check time. build_seeds marks it
        # unreliable and blanks it, and the recheck verifies the excerpt itself, so it
        # doesn't block the facts (same handling as batch A's reconstructed stamps).
        late = [ln for ln in errors if LATE_STAMP in ln]
        if late:
            notes.append(f"{len(late)} checked_at stamp(s) after delivery in {name}; marked unreliable")
        blocking = [ln for ln in errors if LATE_STAMP not in ln]
        if not ok and (blocking or not errors):
            problems.append(f"## `{name}`\n\n```\n" + "\n".join(blocking or out.splitlines()[-20:]) + "\n```\n")
        staged.append(local)
    # What the package asked for decides which answers must come back, not what the
    # return happens to list: leaving lead_outcomes.csv out must not skip its check.
    fix_input = OUTBOX / wp_id / "service_fix_input.csv"
    if fix_input.exists() and "service_fixes.csv" not in outputs:
        problems.append("## `service_fixes.csv`\n\nMissing: this package asks for one row per input subject.\n")
    elif fix_input.exists():
        want = {(r["subject_type"], r["subject_id"]) for r in read_csv(fix_input)}
        got = {(r.get("subject_type", ""), r.get("subject_id", "")) for r in read_csv(stage / f"service_fixes_{tag}.csv")}
        errs = [f"ERROR {t}:{i}: no row in service_fixes.csv" for t, i in sorted(want - got)]
        errs += [f"ERROR {t}:{i}: not in service_fix_input.csv" for t, i in sorted(got - want)]
        if errs:
            problems.append("## `service_fixes.csv`\n\n```\n" + "\n".join(errs) + "\n```\n")
    if (OUTBOX / wp_id / "leads.csv").exists() and "lead_outcomes.csv" not in outputs:
        problems.append("## `lead_outcomes.csv`\n\nMissing: this package asks for one outcome per `lead_id`.\n")
    elif (OUTBOX / wp_id / "leads.csv").exists():
        cands = stage / f"new_candidates_{tag}.csv"
        errs = check_leads(wp_id, stage / f"lead_outcomes_{tag}.csv", cands if cands.exists() else None)
        if errs:
            problems.append("## `lead_outcomes.csv`\n\n```\n" + "\n".join(errs) + "\n```\n")
    if is_discovery(wp_id) and int(wp_id[3:]) >= SWEEP_FROM:
        missing = check_sweep(staged_run_log if staged_run_log is not None else (stage / f"run_log_{tag}.md"))
        if missing:
            problems.append(f"## `run_log.md`\n\nMissing discovery run log (brief D12): {missing}. Report, per "
                            "city, the sources searched (web search, denomination locators, IRS EO BMF leads), "
                            "new leads found and reported, and what remains unresearched.\n")
    if (OUTBOX / wp_id / "recheck_input.csv").exists() and "new_candidates.csv" not in outputs:
        problems.append("## `new_candidates.csv`\n\nMissing: this package asks for one row per input `candidate_ref`.\n")
    elif (OUTBOX / wp_id / "recheck_input.csv").exists():
        errs = check_recheck(wp_id, stage / f"new_candidates_{tag}.csv")
        if errs:
            problems.append("## `new_candidates.csv` (re-check)\n\n```\n" + "\n".join(errs) + "\n```\n")
    if problems:
        row.update(state="needs_fix", done_sha256=done_sha, note=f"{len(problems)} file(s) failed validation")
        write_feedback(wp_id, problems)
        return row["state"]
    for local in staged:
        _retry_fs(shutil.copyfile, local, RET / local.name)
    if staged_run_log is not None and staged_run_log.exists():
        _retry_fs(shutil.copyfile, staged_run_log, RET / f"run_log_{tag}.md")
    record_received([dict(file=p.name, wp_id=wp_id, received_at=received, done_sha256=done_sha) for p in staged])
    shutil.rmtree(stage, ignore_errors=True)
    cited = [str(RET / p.name) for p in staged if p.name.rsplit("_", 1)[0] in RECHECKED]
    if recheck and cited:  # lead_outcomes.csv alone (say, every lead no_trace) cites nothing to re-check
        p = subprocess.run([analytics_python(), str(ROOT / "analytics/scripts/recheck_sources.py"),
                            *cited])
        if p.returncode != 0:  # DONE.md not recorded as handled, so the next pull retries
            return "waiting: source re-check failed; will retry"
        row["rechecked_sha256"] = delivery_fingerprint(wp_id, done_sha)
    if partial:
        notes.append("partial delivery; queue the rest")
    extract_rows = sum(count_search_extract_rows(p) for p in staged
                       if p.name.rsplit("_", 1)[0] in ("results", "new_candidates"))
    if extract_rows:
        notes.append(f"{extract_rows} row(s) cite a search extract of the exact URL; the re-check gates them")
    # Accepted, but "ingested" only once seeds and dbt have been rebuilt with it (cmd_pull).
    row.update(state="pending_build", done_sha256=done_sha, note="; ".join(notes))
    fb = DRIVE / "feedback" / f"{wp_id}.md"
    if _retry_fs(fb.exists):
        _retry_fs(fb.unlink)  # ours to remove: the problems it listed are fixed
    return row["state"]


def geocode_build_key() -> str:
    """What a rebuild turns into pins: the geocode output and the input its receipt
    validly binds it to (build_seeds.geocode_binding, the rule build_seeds applies).
    'unbound' when there is none, so a later receipt fix changes the key and rebuilds."""
    spec = importlib.util.spec_from_file_location("build_seeds", HANDOFF.parent / "analytics/scripts/build_seeds.py")
    bs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bs)
    out_sha, source = bs.geocode_binding(ROOT / "analytics/exports")
    return f"{out_sha}|{sha256(source) if source else 'unbound'}"


def built_marker() -> Path:
    """geocode_build_key() as the last successful rebuild read it."""
    return ROOT / "analytics/exports/geocode_output.built_sha256"


WEBSITE_PROBE_TIMEOUT_S = 600


def analytics_python() -> str:
    """Interpreter for analytics children (probe, seed build, re-check).

    launchd starts intake_incremental.sh with the system python3; sys.executable
    there lacks the analytics venv packages (httpx for probe_websites.py). The
    child must use CHURCHMAP_ANALYTICS_PYTHON when set, else the checkout venv.
    """
    configured = os.environ.get("CHURCHMAP_ANALYTICS_PYTHON")
    if configured:
        return configured
    venv = ROOT / "analytics/.venv/bin/python"
    if venv.is_file():
        return str(venv)
    return sys.executable


def probe_websites() -> str:
    """Run the P4 live probe between seed builds. Bounded, and never stops intake."""
    script = ROOT / "analytics/scripts/probe_websites.py"
    if not script.exists():
        return "website probe script missing"
    try:
        timeout = int(os.environ.get("CHURCHMAP_WEBSITE_PROBE_TIMEOUT", str(WEBSITE_PROBE_TIMEOUT_S)))
    except ValueError:
        timeout = WEBSITE_PROBE_TIMEOUT_S
    if timeout <= 0:
        timeout = WEBSITE_PROBE_TIMEOUT_S
    margin = min(60.0, max(0.1, timeout * 0.1))
    budget = max(0.0, timeout - margin)
    try:
        p = subprocess.run(
            [analytics_python(), str(script), "--time-budget-seconds", f"{budget:g}"],
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        print(f"website probe timed out after {timeout}s; continuing with existing verifications",
              file=sys.stderr)
        return "website probe timed out"
    except OSError as exc:
        print(f"website probe could not run ({type(exc).__name__}); continuing", file=sys.stderr)
        return "website probe could not run"
    if p.returncode != 0:
        print("website probe failed; continuing with existing verifications", file=sys.stderr)
        return "website probe failed"
    return ""


def refresh_published() -> str:
    """Refresh published columns from production read-only before a build.

    A production read failure is never fatal here: the helper marks the
    sidecar's readiness source unavailable, dbt still builds, and the
    publisher skips every readiness_status change. The intake cycle records
    the failure in its status summary.
    """
    script = ROOT / "analytics/scripts/refresh_published.py"
    if not script.is_file():
        return ""
    p = subprocess.run([analytics_python(), str(script)], env=os.environ)
    if p.returncode != 0:
        print("published column refresh failed; readiness changes disabled for this build",
              file=sys.stderr)
        return "refresh_published.py failed"
    return ""


def rebuild(allow_missing_inputs: bool = False) -> str:
    """Rebuild seeds and dbt. Returns "" on success, else what failed."""
    reading = geocode_build_key()
    cmd = [analytics_python(), str(ROOT / "analytics/scripts/build_seeds.py")]
    if allow_missing_inputs:
        cmd.append("--allow-missing-inputs")
    if subprocess.run(cmd).returncode != 0:
        return "build_seeds.py failed"
    # P4 needs current seeds/source checks, then a second seed build to apply any
    # new live website verification. A failed or timed-out probe leaves the
    # existing receipt and never stops intake.
    probe_websites()
    if subprocess.run(cmd).returncode != 0:
        return "build_seeds.py failed"
    refresh_published()
    env = {**os.environ, "DBT_PROFILES_DIR": str(ROOT / "analytics/dbt")}
    # The two full-coverage assertions are tagged slow (nightly full build); the
    # duplicate test is severity=warn, so a duplicate never stops intake.
    p = subprocess.run([str(ROOT / "analytics/.venv/bin/dbt"), "build", "--project-dir", str(ROOT / "analytics/dbt"),
                        "--full-refresh", "--quiet", "--exclude", "tag:slow"], env=env)
    if p.returncode != 0:
        return "dbt build failed"
    # Route the duplicate test's findings: exact pairs to dedup_auto.csv (which
    # build_seeds merges into CANDIDATE_DUPLICATES) and census-only pairs to the
    # non-blocking review queue.
    subprocess.run([str(ROOT / "analytics/.venv/bin/python"),
                    str(ROOT / "analytics/scripts/dedup_review.py")],
                   env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    built_marker().write_text(reading + "\n", encoding="utf-8")
    return ""


def geocode() -> str:
    """Census-geocode addresses that have no pin yet; rebuild unless the last successful
    rebuild already read this output with this binding. Compared with the last build, not
    with the output before this run: a rebuild that failed after a change is retried, and
    a receipt fixed after a build that found no binding (no pins) rebuilds even though
    the output is unchanged.
    Returns "" on success (or nothing to do), else what failed."""
    def run_geocode():
        p = subprocess.run(
            [str(ROOT / "analytics/.venv/bin/python"),
             str(ROOT / "analytics/scripts/geocode_incremental.py"), "--fetch"],
            capture_output=True, text=True,
        )
        if getattr(p, "stdout", None):
            print(p.stdout, end="")
        if getattr(p, "stderr", None):
            print(p.stderr, end="", file=sys.stderr)
        return p

    p = run_geocode()
    if p.returncode != 0:
        output = f"{getattr(p, 'stdout', '') or ''}{getattr(p, 'stderr', '') or ''}"
        if "UndefinedTable" not in output and "does not exist" not in output:
            return "geocode_incremental.py failed"
        # A dbt --full-refresh that aborts after dropping seed tables can leave
        # the views geocode input reads missing; earlier cycles then fail here
        # before rebuild() ever runs. Restore the dbt layer and retry once.
        failed = rebuild()
        if failed:
            return failed
        p = run_geocode()
        if p.returncode != 0:
            return "geocode_incremental.py failed"
    marker = built_marker()
    current = geocode_build_key()
    if marker.exists() and marker.read_text(encoding="utf-8").strip() == current:
        return ""
    failed = rebuild()
    if not failed:
        marker.write_text(current + "\n", encoding="utf-8")
    return failed


def _new_delivery(wp_dir: Path, status: dict[str, dict]) -> bool:
    """True when this package has a DONE.md the registry has not handled yet."""
    row = status.get(wp_dir.name)
    done = wp_dir / "DONE.md"
    return bool(row and _retry_fs(done.exists) and row.get("done_sha256") != sha256(done))


def cited_return_files(wp_id: str) -> list[Path]:
    """The package's ingested return files that cite sources and need a re-check."""
    tag = wp_id.replace("-", "")
    out = []
    for kind in sorted(RECHECKED):
        path = RET / f"{kind}_{tag}.csv"
        if _retry_fs(path.exists):
            out.append(path)
    return out


def missing_received_files(wp_id: str, done_sha: str = "") -> list[str]:
    """Return file names recorded in received.csv for this delivery that are absent from RET."""
    missing = []
    for row in read_csv(received_path()):
        if (row.get("wp_id") or "").strip() != wp_id:
            continue
        row_sha = (row.get("done_sha256") or "").strip()
        if done_sha and row_sha and row_sha != done_sha:
            continue
        fname = (row.get("file") or "").strip()
        if fname and not _retry_fs((RET / fname).exists):
            missing.append(fname)
    return sorted(set(missing))


def delivery_fingerprint(wp_id: str, done_sha: str = "") -> str:
    """What a successful source re-check is bound to: the DONE.md hash and the
    exact bytes of every source-citing return file. Empty when nothing is cited.
    A failed check is not recorded, and a revised or same-name file changes the
    fingerprint, so it cannot reuse an earlier success."""
    files = cited_return_files(wp_id)
    if not files:
        return ""
    h = hashlib.sha256((done_sha or "").encode("utf-8"))
    for path in files:
        h.update(b"\0" + path.name.encode("utf-8") + b"\0")
        h.update(sha256(path).encode("ascii"))
    return h.hexdigest()


def unrechecked_pending(status: dict[str, dict]) -> list[tuple[str, str]]:
    """(wp_id, fingerprint) for accepted packages not built in yet whose current
    delivery has no successful source re-check."""
    out = []
    for wp, row in sorted(status.items()):
        if row.get("state") not in ("pending_build", "build_failed"):
            continue
        fp = delivery_fingerprint(wp, row.get("done_sha256", ""))
        if fp and row.get("rechecked_sha256", "") != fp:
            out.append((wp, fp))
    return out


def cmd_pull(args) -> int:
    if not _retry_fs(DRIVE.exists):
        raise SystemExit(f"Drive folder {DRIVE} not mounted")
    # Only pull can defer outbound docs. Publish and all intake data stay strict.
    try:
        sync_reference()
    except OSError as exc:
        if exc.errno not in TRANSIENT_FS_ERRNOS:
            raise
        print(f"warning: reference sync deferred until next pull (errno {exc.errno})", file=sys.stderr)
    status = load_status()
    allow_missing = bool(getattr(args, "allow_missing_inputs", False))
    for wp in args.again:  # forget the handled DONE.md so the same delivery is processed again
        if wp in status:
            status[wp]["done_sha256"] = ""
    processed = 0
    max_packages = getattr(args, "max_packages", 0)
    # Re-check every new delivery in one process: the fetch pool then spans all of
    # them (one request per host, 48 hosts in flight) instead of paying process and
    # robots.txt startup per 150-row package. --no-batch-recheck restores the old
    # per-package behaviour; --no-recheck skips it entirely.
    batch_recheck = not args.no_recheck and not getattr(args, "no_batch_recheck", False)
    withdrawn_activity = []
    for wp_dir in _retry_fs(lambda: sorted((DRIVE / "returns").glob("WP-*"))):
        if not (_retry_fs(wp_dir.is_dir) and WP_RE.match(wp_dir.name)):
            continue
        new = _new_delivery(wp_dir, status)
        if new and max_packages and processed >= max_packages:
            print(f"reached --max-packages {max_packages}; the rest waits for the next run")
            break
        # Eligibility for source re-check is determined below from pending
        # deliveries and their fingerprints; mode only chooses batch vs per-package.
        result = pull_package(wp_dir, status, recheck=False)
        print(f"{wp_dir.name}: {result}")
        if result.startswith("withdrawn:") and ("DONE.md" in result or "STARTED.md" in result):
            withdrawn_activity.append(wp_dir.name)
        if new:
            processed += 1
    if withdrawn_activity:
        print("WARNING: withdrawn package(s) had unexpected activity and were not processed: "
              + ", ".join(withdrawn_activity), file=sys.stderr)
    save_status(status)
    # Every accepted package not yet built in, including ones whose build failed before:
    # their DONE.md is already handled, so this is the only place they get retried.
    pending = sorted(wp for wp, r in status.items() if r["state"] in ("pending_build", "build_failed"))
    missing_by_wp = {
        wp: files
        for wp in pending
        if (files := missing_received_files(wp, status[wp].get("done_sha256", "")))
    }
    if missing_by_wp:
        for wp, files in missing_by_wp.items():
            status[wp]["build_error"] = (
                f"missing return file(s): {', '.join(files)}; restore before marking ingested"
            )
        save_status(status)
        if not allow_missing:
            print(f"missing received return file(s) for {', '.join(sorted(missing_by_wp))}; not building")
            return 1
    if not args.no_recheck:
        need = [(wp, fp) for wp, fp in unrechecked_pending(status) if wp not in missing_by_wp]
        if need:
            python = analytics_python()
            if batch_recheck:
                files = sorted({p for wp, _ in need for p in cited_return_files(wp)})
                print(f"re-checking {len(files)} new return file(s) in one pass")
                p = subprocess.run([python, str(ROOT / "analytics/scripts/recheck_sources.py"),
                                    *map(str, files)])
                if p.returncode != 0:
                    # Do not rebuild unverified facts: the delivery fingerprint stays
                    # unrecorded, so the next pull retries the re-check before building.
                    print("source re-check failed; packages will be retried on the next pull")
                    return 1
                for wp, fp in need:
                    if delivery_fingerprint(wp, status[wp].get("done_sha256", "")) == fp:
                        status[wp]["rechecked_sha256"] = fp
                save_status(status)
            else:
                failed_wps = []
                for wp, fp in need:
                    pkg_files = cited_return_files(wp)
                    print(f"re-checking {len(pkg_files)} return file(s) for {wp}")
                    p = subprocess.run([python, str(ROOT / "analytics/scripts/recheck_sources.py"),
                                        *map(str, pkg_files)])
                    if p.returncode != 0:
                        print(f"source re-check failed for {wp}; will be retried on the next pull")
                        failed_wps.append(wp)
                    elif delivery_fingerprint(wp, status[wp].get("done_sha256", "")) == fp:
                        status[wp]["rechecked_sha256"] = fp
                        save_status(status)
                if failed_wps:
                    return 1
    if pending and not args.no_recheck:
        unverified = [wp for wp, _ in unrechecked_pending(status) if wp not in missing_by_wp]
        if unverified:
            print(f"source re-check still needed for {', '.join(unverified)}; not building")
            return 1
    rc = 0
    if pending and not args.no_build:
        failed = rebuild(allow_missing_inputs=True) if allow_missing else rebuild()
        for wp in pending:
            if wp in missing_by_wp:
                status[wp].update(
                    state="pending_build",
                    ingested_at="",
                    build_error=f"missing return file(s): {', '.join(missing_by_wp[wp])}; restore before marking ingested",
                )
            elif failed:
                status[wp].update(state="build_failed", build_error=f"{failed} at {now_utc()}; retried on the next pull")
            else:
                status[wp].update(state="ingested", ingested_at=now_utc(), build_error="")
        save_status(status)
        print(f"rebuild {'FAILED: ' + failed if failed else 'ok'} for {', '.join(pending)}")
        rc = 1 if failed else 0
    # Every pull, not only after a delivery: rows a failed Census call left behind are retried.
    if not args.no_build and not args.no_geocode and rc == 0:
        failed = geocode()
        print(f"geocode {'FAILED: ' + failed if failed else 'ok'}")
        rc = 1 if failed else 0
    queued = sum(r["state"] in ("queued", "needs_fix") for r in status.values())
    print(f"{queued} package(s) waiting for Muse")
    if queued == 0:
        print("queue is empty: make the next package with new-discovery, then publish it")
    if rc == 0:
        copied = copy_pull_inputs_to_private_store()
        if copied:
            print(f"private store: copied {copied} return/re-check file(s)")
    return rc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    p = sub.add_parser("new-discovery", help="build a discovery package in muse_handoff/outbox/")
    p.add_argument("--title", required=True)
    p.add_argument("--state", required=True, help="two-letter state code")
    p.add_argument("--cities", required=True, help="'City=cap,City=cap'")
    p.add_argument("--other", default="", help="extra rows without a known list, e.g. 'Any other Marin city=10'")
    p.add_argument("--db", default=str(ROOT / "holyhub.db"), help="local directory snapshot (read only)")
    p.add_argument("--seeds", default=str(ROOT / "analytics/dbt/seeds"))
    p.add_argument("--note", default="", help="a 'Why this package' paragraph for TASK.md")
    p.set_defaults(fn=cmd_new_discovery)
    p = sub.add_parser("new-leads", help="build a lead-checking package from a leads CSV (irs_leads.py)")
    p.add_argument("--title", required=True)
    p.add_argument("--state", required=True)
    p.add_argument("--leads", required=True)
    p.add_argument("--db", default=str(ROOT / "holyhub.db"))
    p.add_argument("--seeds", default=str(ROOT / "analytics/dbt/seeds"))
    p.set_defaults(fn=cmd_new_leads)
    p = sub.add_parser("new-service-fixes", help="ask Muse to re-quote service times for these subjects")
    p.add_argument("--title", required=True)
    p.add_argument("--ids", required=True, help="comma-separated church_ids and candidate refs")
    p.add_argument("--note", default="", help="a 'Why these rows' paragraph for TASK.md")
    p.set_defaults(fn=cmd_new_service_fixes)
    p = sub.add_parser("new-verify", help="ask Muse what these directory records are (results.csv per church_id)")
    p.add_argument("--title", required=True)
    p.add_argument("--rows", required=True, help="CSV: church_id, handling, why[, directory_denomination, website_reading]")
    p.add_argument("--db", default=str(ROOT / "holyhub.db"), help="local directory snapshot (read only)")
    p.add_argument("--reference-csv", default=None,
                   help="CSV of current directory fields keyed by church_id; replaces the --db snapshot")
    p.add_argument("--note", default="", help="a 'Why this package' paragraph for TASK.md")
    p.set_defaults(fn=cmd_new_verify)
    p = sub.add_parser("new-recheck", help="ask Muse to re-check every unresolved new congregation (brief section A)")
    p.add_argument("--title", required=True)
    p.add_argument("--size", type=int, default=100, help="congregations per package")
    p.add_argument("--tasks", default="", help="only rows first reported by these tasks, e.g. 'WP0020,WP0021'")
    p.add_argument("--unverified-active", action="store_true",
                   help="active congregations whose dated quote our re-check could not verify, not unresolved ones")
    p.add_argument("--conflict-rows", default="",
                   help="CSV: candidate_ref, identity_conflict[, recheck fields] from an identity conflict router")
    p.add_argument("--seeds", default=str(ROOT / "analytics/dbt/seeds"))
    p.set_defaults(fn=cmd_new_recheck)
    p = sub.add_parser("withdraw", help="withdraw queued package(s) without deleting outbox or status row")
    p.add_argument("wp_ids", nargs="+", metavar="WP-xxxx")
    p.add_argument("--note", default="", help="optional note saved on the withdrawn status row")
    p.set_defaults(fn=cmd_withdraw)
    p = sub.add_parser("publish", help="copy a package to the Drive outbox and queue it")
    p.add_argument("wp_id")
    p.set_defaults(fn=cmd_publish)
    p = sub.add_parser("pull", help="ingest delivered packages")
    p.add_argument("--no-recheck", action="store_true")
    p.add_argument("--no-batch-recheck", action="store_true",
                   help="re-check each package in its own process instead of one pass over all new files")
    p.add_argument("--no-build", action="store_true")
    p.add_argument("--no-geocode", action="store_true", help="skip the Census step for addresses without a pin")
    p.add_argument("--allow-missing-inputs", "--allow-missing", dest="allow_missing_inputs",
                   action="store_true",
                   help="override the seed guard when received returns or re-checks are missing")
    p.add_argument("--max-packages", type=int, default=0, metavar="N",
                   help="process at most N new deliveries this run (0 = all); run again for the rest")
    p.add_argument("--again", nargs="*", default=[], metavar="WP-xxxx",
                   help="process these packages' current DONE.md again (after a rule change)")
    p.set_defaults(fn=cmd_pull)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
