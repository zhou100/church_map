"""Build the bulk Muse queue: top-20 metros first, ordered by evidence likelihood.

The owner asked for one queue instead of round-by-round pilots (issue #145 §4).
This script selects directory rows and candidate rows, orders them, and creates
local `muse_handoff/outbox/WP-xxxx/` packages. It never publishes to production;
`--publish` only copies the local packages to the shared Drive outbox, in queue
order, which is the approved hand-off (`drive_sync.py publish`).

Order inside each metro (evidence likelihood):
  1. ambiguous website candidates from #123 (a candidate site, not on record);
  2. rows with a live website on record;
  3. rows whose only known lead is a Facebook Page (routed to the FB queue);
  4. rows with a phone, an OSM minimum-profile match, or a street address;
  5. rows with none of the above ("no website") last.

Metros are staggered: packages are emitted round-robin across the top-20 metros, so
packages that may run in parallel do not share a host. Within one package a website
host appears at most once. After the top 20, the national remainder is ordered by the
church count of each (state, city) group (the metro seed stops at 20), with the
small-town tail last; it is one lane, so packages stay full and differ by host.

Exclusions kept from the existing selection:
  * `source = 'muse'` rows (published from Muse already);
  * church_ids in any manifest / results / batch manifest already sent to Muse,
    including subjects already in a service-fix or worship-location package;
  * rows in the #123 sample (they were part of that study; only its ambiguous
    rows are queued, in tier 1);
  * `build_seeds.CANDIDATE_DUPLICATES` for candidates, and rows already queued or
    dispatched recently with the same reference fingerprint (`--history`).
The dedupe helpers are the identity router's (`scripts/route_identity_conflicts_to_muse.py`).

Package sizes (Muse's capacity answer, 2026-12-12):
  * verify and recheck: 100-150 rows per package (a whole-queue build rebalances the
    last packages so none is left below 100);
  * find (D12 discovery sources): about 50;
  * worship-location and service-times confirms: up to 300.

Private inputs (names, addresses, phones stay out of the public repo):
  --i123-results  the private #123 results.jsonl (candidate_urls, checker_verdict)
  --osm-plan      the private #133 plan.jsonl (which rows have an OSM match)

Examples:
    python3 muse_handoff/build_bulk_queue.py --i123-results ~/churchmap-private/123/results.jsonl \
        --osm-plan ~/churchmap-private/133/plan.jsonl --target 30000 --work-dir /tmp/bulkqueue
    python3 muse_handoff/build_bulk_queue.py --build --target 30000 ...
    python3 muse_handoff/build_bulk_queue.py --build --publish ...

stdout is a counts-only JSON summary. The per-package plan (wp_id, kind, metro,
rows) is also written to `--work-dir` with mode 0600.
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import csv
import glob
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HANDOFF = Path(__file__).resolve().parent
ROOT = HANDOFF.parent
OUTBOX = HANDOFF / "outbox"
SEEDS = ROOT / "analytics/dbt/seeds"
DB = ROOT / "holyhub.db"
METRO_SEED = ROOT / "backend/data/metro_demand.json"

VERIFY_SIZE = 150
VERIFY_MIN = 100
RECHECK_SIZE = 150
FACT_SIZE = 300
FIND_CAP = 50
DEFAULT_TARGET = 30000
DEFAULT_HISTORY = OUTBOX / "dispatch_history.jsonl"
FIXABLE = {"not_found", "partial", "not_an_excerpt", "unsupported", "source_gone", "robots_blocked"}

TIERS = ("1_i123", "2_website", "3_fb_lead", "4_contact_or_osm", "5_no_website")
# The metro seed ranks only the top 20 metros (backend/data/metro_demand.json); every
# other place is "other".  For the national remainder we therefore order by the church
# count of each (state, city) group -- the available density proxy for the next metros --
# and leave the long tail of small places last.
TIER_LABEL = {
    "1_i123": "candidate site found by search",
    "2_website": "website on record",
    "3_fb_lead": "Facebook Page lead only",
    "4_contact_or_osm": "phone, address or OSM match",
    "5_no_website": "no website",
}
DB_COLS = ["church_id", "name", "city", "state", "address", "website", "phone", "source",
           "external_id", "denomination", "latitude", "longitude"]
REFERENCE_COLS = ["church_id", "name", "city", "state", "latitude", "longitude", "address",
                  "website", "phone", "source", "external_id", "denomination"]

# Directory denomination is a hint, never evidence: these stay in scope only to
# settle what the entity is (D-1/N8), so their handling is the cheap one.
SCOPE_ONLY = ("jewish", "judaism", "islam", "muslim", "buddhis", "hindu", "sikh", "jain",
              "baha", "taoist", "shinto", "zoroastrian", "pagan", "spiritualist", "scientolog")
LABELED_MINIMAL = ("latter-day saint", "lds", "jehovah")

BUILD_NOTE = (
    "Bulk queue (2026-12-12). Rows are ordered by evidence likelihood within each metro: "
    "candidate site found by search, then a website on record, then a Facebook Page lead, then a "
    "phone, address or OSM match, then no website. You may work on up to 4 packages at a time "
    "(6 when they are all verify or recheck batches). Package sizes are in `README_FOR_MUSE.md`. "
    "Record `minutes_spent` per row in the run log.")
FB_NOTE = (
    "Facebook second pass. These rows have a known Facebook Page lead. This is already the targeted "
    "second pass: open that Page and decide. Read its newest posts, events and About section; use a "
    "dated post within 12 months as status evidence and fill facts the Page states. Do not write "
    "`facebook lead` in `notes` again; if the Page cannot settle activity, record what you checked "
    "and keep `status = unresolved` with the A4 activity-checked line.")
FIND_NOTE = (
    "Bulk queue: find congregations missing from our directory in the cities of this metro. Use "
    "web search, denomination locators and IRS EO BMF leads (D12, v3.9) and apply section A in "
    "full; the caps are maximums, and every new lead below a city's cap is researched. Do not use "
    "churchfinder.com or church.oursweb.net; these two sites must not be used. Report the sources "
    "searched and counts per city in `run_log.md`.")


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------ io helpers

def read_csv(path) -> list[dict]:
    path = Path(path)
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig") as f:
        return [{str(k): ("" if v is None else v) for k, v in row.items() if k}
                for row in csv.DictReader(f)]


def write_private_csv(path: Path, cols: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def sha(*parts: object) -> str:
    return hashlib.sha256("|".join(str(p or "") for p in parts).encode()).hexdigest()


# ------------------------------------------------------------------ inputs

def load_metro_index(path: Path) -> dict[tuple[str, str], tuple[int, str]]:
    """(lower city, upper state) -> (rank, metro name) from the #110 seed."""
    out: dict[tuple[str, str], tuple[int, str]] = {}
    for m in json.load(open(path, encoding="utf-8"))["metros"]:
        for state, cities in m["cities_by_state"].items():
            for city in cities:
                out[(city.strip().lower(), state.upper())] = (int(m["rank"]), m["name"])
    return out


def metro_of(row: dict, index: dict) -> tuple[int, str]:
    return index.get(((row.get("city") or "").strip().lower(),
                      (row.get("state") or "").strip().upper()), (99, "other"))


def read_churches(db: Path) -> list[dict]:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = con.execute("select " + ",".join(DB_COLS) + " from Churches").fetchall()
    finally:
        con.close()
    return [dict(zip(DB_COLS, r)) for r in rows]


def sent_church_ids() -> set[str]:
    """Every church_id already sent to Muse, or already reported by Muse."""
    ids: set[str] = set()
    paths = (glob.glob(str(OUTBOX / "WP-*" / "manifest.csv"))
             + glob.glob(str(OUTBOX / "WP-*" / "verify_input.csv"))
             + glob.glob(str(OUTBOX / "WP-*" / "service_fix_input.csv"))
             + glob.glob(str(OUTBOX / "WP-*" / "worship_location_input.csv"))
             + glob.glob(str(HANDOFF / "batch_*_manifest.csv"))
             + [str(SEEDS / "muse_manifest.csv"), str(SEEDS / "muse_results.csv")])
    for path in paths:
        for r in read_csv(Path(path)):
            value = (r.get("church_id") or r.get("subject_id") or "").strip()
            if value:
                ids.add(value)
    return ids


def read_i123(path) -> dict[str, dict]:
    """Ambiguous #123 candidates: a candidate site exists but is not on record."""
    if path is None or not Path(path).exists():
        return {}
    out = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        cid = str(row.get("church_id") or "")
        if not cid:
            continue
        if row.get("checker_verdict") in ("match", "no candidate") or row.get("reason") == "non_public_host":
            continue
        out[cid] = row
    return out


def read_i123_sample(path) -> set[str]:
    if path is None or not Path(path).exists():
        return set()
    return {str(json.loads(line)["church_id"]) for line in
            Path(path).read_text(encoding="utf-8").splitlines() if line.strip()}


def read_osm_ids(path) -> set[str]:
    """church_ids with an OpenStreetMap minimum-profile match (#133)."""
    if path is None or not Path(path).exists():
        return set()
    out = set()
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        cid = row.get("church_id")
        if cid:
            out.add(str(cid))
    return out


def host_of(url: str) -> str:
    url = (url or "").strip().lower()
    if not url:
        return ""
    m = re.match(r"^(?:https?://)?([^/?#]+)", url)
    host = m.group(1) if m else ""
    return host[4:] if host.startswith("www.") else host


def is_facebook(url: str) -> bool:
    host = host_of(url)
    return host == "facebook.com" or host.endswith(".facebook.com") or host == "fb.com"


# ------------------------------------------------------------------ selection

def tier_of(row: dict, i123: dict, osm: set[str]) -> str:
    cid = str(row.get("church_id"))
    web = (row.get("website") or "").strip()
    if cid in i123:
        return "1_i123"
    if web and not is_facebook(web):
        return "2_website"
    if web:
        return "3_fb_lead"
    if (row.get("phone") or "").strip() or (row.get("address") or "").strip() or cid in osm:
        return "4_contact_or_osm"
    return "5_no_website"


def handling_of(row: dict) -> str:
    denom = (row.get("denomination") or "").lower()
    if any(k in denom for k in LABELED_MINIMAL):
        return "labeled_minimal"
    if any(k in denom for k in SCOPE_ONLY):
        return "scope_check_only"
    return "full"


def directory_items(churches: list[dict], index: dict, sent: set[str], sample: set[str],
                    i123: dict, osm: set[str]) -> list[dict]:
    """In-scope directory rows with their metro, tier and reference fingerprint."""
    items = []
    for row in churches:
        cid = str(row.get("church_id"))
        if cid in sent or (row.get("source") or "").strip() == "muse":
            continue
        if cid in sample and cid not in i123:
            continue  # part of the #123 phase-1 study
        rank, name = metro_of(row, index)
        tier = tier_of(row, i123, osm)
        web = (row.get("website") or "").strip()
        host = "" if is_facebook(web) else host_of(web)
        items.append({
            "kind": "verify", "church_id": cid, "rank": rank, "metro": name,
            "state": (row.get("state") or "").strip().upper(), "tier": tier,
            "host": host, "row": row,
            "i123": i123.get(cid, {}),
            "reference_sha256": sha(row.get("name"), row.get("city"), row.get("state"),
                                    row.get("address"), row.get("website"), row.get("phone")),
        })
    return items


def sort_key(item: dict) -> tuple:
    """Top-20 metros by rank (tier inside each), then the national remainder by the
    church count of its (state, city) group, with the long tail of small places last."""
    if item["rank"] <= 20:
        return (0, item["rank"], item["metro"], TIERS.index(item["tier"]),
                item["host"] or "~", item["reference_sha256"])
    return (1, -item.get("market_size", 0),
            item.get("market", ("", ""))[0],
            item.get("market", ("", ""))[1],
            TIERS.index(item["tier"]),
            item["host"] or "~", item["reference_sha256"])


def ordered(items: list[dict]) -> list[dict]:
    """Sort in queue order, ranking the non-top-20 places by their remaining church count.

    The metro seed stops at rank 20, so a row outside it has no metro name.  We use its
    (state, city) group and its size in THIS selection as the density proxy: the biggest
    remaining places come first and the one-church towns come last.
    """
    market = collections.Counter(
        ((it["state"], (it["row"].get("city") or "").strip().lower())
         for it in items if it["rank"] > 20))
    for it in items:
        if it["rank"] > 20:
            it["market"] = (it["state"], (it["row"].get("city") or "").strip().lower())
            it["market_size"] = market[it["market"]]
        else:
            it["market"] = ("", "")
            it["market_size"] = 0
    return sorted(items, key=sort_key)


def lane_of(item: dict) -> str:
    """Top-20 metros get one lane each (staggered); the national remainder is one lane,
    ordered by remaining church count, so packages stay full and differ by host (host groups)."""
    return f"metro:{item['rank']:02d}" if item["rank"] <= 20 else "national"


def _split_even(rows: list[dict], parts: int) -> list[list[dict]]:
    base, extra = divmod(len(rows), parts)
    out, at = [], 0
    for n in range(parts):
        take = base + (1 if n < extra else 0)
        out.append(rows[at:at + take])
        at += take
    return out


def _rebalance_tail(batches: list[list[dict]], size: int, min_size: int) -> list[list[dict]]:
    """Remove a final package below `min_size` by pooling trailing batches and re-splitting.

    Only the last package is touched, and only when it is under the minimum.  The pool
    grows until every resulting package is within `min_size`..`size`; if no pool can,
    the batches are left as they were (a genuinely tiny tail).  This keeps a 102k-row
    queue of 150-row packages from ending in a 24-row package.
    """
    if not batches or len(batches[-1]) >= min_size:
        return batches
    for k in range(1, len(batches) + 1):
        pool = batches[-k:]
        total = sum(len(b) for b in pool)
        parts = -(-total // size)  # ceil(total / size)
        if parts < 1:
            continue
        lo = total // parts
        hi = -(-total // parts)
        if lo >= min_size and hi <= size:
            rows = [row for batch in pool for row in batch]
            return batches[:-k] + _split_even(rows, parts)
    return batches


def stagger_batches(items: list[dict], size: int, min_size: int | None = None,
                    lane_fn=None) -> list[list[dict]]:
    """Round-robin across lanes so consecutive packages use different metros/states.

    A host group stays in one package, so two packages that may run in parallel do
    not share a host. A group is only split when that is the only way to keep a
    package within `min_size`..`size` rows; a Page host is not a host, because every
    Facebook lead lives on facebook.com and the FB queue is its own lane.
    """
    if size < 1:
        raise ValueError("batch size must be positive")
    min_size = size if min_size is None else min_size
    if min_size > size:
        raise ValueError("min_size must not exceed size")
    lane_fn = lane_fn or lane_of
    lanes: collections.OrderedDict[str, list[dict]] = collections.OrderedDict()
    for item in items:
        lanes.setdefault(lane_fn(item), []).append(item)

    def groups(rows: list[dict]) -> list[tuple[str, list[dict]]]:
        out: list[tuple[str, list[dict]]] = []
        for row in rows:
            host = row.get("host") or ""
            if out and out[-1][0] == host:
                out[-1][1].append(row)
            else:
                out.append((host, [row]))
        return out

    queues = {lane: collections.deque(groups(rows)) for lane, rows in lanes.items()}
    order = list(queues)
    batches: list[list[dict]] = []
    while any(queues[k] for k in order):
        for lane in order:
            q = queues[lane]
            if not q:
                continue
            batch: list[dict] = []
            while q:
                host, group = q[0]
                if not batch and len(group) > size:  # one host wider than a package
                    batch.extend(group[:size])
                    q[0] = (host, group[size:])
                    break
                if len(batch) + len(group) <= size:
                    q.popleft()
                    batch.extend(group)
                    if len(batch) >= size:
                        break
                    continue
                if len(batch) >= min_size:
                    break  # close this package; the group starts the next one
                take = size - len(batch)  # fill to size, splitting the group
                batch.extend(group[:take])
                q[0] = (host, group[take:])
                break
            if batch:
                batches.append(batch)
    # Only the single-lane remainder is rebalanced: a multi-lane (top-20) build keeps
    # its round-robin order so parallel packages still come from different metros.
    if len(lanes) <= 1:
        return _rebalance_tail(batches, size, min_size)
    return batches


def plan_queue(churches: list[dict], index: dict, sent: set[str], sample: set[str],
               i123: dict, osm: set[str], target: int, reserved: int) -> dict:
    """Choose the ordered rows: all top-20 metros, then the remaining places by church
    count, with each place's tier order (ambiguous candidate, website, contact, no website)."""
    items = ordered(directory_items(churches, index, sent, sample, i123, osm))
    top = [x for x in items if x["rank"] <= 20]
    other = [x for x in items if x["rank"] > 20]
    fb = [x for x in top + other if x["tier"] == "3_fb_lead"]
    verify_top = [x for x in top if x["tier"] != "3_fb_lead"]
    other_i123 = [x for x in other if x["tier"] == "1_i123"]
    other_web = [x for x in other if x["tier"] == "2_website"]
    other_contact = [x for x in other if x["tier"] == "4_contact_or_osm"]
    other_bare = [x for x in other if x["tier"] == "5_no_website"]
    budget = max(0, target - reserved)
    picked = verify_top + other_i123 + other_web + other_contact
    if len(picked) < budget:
        picked += other_bare[:budget - len(picked)]
    else:
        picked = picked[:budget]
    # Re-apply the queue order after the budget pick: a remaining place's rows stay
    # together even when the selection mixes tiers (place before tier), which is the
    # owner's "remaining metros by church count, then non-metro" order.
    keep = {x["church_id"] for x in picked}
    chosen = [x for x in items if x["church_id"] in keep]
    phases = [
        [x for x in chosen if x["rank"] <= 20],
        [x for x in chosen if x["rank"] > 20],
    ]
    return {
        "chosen": chosen, "phases": [p for p in phases if p], "fb": fb,
        "counts": {
            "top20_eligible": len(top), "other_eligible": len(other),
            "top20_by_tier": dict(collections.Counter(x["tier"] for x in top)),
            "other_by_tier": dict(collections.Counter(x["tier"] for x in other)),
            "chosen_by_tier": dict(collections.Counter(x["tier"] for x in chosen)),
            "fb_rows": len(fb),
        },
    }


def why_for(item: dict) -> str:
    tier = item["tier"]
    row = item["row"]
    if tier == "1_i123":
        code = (item["i123"].get("checker_verdict") or "unclear").split(":")[0]
        return (f"No website on record. Automated search found the candidate site in website_reading; "
                f"checker {code}. Decide whether it is this congregation's own site; if not, say whose it is in notes. "
                f"Then settle entity_type and status with a dated source and fill the facts you can source.")
    if tier == "2_website":
        return ("On record with this website. Confirm the site belongs to this congregation (it can belong to "
                "another church), decide whether it still meets today, and cite each fact from its own pages.")
    if tier == "3_fb_lead":
        return ("No confirmed website. A known Facebook Page lead is in website_reading. This is the "
                "Facebook second pass: open that Page and decide; do not write `facebook lead` in notes again. "
                "Use a dated post within 12 months as status evidence and fill facts the Page states; if the "
                "Page cannot settle activity, record what you checked and keep unresolved with the A4 line.")
    if tier == "4_contact_or_osm":
        how = ("a street address" if (row.get("address") or "").strip() else
               "a phone number" if (row.get("phone") or "").strip() else "an OpenStreetMap match")
        return (f"No website on record, but the record has {how}. Use it to find the congregation's own site or "
                f"Page, decide whether it still meets today, and fill the facts you can source.")
    return ("No website on record. Find its own site or Page, whether it meets today, and the facts you can source. "
            "A congregation with no own site and no Page is a fine answer: say what you searched in notes.")


def website_reading_for(item: dict) -> str:
    if item["tier"] == "1_i123":
        urls = item["i123"].get("candidate_urls") or []
        return f"candidate site (automated search, not on record): {urls[0]}" if urls else ""
    if item["tier"] == "3_fb_lead":
        return f"known Facebook Page lead (not on record): {item['row'].get('website') or ''}"
    return ""


def reference_row(item: dict) -> dict:
    row = item["row"]
    out = {col: row.get(col, "") or "" for col in REFERENCE_COLS}
    if item["tier"] == "3_fb_lead":
        out["website"] = ""  # a Page lead is not the recorded website
    return out


# ------------------------------------------------------------------ drive_sync calls

def _drive_sync_module():
    sys.path.insert(0, str(HANDOFF))
    import drive_sync  # noqa: PLC0415
    return drive_sync


def run_drive_sync(argv: list[str]) -> tuple[int, str]:
    """Call drive_sync with both streams captured; returns (rc, stdout)."""
    d = _drive_sync_module()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        try:
            rc = int(d.main(argv))
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 1
    return rc, buf.getvalue()


def _wp_from(stdout: str) -> str:
    m = re.match(r"^(WP-\d{4})", stdout.strip())
    return m.group(1) if m else ""


def status_file() -> Path:
    """The status registry in the private store, falling back to the older local
    and Drive mirrors (same lookup as topup_queue.sh)."""
    candidates = []
    registry = os.environ.get("CHURCHMAP_REGISTRY_DIR")
    if registry:
        candidates.append(Path(registry) / "status.csv")
    candidates.append(OUTBOX / "status.csv")
    drive = os.environ.get("CHURCHMAP_DRIVE")
    if drive:
        candidates.append(Path(drive) / "status.csv")
    for path in candidates:
        if path.exists():
            return path
    return candidates[0]


def load_status() -> dict[str, dict]:
    return {r.get("wp_id", ""): r for r in read_csv(status_file())}


CANDIDATE_FACT_FIELDS = (
    "candidate_name", "current_name_native", "denomination_stated", "city", "zip",
    "official_url", "facebook_page_url", "fb_last_post_date", "street_address",
    "address_is_worship_location", "phone", "service_times_verbatim",
    "service_languages", "kids_program_verbatim",
)


def load_candidate_notes(seeds: Path, returns_dirs: list[Path] | None = None) -> dict[str, str]:
    """Research notes for each candidate from its current `source_file` return."""
    candidates = read_csv(Path(seeds) / "muse_candidates.csv")
    roots = returns_dirs if returns_dirs is not None else [
        HANDOFF / "returns",
        (Path(os.environ["CHURCHMAP_DRIVE"]) / "returns")
        if os.environ.get("CHURCHMAP_DRIVE") else None,
    ]
    by_source: dict[str, set[str]] = collections.defaultdict(set)
    for row in candidates:
        if (row.get("source_file") or "").strip() and row.get("candidate_id"):
            by_source[row["source_file"].strip()].add(row["candidate_id"])
    notes: dict[str, str] = {}
    for source_file, refs in sorted(by_source.items()):
        paths = []
        stem = source_file.removeprefix("new_candidates_").removesuffix(".csv") \
            if hasattr(source_file, "removeprefix") else source_file
        for root in roots:
            if root is None or not Path(root).exists():
                continue
            paths.append(Path(root) / source_file)
            m = re.match(r"^new_candidates_(WP\d{4})\.csv$", source_file)
            if m:
                paths.append(Path(root) / f"WP-{m.group(1)[2:]}" / "new_candidates.csv")
            paths.append(Path(root) / stem / "new_candidates.csv")
        for path in paths:
            if not path.exists():
                continue
            try:
                rows = read_csv(path)
            except (OSError, UnicodeDecodeError):
                continue
            for row in rows:
                ref = (row.get("candidate_ref") or "").strip()
                if ref in refs:
                    note = (row.get("notes") or "").strip()
                    if note:
                        notes[ref] = note
            break
    return notes


def is_facebook_second_pass(row: dict, candidate: dict, notes: dict[str, str]) -> bool:
    """An unresolved candidate with a Facebook lead in its notes or a known Page."""
    ref = row.get("candidate_ref") or row.get("candidate_id") or ""
    if "facebook lead" in (notes.get(ref) or "").casefold():
        return True
    if any((candidate.get(k) or "").strip() for k in
           ("facebook_page_url", "fb_page_evidence", "fb_last_post_date")):
        return True
    official = (candidate.get("official_url") or "").casefold()
    return "facebook.com" in official or "fb.com" in official


def twice_rechecked_without_new(rows: list[dict], status: dict[str, dict],
                                outbox: Path, returns_dirs: list[Path] | None = None
                                ) -> tuple[set[str], dict[str, int]]:
    """Candidate refs whose last two ingested rechecks both returned unresolved
    with no changed fact. Never counts active rechecks as 'nothing new'."""
    refs = {r.get("candidate_ref") for r in rows if r.get("candidate_ref")}
    if not refs:
        return set(), {"excluded": 0, "all_rounds_nothing": 0}
    roots = returns_dirs if returns_dirs is not None else [
        HANDOFF / "returns",
        (Path(os.environ["CHURCHMAP_DRIVE"]) / "returns")
        if os.environ.get("CHURCHMAP_DRIVE") else None,
    ]
    packages = []
    for pkg in sorted(Path(outbox).glob("WP-*")):
        inp = pkg / "recheck_input.csv"
        if not inp.exists() or (status.get(pkg.name) or {}).get("state") != "ingested":
            continue
        inputs = read_csv(inp)
        if not inputs:
            continue
        outputs = {}
        for root in roots:
            if root is None:
                continue
            for candidate in (Path(root) / f"new_candidates_{pkg.name.replace('-', '')}.csv",
                              Path(root) / pkg.name / "new_candidates.csv"):
                if candidate.exists():
                    try:
                        for out in read_csv(candidate):
                            ref = (out.get("candidate_ref") or "").strip()
                            if ref:
                                outputs[ref] = out
                    except (OSError, UnicodeDecodeError):
                        pass
                    break
            else:
                continue
            break
        packages.append(({r["candidate_ref"]: r for r in inputs if r.get("candidate_ref")},
                         outputs))
    excluded, all_nothing = set(), 0
    for ref in refs:
        rounds = []
        for inputs, outputs in packages:
            if ref not in inputs:
                continue
            inp, out = inputs[ref], outputs.get(ref)
            changed = out is None or any(
                (inp.get(f) or "").strip() != (out.get(f) or "").strip()
                for f in CANDIDATE_FACT_FIELDS)
            status_value = (out.get("status") or "").strip() if out is not None else ""
            rounds.append(out is not None and status_value == "unresolved" and not changed)
        if len(rounds) >= 2:
            if all(rounds):
                all_nothing += 1
            if rounds[-1] and rounds[-2]:
                excluded.add(ref)
    return excluded, {"excluded": len(excluded), "all_rounds_nothing": all_nothing}


def queued_subjects(outbox: Path, status: dict) -> set[str]:
    """Subject ids in local packages that are not ingested yet (router's rule)."""
    queued: set[str] = set()
    for package in sorted(Path(outbox).glob("WP-*")):
        if not package.is_dir() or not re.match(r"^WP-\d{4}$", package.name):
            continue
        if (status.get(package.name) or {}).get("state") in ("ingested", "withdrawn"):
            continue
        for name, column in (("verify_input.csv", "church_id"),
                             ("recheck_input.csv", "candidate_ref"),
                             ("service_fix_input.csv", "subject_id"),
                             ("worship_location_input.csv", "subject_id")):
            for row in read_csv(package / name):
                value = (row.get(column) or "").strip()
                if value:
                    queued.add(value)
    return queued


def drop_used_subjects(rows: list[dict], used: set[str]) -> list[dict]:
    """Keep one open package per subject: skip rows whose subject is already used."""
    kept = []
    for row in rows:
        sid = str(row.get("subject_id") or "").strip()
        if sid and sid in used:
            continue
        if sid:
            used.add(sid)
        kept.append(row)
    return kept


def load_history(path: Path | None) -> dict[str, dict]:
    latest: dict[str, dict] = {}
    if path is None or not Path(path).exists():
        return latest
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        sid = row.get("subject_id")
        if not isinstance(sid, str) or not sid:
            continue
        prev = latest.get(sid)
        if prev is None or (row.get("dispatched_at") or "") >= (prev.get("dispatched_at") or ""):
            latest[sid] = row
    return latest


def recently_dispatched(item: dict, history: dict[str, dict], recent_days: int) -> bool:
    entry = history.get(item["church_id"])
    if not entry:
        return False
    if entry.get("reference_sha256") != item["reference_sha256"]:
        return False
    stamp = entry.get("dispatched_at") or ""
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return False
    return datetime.now(timezone.utc) - when <= timedelta(days=recent_days)


def write_history(items: list[dict], wp_by_subject: dict[str, str], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = now_utc()
    with open(path, "a", encoding="utf-8") as f:
        for item in items:
            f.write(json.dumps({"subject_id": item["church_id"], "subject_type": "church",
                                "reference_sha256": item["reference_sha256"],
                                "dispatched_at": stamp,
                                "wp_id": wp_by_subject.get(item["church_id"], "")},
                               sort_keys=True) + "\n")


# ------------------------------------------------------------------ builders

def build_verify(items: list[dict], work: Path, kind: str, note: str, seq: int,
                 size: int = VERIFY_SIZE, min_size: int = VERIFY_MIN,
                 lane_fn=None) -> list[dict]:
    made = []
    for n, batch in enumerate(stagger_batches(items, size, min_size, lane_fn), 1):
        if kind == "verify_fb":
            label = "Facebook leads (targeted second pass)"
        else:
            label = batch[0]["metro"] if batch[0]["rank"] <= 20 else batch[0]["state"]
        title = f"bulk queue {seq:03d} — {label}: {TIER_LABEL[batch[0]['tier']]}"
        rows_f = work / f"verify_{seq:03d}_{n:02d}_rows.csv"
        refs_f = work / f"verify_{seq:03d}_{n:02d}_refs.csv"
        write_private_csv(rows_f, ["church_id", "handling", "why", "website_reading"],
                          [{"church_id": it["church_id"], "handling": handling_of(it["row"]),
                            "why": why_for(it), "website_reading": website_reading_for(it)}
                           for it in batch])
        write_private_csv(refs_f, REFERENCE_COLS, [reference_row(it) for it in batch])
        rc, out = run_drive_sync(["new-verify", "--title", title, "--rows", str(rows_f),
                                  "--reference-csv", str(refs_f), "--note", note])
        wp = _wp_from(out) if rc == 0 else ""
        if not wp:
            raise RuntimeError(f"drive_sync refused a verify package ({kind}): rc={rc}")
        made.append({"wp_id": wp, "kind": kind, "lane": label, "tier": batch[0]["tier"],
                     "rows": len(batch), "title": title})
        seq += 1
    return made


def checks_map() -> dict[tuple[str, str], dict]:
    out: dict[tuple[str, str], dict] = collections.defaultdict(dict)
    for r in read_csv(SEEDS / "source_checks.csv"):
        out[(r.get("subject_type", ""), r.get("subject_id", ""))][r.get("fact_group", "")] = r
    return out


def subject_rows() -> list[tuple[str, str, dict]]:
    out = []
    for r in read_csv(SEEDS / "muse_results.csv"):
        out.append(("church", r.get("church_id", ""), r))
    for r in read_csv(SEEDS / "muse_candidates.csv"):
        if not (r.get("duplicate_of_church_id") or "").strip():
            out.append(("candidate", r.get("candidate_id", ""), r))
    return out


def service_pool(index: dict, sent: set[str]) -> list[dict]:
    ck = checks_map()
    rows = []
    for subject_type, sid, r in subject_rows():
        if r.get("status") != "active" or not (r.get("service_times_verbatim") or "").strip():
            continue
        if sid in sent:
            continue
        v = ck[(subject_type, sid)].get("service", {}).get("verdict", "")
        flag = r.get("service_times_unsupported") == "true"
        if not (flag or v in FIXABLE):
            continue
        if r.get("service_source_type") == "fb_page":
            continue
        if v == "robots_blocked" and not flag:
            continue
        rank, name = metro_of(r, index)
        rows.append({"rank": rank, "metro": name, "subject_type": subject_type,
                     "subject_id": sid, "city": r.get("city", ""),
                     "name": r.get("current_name") or r.get("candidate_name") or ""})
    rows.sort(key=lambda x: (x["rank"], x["subject_type"], x["subject_id"]))
    return rows


def worship_pool(index: dict, sent: set[str]) -> list[dict]:
    from datetime import date, timedelta as _td
    today = date.today()
    ck = checks_map()
    rows = []
    for subject_type, sid, r in subject_rows():
        if r.get("status") != "active" or not (r.get("street_address") or "").strip():
            continue
        if r.get("address_is_worship_location") == "yes" or sid in sent:
            continue
        c = ck[(subject_type, sid)]
        fb_fresh = (r.get("fb_last_post_date") or "") >= str(today - _td(days=365))
        if not (c.get("address", {}).get("verdict") == "verified"
                or (r.get("address_source_type") == "fb_page" and fb_fresh)):
            continue
        if not (c.get("phone", {}).get("verdict") == "verified"
                or ((r.get("official_url") or "") and c.get("status", {}).get("verdict") == "verified")
                or fb_fresh):
            continue
        rank, name = metro_of(r, index)
        value = r.get("address_is_worship_location") or ""
        rows.append({"rank": rank, "metro": name, "subject_type": subject_type, "subject_id": sid,
                     "name": r.get("current_name") or r.get("candidate_name") or "",
                     "city": r.get("city", ""), "street_address": r.get("street_address", ""),
                     "current_source_url": r.get("address_source_url", ""), "current_value": value,
                     "reason": ("ready except: worship location not confirmed" if value in ("", "unknown")
                                else "recorded as not the worship location: give the address where they meet")})
    rows.sort(key=lambda x: (x["rank"], x["subject_type"], x["subject_id"]))
    return rows


def build_fact_packages(rows: list[dict], work: Path, kind: str, title: str, note: str,
                        seq: int, size: int = FACT_SIZE) -> list[dict]:
    """Worship-location confirmations: one fact per row, up to `size` rows per package."""
    d = _drive_sync_module()
    made = []
    chunks = [rows[i:i + size] for i in range(0, len(rows), size)]
    for n, chunk in enumerate(chunks, 1):
        wp = d.next_wp_id()
        pkg = d.OUTBOX / wp
        pkg.mkdir(parents=True)
        cols = ["subject_type", "subject_id", "name", "city", "street_address",
                "current_source_url", "current_value", "reason"]
        d.write_csv(pkg / "worship_location_input.csv", cols, chunk)
        part = title + (f" (part {n} of {len(chunks)})" if len(chunks) > 1 else "")
        (pkg / "TASK.md").write_text(W_TASK.format(
            wp_id=wp, title=part, n=len(chunk),
            sha=d.sha256(pkg / "worship_location_input.csv")), encoding="utf-8")
        made.append({"wp_id": wp, "kind": kind, "lane": "national", "tier": kind,
                     "rows": len(chunk), "title": part})
        seq += 1
    return made


def build_service_packages(rows: list[dict], work: Path, seq: int, size: int = FACT_SIZE) -> list[dict]:
    """Service-time re-quotes: one fact per row, up to `size` rows per package."""
    made = []
    chunks = [rows[i:i + size] for i in range(0, len(rows), size)]
    for n, chunk in enumerate(chunks, 1):
        ids = ",".join(r["subject_id"] for r in chunk)
        title = "bulk queue: service times our checker could not confirm"
        part = title + (f" (part {n} of {len(chunks)})" if len(chunks) > 1 else "")
        rc, out = run_drive_sync(["new-service-fixes", "--title", part, "--ids", ids])
        got = _wp_from(out) if rc == 0 else ""
        if not got:
            raise RuntimeError(f"drive_sync refused a service package: rc={rc}")
        made.append({"wp_id": got, "kind": "service", "lane": "national", "tier": "service",
                     "rows": len(chunk), "title": part})
        seq += 1
    return made


def build_recheck(rows: list[dict], work: Path, kind: str, note: str, seq: int,
                  size: int = RECHECK_SIZE) -> list[dict]:
    """Recheck packages built from pre-selected rows (order and dedupe are ours)."""
    d = _drive_sync_module()
    made = []
    for n in range(0, len(rows), size):
        chunk = rows[n:n + size]
        wp = d.next_wp_id()
        pkg = d.OUTBOX / wp
        pkg.mkdir(parents=True)
        if kind == "recheck_fb":
            cols, template = d.FB_RECHECK_INPUT_COLS, d.FB_RECHECK_TASK
        elif kind == "recheck_active":
            cols, template = d.ACTIVITY_INPUT_COLS, d.ACTIVITY_TASK
        else:
            cols, template = d.RECHECK_INPUT_COLS, d.RECHECK_TASK
        d.write_csv(pkg / "recheck_input.csv", cols, chunk)
        part = note
        (pkg / "TASK.md").write_text(
            template.format(wp_id=wp, task=wp.replace("-", ""), title=part, n=len(chunk),
                            sha=d.sha256(pkg / "recheck_input.csv")), encoding="utf-8")
        made.append({"wp_id": wp, "kind": kind, "lane": "candidates", "tier": kind,
                     "rows": len(chunk), "title": part})
        seq += 1
    return made


def build_find(index: dict, work: Path, seq: int) -> list[dict]:
    """One discovery package per metro-state of the #110 seed, about 50 rows per metro."""
    d = _drive_sync_module()
    metros = json.load(open(METRO_SEED, encoding="utf-8"))["metros"]
    made = []
    for m in sorted(metros, key=lambda x: int(x["rank"])):
        total = sum(len(v) for v in m["cities_by_state"].values())
        for state, cities in m["cities_by_state"].items():
            caps = [max(1, round(FIND_CAP * len(cities) / total)) for _ in cities]
            spec = ",".join(f"{c}={n}" for c, n in zip(cities, caps))
            title = f"bulk queue {seq:03d} — find congregations: {m['name']} ({state})"
            rc, out = run_drive_sync(["new-discovery", "--title", title, "--state", state,
                                      "--cities", spec, "--note", FIND_NOTE])
            wp = _wp_from(out) if rc == 0 else ""
            if not wp:
                raise RuntimeError(f"drive_sync refused a discovery package: rc={rc}")
            made.append({"wp_id": wp, "kind": "find", "lane": m["name"], "tier": "find",
                         "rows": 0, "cap": sum(caps), "title": title})
            seq += 1
    return made


W_TASK = """# {wp_id} — confirm worship locations: {title}

**Rules:** `reference/BRIEF_v3.md` (v3.8) applies in full. How to pick up and deliver: `README_FOR_MUSE.md`.

## Why these rows

Each of these {n} subjects is active, has a street address our re-check verified on its cited page, and has a working contact. The only thing keeping it off the visit-ready map is that we don't know whether that address is **where Sunday worship happens** (`current_value` is `unknown` or blank), or it was recorded as **not** the worship place without the place where they meet. An office or mailing address must not be shown as a place to visit.

## What

Answer from the church's own pages (or its denomination's), for each row: is `street_address` the place where Sunday worship happens?

- **Yes:** `address_is_worship_location = yes`, with an excerpt that says so (for example "Join us Sundays at 10am at 123 Main St"), or one that shows the address in a "Visit" / "Location" / "Worship with us" context. A bare footer address is not enough.
- **They worship elsewhere:** `no`, and give the worship address in `worship_street_address` / `worship_city` / `worship_zip`, with its own excerpt. State the street in full.
- **Sources don't settle it:** `unknown`, and say what you checked in `notes`.

## Input

| File | Rows | sha256 |
|---|---:|---|
| `outbox/{wp_id}/worship_location_input.csv` | {n} | `{sha}` |

## Output (in `returns/{wp_id}/`)

`worship_location.csv` (`reference/worship_location_W_TEMPLATE.csv` columns), one row per input `subject_id`; `run_log.md`; `DONE.md` written last.
"""


def publish_all(made: list[dict], work: Path, limit: int = 0) -> list[dict]:
    """Publish in queue order; stop at the first failure (or `limit`) and return the rest."""
    remaining: list[dict] = []
    published = 0
    for i, entry in enumerate(made):
        if limit and published >= limit:
            remaining = made[i:]
            break
        rc, _out = run_drive_sync(["publish", entry["wp_id"]])
        if rc != 0:
            remaining = made[i:]
            break
        published += 1
        if published % 25 == 0:
            print(f"published {published}/{len(made)} packages", flush=True)
    if remaining:
        lines = ["# Bulk queue: packages left to publish", "",
                 "Published in queue order; this list is the remaining order.", ""]
        for e in remaining:
            lines.append(f"python3 muse_handoff/drive_sync.py publish {e['wp_id']}  # {e.get('title', '')}")
        (work / "remaining_publish_commands.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return remaining


# ------------------------------------------------------------------ main

def run(args) -> dict:
    work = Path(args.work_dir)
    work.mkdir(parents=True, exist_ok=True)
    index = load_metro_index(Path(args.metro_seed))
    sent = sent_church_ids()
    i123 = read_i123(args.i123_results)
    sample = read_i123_sample(args.i123_sample)
    osm = read_osm_ids(args.osm_plan)
    churches = read_churches(Path(args.db))

    # candidate pools and dedupe
    d = _drive_sync_module()
    status = load_status()
    queued = queued_subjects(d.OUTBOX, status)
    history = load_history(Path(args.history) if args.history else None)
    seeds = Path(args.seeds)
    ua_rows = [r for r in d.recheck_rows(seeds, None, unverified_active=True)
               if (r.get("candidate_ref") or "") not in queued]
    un_rows = [r for r in d.recheck_rows(seeds, None, False)
               if (r.get("candidate_ref") or "") not in queued]
    un_rows = [r for r in un_rows if r.get("candidate_ref") not in
               {x.get("candidate_ref") for x in ua_rows}]
    cand_meta = {r.get("candidate_id"): r for r in read_csv(seeds / "muse_candidates.csv")}
    notes = load_candidate_notes(seeds)
    fb_recheck_rows = [r for r in un_rows
                       if is_facebook_second_pass(r, cand_meta.get(r["candidate_ref"], {}), notes)]
    fb_candidate_refs = {r["candidate_ref"] for r in fb_recheck_rows}
    un_rows = [r for r in un_rows if r["candidate_ref"] not in fb_candidate_refs]
    excluded_refs, excluded_report = twice_rechecked_without_new(
        un_rows + fb_recheck_rows, status, d.OUTBOX,
        [d.RET, (Path(os.environ["CHURCHMAP_DRIVE"]) / "returns")
         if os.environ.get("CHURCHMAP_DRIVE") else None])
    if excluded_refs:
        un_rows = [r for r in un_rows if r["candidate_ref"] not in excluded_refs]
        fb_recheck_rows = [r for r in fb_recheck_rows
                           if r["candidate_ref"] not in excluded_refs]
    for row in fb_recheck_rows:
        row["previous_notes"] = notes.get(row["candidate_ref"], "")

    def cand_order(rows):
        return sorted(rows, key=lambda r: metro_of(cand_meta.get(r["candidate_ref"], {}), index)[0:1]
                      + (r["candidate_ref"],))

    ua_rows = cand_order(ua_rows)
    un_rows = cand_order(un_rows)
    fb_recheck_rows = cand_order(fb_recheck_rows)
    recheck_used = {str(r["candidate_ref"]) for r in ua_rows + un_rows + fb_recheck_rows}
    service = drop_used_subjects(service_pool(index, sent), set(recheck_used))
    worship = drop_used_subjects(worship_pool(index, sent), set(recheck_used))
    reserved = len(ua_rows) + len(un_rows) + len(fb_recheck_rows) + len(service) + len(worship)

    plan = plan_queue(churches, index, sent, sample, i123, osm, args.target, reserved)
    # apply the dispatch history to the directory rows
    plan["chosen"] = [x for x in plan["chosen"] if not recently_dispatched(x, history, args.recent_days)]
    plan["phases"] = [[x for x in phase if not recently_dispatched(x, history, args.recent_days)]
                      for phase in plan["phases"]]
    fb_items = [x for x in plan["fb"] if not recently_dispatched(x, history, args.recent_days)]
    used = {str(it["church_id"]) for phase in plan["phases"] for it in phase}
    used |= {str(it["church_id"]) for it in fb_items}
    service = drop_used_subjects(service, used)
    worship = drop_used_subjects(worship, used)

    summary = {
        "eligible_top20": plan["counts"]["top20_eligible"],
        "eligible_other": plan["counts"]["other_eligible"],
        "top20_by_tier": plan["counts"]["top20_by_tier"],
        "other_by_tier": plan["counts"]["other_by_tier"],
        "planned_verify_rows": len(plan["chosen"]),
        "planned_verify_by_tier": dict(collections.Counter(x["tier"] for x in plan["chosen"])),
        "planned_fb_rows": len(fb_items),
        "recheck_rows": len(ua_rows) + len(un_rows) + len(fb_recheck_rows),
        "fb_recheck_rows": len(fb_recheck_rows),
        "excluded_twice_rechecked": len(excluded_refs),
        "twice_recheck_report": excluded_report,
        "service_rows": len(service),
        "worship_rows": len(worship),
        "history_window_days": args.recent_days,
        "target": args.target,
        "candidate_duplicates": "excluded upstream (build_seeds CANDIDATE_DUPLICATES)",
        "planned_total_rows": len(plan["chosen"]) + len(fb_items) + len(ua_rows) + len(un_rows)
                              + len(fb_recheck_rows) + len(service) + len(worship),
    }
    if not args.build:
        summary["mode"] = "dry-run"
        return summary

    made: list[dict] = []
    for phase in plan["phases"]:
        made += build_verify(phase, work, "verify", BUILD_NOTE, len(made) + 1)
    made += build_verify(fb_items, work, "verify_fb", FB_NOTE, len(made) + 1,
                         lane_fn=lambda item: "fb")
    made += build_recheck(ua_rows, work, "recheck_active",
                          "bulk queue: re-check active congregations whose dated quote our checker could not verify",
                          len(made) + 1)
    made += build_recheck(un_rows, work, "recheck",
                          "bulk queue: re-check unresolved congregations",
                          len(made) + 1)
    made += build_recheck(fb_recheck_rows, work, "recheck_fb",
                          "Facebook second pass: unresolved congregations with a known Page lead",
                          len(made) + 1)
    if service:
        made += build_service_packages(service, work, len(made) + 1)
    if worship:
        made += build_fact_packages(worship, work, "worship",
                                    "bulk queue: addresses that may be an office", "", len(made) + 1)
    if not args.no_find:
        made += build_find(index, work, len(made) + 1)

    # dispatch history: verify rows carry a reference fingerprint, like the router's
    wp_by_subject = {}
    for entry in made:
        for row in read_csv(d.OUTBOX / entry["wp_id"] / "verify_input.csv"):
            if row.get("church_id"):
                wp_by_subject[row["church_id"]] = entry["wp_id"]
    write_history(plan["chosen"] + fb_items, wp_by_subject, Path(args.history))

    summary["mode"] = "built"
    summary["packages"] = len(made)
    summary["packages_by_kind"] = dict(collections.Counter(e["kind"] for e in made))
    summary["rows_by_kind"] = {k: sum(e["rows"] for e in made if e["kind"] == k)
                               for k in sorted({e["kind"] for e in made})}
    write_private_csv(work / "queue_plan.csv",
                      ["wp_id", "kind", "lane", "tier", "rows", "title"],
                      made)
    if args.publish:
        remaining = publish_all(made, work)
        summary["published"] = len(made) - len(remaining)
        summary["publish_remaining"] = len(remaining)
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=str(DB), help="read-only directory snapshot (holyhub.db)")
    ap.add_argument("--seeds", default=str(SEEDS))
    ap.add_argument("--metro-seed", default=str(METRO_SEED))
    ap.add_argument("--i123-results", default=None, help="private #123 results.jsonl")
    ap.add_argument("--i123-sample", default=None, help="private #123 sample.jsonl")
    ap.add_argument("--osm-plan", default=None, help="private #133 plan.jsonl")
    ap.add_argument("--history", default=str(DEFAULT_HISTORY))
    ap.add_argument("--recent-days", type=int, default=30)
    ap.add_argument("--target", type=int, default=DEFAULT_TARGET, help="rows to queue")
    ap.add_argument("--work-dir", default=str(OUTBOX / "bulk-queue-2026-12-12"))
    ap.add_argument("--no-find", action="store_true", help="skip D12 find (discovery) packages")
    ap.add_argument("--build", action="store_true", help="create local outbox packages")
    ap.add_argument("--publish", action="store_true", help="publish built packages to Drive in order")
    ap.add_argument("--publish-plan", action="store_true",
                    help="publish the packages listed in <work-dir>/queue_plan.csv, in order")
    ap.add_argument("--publish-limit", type=int, default=0, help="stop after this many publishes")
    ap.add_argument("--followup", action="store_true",
                    help="build a web-only follow-up queue from current readiness (near-ready first, then old proof)")
    ap.add_argument("--readiness-csv", default=None,
                    help="optional private readiness CSV snapshot for --followup; default reads the Mac analytics DB")
    ap.add_argument("--returns-dir", action="append", default=None,
                    help="returns directory for --followup notes (repeatable)")
    ap.add_argument("--max-packages", type=int, default=150,
                    help="maximum packages to build in --followup")
    args = ap.parse_args(argv)
    if args.publish_plan:
        work = Path(args.work_dir)
        plan = read_csv(work / "queue_plan.csv")
        if not plan:
            print(f"no queue_plan.csv in {work}", file=sys.stderr)
            return 1
        remaining = publish_all(plan, work, args.publish_limit)
        print(json.dumps({"mode": "publish-plan", "packages": len(plan),
                          "published": len(plan) - len(remaining),
                          "remaining": len(remaining)}, sort_keys=True))
        return 0
    try:
        if args.followup:
            from muse_handoff import web_followup  # noqa: PLC0415
            summary = web_followup.run_followup(args, sys.modules[__name__])
        else:
            summary = run(args)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        print(f"bulk queue failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=1, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
