"""Incremental Census geocoding: submit only addresses without a result yet.

Every result is kept in a ledger keyed by (geo_id, street, city, state, zip). A row
whose exact address already has a result reuses it (Census runs, reviews); a new row
or a corrected address is submitted in Census batches of at most 10,000 rows. A
failed batch request or a row-level error is recorded and never aborts the run;
finished batches stay in the ledger. A whole-batch failure (network, HTTP, timeout)
leaves its rows pending for the next cycle and does not count towards the three
row-level attempts. A row that itself fails repeatedly is set aside after three
attempts. A separate high safety cap refuses a runaway pending set.
Never changes addresses or writes a database other than reading the analytics sidecar.

  python analytics/scripts/geocode_incremental.py            # report what is pending
  python analytics/scripts/geocode_incremental.py --fetch    # submit pending rows, write output

Output: geocode_output.csv for the whole input, plus geocode_reconciliation.json
binding it to the input snapshot geocode_input_<sha8>.csv (read by build_seeds.py).
"""
from __future__ import annotations

import argparse
import collections
import csv
import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import time

import urllib.request

from geocode_census import BENCHMARK, BATCH_LIMIT, EXPORTS, FIELDS, classify, fetch, validate_clusters
from geocode_census import INTERCARDINAL, STREET_DIRECTION, complete_street_key, stated_directions
from review_geocodes_census import EVIDENCE, census_table, competing_ranges

from muse_handoff.dataless_io import allow_dataless_materialization

allow_dataless_materialization()

LEDGER = EXPORTS / "geocode_ledger.csv"
DIRECTION_REVIEWS = EXPORTS / "geocode_direction_reviews.json"
TIGER_YEAR = 2026
HISTORY = EXPORTS / "geocode_history"
RECEIPT = EXPORTS / "geocode_reconciliation.json"
OUTPUT = EXPORTS / "geocode_output.csv"
ADDRESS = ("street", "city", "state", "zip")
INPUT_COLS = ["geo_id", "name", "street", "city", "state", "zip",
              "current_lat", "current_lon", "reason", "profile_ready"]
BATCH_ROWS = BATCH_LIMIT
MAX_PENDING_ROWS = 50_000
MAX_BATCH_RETRIES = 3
BATCH_ERROR_SOURCE = "batch_error"
BATCH_ERROR_MATCH_TYPE = "Batch_Error"
ROW_ERROR_MATCH_TYPE = "Row_Error"
LEDGER_COLS = ["geo_id", *ADDRESS, *FIELDS[1:], "source", "retry_count"]
DEFAULT_URL = "postgresql://analytics@localhost:5433/churchmap_analytics"
# docs/plans/geocode_and_publish_plan.md, appendix: every verified address that needs a pin.
INPUT_SQL = """
  select 'candidate:'||n.candidate_id as geo_id, n.candidate_name as name, n.display_street_address as street,
         n.city, n.state, n.display_zip as zip, null::float8 as current_lat, null::float8 as current_lon,
         'new_congregation' as reason, n.profile_ready
    from analytics.mart_new_congregations n
   where n.address_displayable
     and not exists (
         select 1 from analytics.stg_published_candidates p
          where p.candidate_id = n.candidate_id
     )
  union all
  -- A published row is geocoded from its published address, not from a changed
  -- research address: the pin must match the address on the site. If the
  -- published street is blank, fall back to the research address only when it
  -- is displayable. This branch is deliberately independent of
  -- mart_new_congregations so a published candidate there never loses its pin.
  select 'candidate:'||p.candidate_id, coalesce(nullif(btrim(p.published_name), ''), n.candidate_name),
         coalesce(nullif(btrim(p.published_street), ''), n.display_street_address),
         coalesce(nullif(btrim(p.city), ''), n.city),
         coalesce(nullif(btrim(p.state), ''), n.state),
         coalesce(nullif(btrim(p.zip_code), ''), n.display_zip),
         p.latitude, p.longitude, 'published_candidate' as reason, true
    from analytics.stg_published_candidates p
    left join analytics.mart_new_congregations n using (candidate_id)
   where (p.published_street is not null and btrim(p.published_street) <> '')
      or (n.candidate_id is not null and n.address_displayable)
  union all
  select 'church:'||d.church_id, d.display_name, d.display_street_address, d.city, d.state,
         d.display_zip, d.latitude, d.longitude,
         case when r.pin_check = 'off' then 'pin_off' else 'verify_pin' end, d.visit_ready
    from analytics.dim_church d join analytics.int_location_readiness r using (church_id)
   where r.address_displayable and coalesce(r.pin_check, 'unknown') in ('off', 'unknown')
  order by 1
"""


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def key(row: dict) -> tuple:
    return (row["geo_id"], *(row[k] or "" for k in ADDRESS))


def echo(row: dict) -> str:
    return ", ".join(row[k] or "" for k in ADDRESS).rstrip()


def cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "t" if value else "f"
    return str(value)


def export_input() -> Path:
    """Write the current input from dbt as geocode_input_<sha8>.csv; return its path."""
    import psycopg
    with psycopg.connect(os.environ.get("ANALYTICS_DATABASE_URL", DEFAULT_URL)) as con:
        rows = con.execute(INPUT_SQL).fetchall()
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(INPUT_COLS)
    writer.writerows([cell(v) for v in r] for r in rows)
    content = buf.getvalue().encode("utf-8")
    path = EXPORTS / f"geocode_input_{hashlib.sha256(content).hexdigest()[:8]}.csv"
    if not path.exists():
        path.write_bytes(content)
    return path


def bound_input() -> Path | None:
    """The input the current geocode_output.csv was made from (same rule as build_seeds):
    only a receipt naming this exact output binds it. No fallback."""
    digest = None
    if OUTPUT.exists() and RECEIPT.exists():
        receipt = json.loads(RECEIPT.read_text(encoding="utf-8"))
        if receipt.get("output_sha256") == sha256(OUTPUT):
            digest = receipt["input_sha256"]
    return next((p for p in sorted(EXPORTS.glob("geocode_input*.csv")) if digest and sha256(p) == digest), None)


def normalize_ledger(rows: list[dict]) -> list[dict]:
    """Read old ledgers: missing retry_count is zero; old batch-error rows are reset.

    The previous version counted whole-batch failures against the same three
    attempts as row errors. Those rows stay pending indefinitely now, so reset
    their retry counts; row-level errors from that version become Row_Error."""
    out = []
    for row in rows:
        entry = dict(row)
        entry["retry_count"] = str(entry.get("retry_count") or "0")
        if entry.get("match_type") == BATCH_ERROR_MATCH_TYPE:
            if entry.get("source") != BATCH_ERROR_SOURCE:
                entry["match_type"] = ROW_ERROR_MATCH_TYPE
            elif retry_count(entry):
                entry["retry_count"] = "0"
        out.append(entry)
    return out


def retry_count(entry: dict | None) -> int:
    try:
        return int((entry or {}).get("retry_count") or 0)
    except (TypeError, ValueError):
        return 0


def retryable(entry: dict | None) -> bool:
    """A failed row that can be retried next cycle.

    Whole-batch failures never consume the row's three attempts: they stay pending
    until a request succeeds. Only a row-level error is limited to three attempts."""
    if not entry or entry.get("status") != "failed":
        return False
    if entry.get("match_type") == BATCH_ERROR_MATCH_TYPE:
        return True
    return (entry.get("match_type") == ROW_ERROR_MATCH_TYPE
            and retry_count(entry) < MAX_BATCH_RETRIES)


def failure_entry(row: dict, error: str, *, match_type: str, source: str, attempt: int = 0,
                  detail: str = "") -> dict:
    note = " ".join(str(error).split())
    if len(note) > 400:
        note = note[:397] + "..."
    ending = (f" (attempt {attempt}/{MAX_BATCH_RETRIES}"
              + ("; set aside)." if attempt >= MAX_BATCH_RETRIES else ").")
              if attempt else
              " (stays pending for next cycle; batch failure does not count towards row retries).")
    label = detail or ("Census row failed" if match_type == ROW_ERROR_MATCH_TYPE else "Census batch failed")
    entry = {k: "" for k in FIELDS}
    entry.update({
        "geo_id": row["geo_id"], "status": "failed", "match_type": match_type,
        "geocoder": "census", "benchmark": BENCHMARK, "geocoded_at": "",
        "notes": f"{label}: {note}{ending}",
    })
    entry.update({k: row[k] for k in ADDRESS})
    entry.update({"source": source, "retry_count": str(attempt)})
    return entry


def batch_failure_entry(row: dict, error: str) -> dict:
    return failure_entry(row, error, match_type=BATCH_ERROR_MATCH_TYPE,
                         source=BATCH_ERROR_SOURCE, attempt=0)


def row_failure_entry(row: dict, raw_name: str, error: str, attempt: int) -> dict:
    return failure_entry(row, error, match_type=ROW_ERROR_MATCH_TYPE, source=raw_name, attempt=attempt)


def publish(output: list[dict], receipt: dict) -> None:
    """Write output and receipt as one step: both go to temp files first, then replace.
    An interruption between the two replaces leaves a receipt that names another
    output, which build_seeds rejects (no pins) instead of mislabeling them."""
    tmp_out, tmp_receipt = OUTPUT.with_suffix(".csv.tmp"), RECEIPT.with_suffix(".json.tmp")
    write_csv(tmp_out, FIELDS, output)
    receipt = {**receipt, "output_sha256": sha256(tmp_out)}
    tmp_receipt.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_out, OUTPUT)
    os.replace(tmp_receipt, RECEIPT)


def seed_ledger() -> list[dict]:
    """First run: every result in the current output, bound to the address it was made from."""
    source = bound_input()
    if source is None:
        raise SystemExit("geocode_output.csv has no input with its recorded sha256; can't seed the ledger")
    asked = {r["geo_id"]: r for r in read_csv(source)}
    return [{**{k: asked[r["geo_id"]][k] for k in ADDRESS}, **r, "source": f"seed:{source.name}",
             "retry_count": "0"}
            for r in read_csv(OUTPUT) if r["geo_id"] in asked]


def tiger_file(kind: str, state_fips: str, county_fips: str, fetch_allowed: bool) -> Path | None:
    """A county's TIGER/Line address-range ('addr') or feature-name ('featnames') table,
    cached in geocode_review_evidence/ with its URL and sha256 (census_table verifies it).
    The state comes from the Census match, so any county in any state is fetched on demand."""
    raw_state, raw_county = str(state_fips or "").strip(), str(county_fips or "").strip()
    if not (raw_state.isdigit() and raw_county.isdigit()):
        return None
    state_fips, county_fips = raw_state.zfill(2), raw_county.zfill(2)
    path = EVIDENCE / f"tl_{TIGER_YEAR}_{state_fips}{county_fips}_{kind}.zip"
    if not path.exists():
        if not fetch_allowed:
            return None
        url = f"https://www2.census.gov/geo/tiger/TIGER{TIGER_YEAR}/{kind.upper()}/{path.name}"
        request = urllib.request.Request(url, headers={"User-Agent": "ChurchMapCensusReview/1.0"})
        with urllib.request.urlopen(request, timeout=120) as response:
            content = response.read()
        EVIDENCE.mkdir(exist_ok=True)
        path.write_bytes(content)
        path.with_suffix(".metadata.json").write_text(json.dumps(
            {"url": url, "sha256": hashlib.sha256(content).hexdigest(),
             "retrieved_at": dt.datetime.now(dt.timezone.utc).isoformat()}, indent=2) + "\n", encoding="utf-8")
    return path


def county_tables(state_fips: str, county_fips: str, fetch_allowed: bool, cache: dict) -> tuple[dict, list, dict] | None:
    """(TLID -> every name on it, every address range, {file: sha256}) for one county."""
    cache_key = (str(state_fips), str(county_fips))
    if cache_key not in cache:
        addr = tiger_file("addr", state_fips, county_fips, fetch_allowed)
        feat = tiger_file("featnames", state_fips, county_fips, fetch_allowed)
        if not (addr and feat):
            return None
        names: dict[str, list[str]] = {}
        for r in census_table(feat):
            names.setdefault(r["TLID"], []).append(r["FULLNAME"])
        files = {p.name: json.loads(p.with_suffix(".metadata.json").read_text(encoding="utf-8"))["sha256"]
                 for p in (addr, feat)}
        cache[cache_key] = (names, list(census_table(addr)), files)
    return cache[cache_key]


def prove_direction(entry: dict, raw: list[str], tables: tuple) -> tuple[bool, dict]:
    """The direction-only rule (assess_street, first applied in review_geocodes_census):
    Census's ZIP equals the input ZIP, and in the county's complete ranges the matched
    segment is the only one in that ZIP covering this house number for this street name
    in any direction. Then no competing N/S (E/W) segment exists."""
    census_zip = raw[4].rsplit(",", 1)[-1].strip()[:5]
    input_zip = (entry["zip"] or "").strip()[:5]
    zip_match = bool(input_zip) and census_zip == input_zip
    # competing_ranges compares numeric house numbers with TIGER's numeric ranges; a
    # "306A" can't be placed in a range that way, so it stays needs_review.
    house = (complete_street_key(entry["street"]) or ("",))[0]
    numeric = house.isdigit()
    found = competing_ranges(entry["street"], input_zip, *tables[:2]) if zip_match and numeric else []
    tlids = sorted({f["range"]["TLID"] for f in found})
    # Only a direction one side leaves out is settled here. "271 W Edmundson" against
    # "271 E EDMUNDSON" (or "100 N Main St" against "100 MAIN ST S") is two stated
    # directions that disagree: the source or the map is wrong, and a unique segment
    # doesn't say which. That stays a person's call.
    said, census = stated_directions(entry["street"]), stated_directions(raw[4].split(",")[0])
    contradicts = bool(said and census and said != census)
    proven = zip_match and numeric and tlids == [raw[6]] and not contradicts
    return proven, {"county": f"{raw[8]}{raw[9]}", "census_zip": census_zip, "input_zip": input_zip,
                    "house_number": house, "house_number_supported": numeric,
                    "input_direction": sorted(said), "census_direction": sorted(census), "contradicts": contradicts,
                    "matched_tlid": raw[6], "segments_covering_house": tlids,
                    "ranges": [{"TLID": f["range"]["TLID"], "FROMHN": f["range"]["FROMHN"], "TOHN": f["range"]["TOHN"],
                                "ZIP": f["range"]["ZIP"], "names": f["names"]} for f in found]}


def forget_reviews(raw_name: str) -> None:
    """Drop the saved direction reviews of rows from one Census batch."""
    if not DIRECTION_REVIEWS.exists():
        return
    reviews = json.loads(DIRECTION_REVIEWS.read_text(encoding="utf-8"))
    kept = {k: v for k, v in reviews.items() if v.get("raw_file") != raw_name}
    if len(kept) != len(reviews):
        DIRECTION_REVIEWS.write_text(json.dumps(kept, indent=2) + "\n", encoding="utf-8")


def review_directions(rows: list[dict], ledger: list[dict], fetch_allowed: bool) -> list[dict]:
    """Settle direction-only rows of the current input from TIGER ranges; once per exact
    address (recorded in geocode_direction_reviews.json). Returns this run's decisions."""
    reviews = json.loads(DIRECTION_REVIEWS.read_text(encoding="utf-8")) if DIRECTION_REVIEWS.exists() else {}
    index = {key(e): i for i, e in enumerate(ledger)}
    current, decided, cache = {key(r): r for r in rows}, [], {}
    for k, row in current.items():
        entry = ledger[index[k]] if k in index else None
        rk = "|".join(k)
        if not entry or entry["status"] != "needs_review" or "Direction-only difference" not in entry["notes"] \
                or rk in reviews or not entry["source"].endswith("_raw.csv"):
            continue
        raw_path = HISTORY / entry["source"]
        raw = {r[0]: r for r in csv.reader(io.StringIO(raw_path.read_text(encoding="utf-8-sig")))}[row["geo_id"]]
        tables = county_tables(raw[8], raw[9], fetch_allowed, cache)
        if tables is None:
            continue  # no cached ranges and no --fetch: try again on a fetching run
        proven, evidence = prove_direction(entry, raw, tables)
        reviews[rk] = {**evidence, "proven": proven, "evidence_files": tables[2], "raw_file": entry["source"],
                       "reviewed_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
        ranges = "; ".join(f"{r['TLID']} {r['FROMHN']}-{r['TOHN']} ({', '.join(r['names'])})" for r in evidence["ranges"]) or "none"
        if proven:
            meta = json.loads(raw_path.with_name(raw_path.name.replace("_raw.csv", "_meta.json")).read_text(encoding="utf-8"))
            out = classify(row, raw, meta["geocoded_at"], direction_proven=True)
            out["notes"] += (f" Direction proven from Census {TIGER_YEAR} ranges: only TLID {raw[6]} covers the house"
                             f" in ZIP {evidence['input_zip']} ({ranges}).")
        else:
            out = {k2: entry[k2] for k2 in FIELDS}
            why = ("Census ZIP differs from the input ZIP" if evidence["census_zip"] != evidence["input_zip"] else
                   f"house number {evidence['house_number']!r} can't be compared with TIGER's numeric ranges"
                   if not evidence["house_number_supported"] else
                   f"the input says {'/'.join(evidence['input_direction'])} and Census says "
                   f"{'/'.join(evidence['census_direction'])} ({ranges})" if evidence["contradicts"] else
                   f"segments covering the house in ZIP {evidence['input_zip']}: {ranges}")
            out["notes"] = entry["notes"] + f" Census {TIGER_YEAR} range check could not prove the direction: {why}."
        ledger[index[k]] = {**entry, **out}
        decided.append({"geo_id": row["geo_id"], "street": row["street"], "status": out["status"], "notes": out["notes"]})
    if decided:
        DIRECTION_REVIEWS.write_text(json.dumps(reviews, indent=2) + "\n", encoding="utf-8")
        write_ledger(ledger)
    return decided


def write_csv(path: Path, cols: list[str], rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=cols, lineterminator="\n", extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def write_csv_atomic(path: Path, cols: list[str], rows: list[dict]) -> None:
    """Write CSV to a sibling temp file, verify header and row count, then atomically replace."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=cols, lineterminator="\n", extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
            f.flush()
            os.fsync(f.fileno())
        with tmp.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames != cols:
                raise OSError(f"ledger verification failed for {path.name}: unexpected header {reader.fieldnames!r}")
            written_rows = sum(1 for _ in reader)
        if written_rows != len(rows):
            raise OSError(f"ledger verification failed for {path.name}: wrote {written_rows} rows, expected {len(rows)}")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def write_ledger(rows: list[dict], path: Path | None = None) -> None:
    write_csv_atomic(path or LEDGER, LEDGER_COLS, rows)


def _next_history_paths(stamp: str, suffix: str) -> tuple[Path, Path]:
    """Return non-colliding raw/meta paths in HISTORY so same-second reruns keep archives intact."""
    attempt = 0
    while True:
        extra = "" if attempt == 0 else f"_r{attempt + 1}"
        raw_path = HISTORY / f"census_{stamp}{suffix}{extra}_raw.csv"
        meta_path = HISTORY / f"census_{stamp}{suffix}{extra}_meta.json"
        if not raw_path.exists() and not meta_path.exists():
            return raw_path, meta_path
        attempt += 1


def _recover_archived_responses(
    pending: list[dict], digest: str, known: dict[tuple, dict]
) -> tuple[list[tuple[dict, dict, str, dict]], list[dict]]:
    """Match pending rows against verified archived Census responses for the exact input digest.

    Returns (recovered_items, remaining_pending) where each item is
    (row, entry, raw_file_name, meta). Only archives whose input_sha256,
    raw_sha256, benchmark, and echoed address all match are reused.
    """
    if not HISTORY.is_dir():
        return [], list(pending)
    remaining = list(pending)
    recovered: list[tuple[dict, dict, str, dict]] = []
    for meta_path in sorted(HISTORY.glob("census_*_meta.json"), reverse=True):
        if not remaining:
            break
        raw_path = meta_path.with_name(meta_path.name.replace("_meta.json", "_raw.csv"))
        if not raw_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(meta, dict):
            continue
        if meta.get("input_sha256") != digest:
            continue
        if not meta.get("geocoded_at") or not meta.get("raw_sha256"):
            continue
        if meta.get("benchmark") and meta.get("benchmark") != BENCHMARK:
            continue
        try:
            if sha256(raw_path) != meta["raw_sha256"]:
                continue
            raw = {
                r[0]: r
                for r in csv.reader(io.StringIO(raw_path.read_text(encoding="utf-8-sig")))
                if r
            }
        except (OSError, UnicodeDecodeError, csv.Error):
            continue
        still_pending: list[dict] = []
        for row in remaining:
            gid = row["geo_id"]
            previous = known.get(key(row))
            if (
                gid not in raw
                or len(raw[gid]) < 2
                or raw[gid][1].rstrip() != echo(row)
                or (previous and previous.get("source") == raw_path.name)
            ):
                still_pending.append(row)
                continue
            try:
                out = classify(row, raw[gid], meta["geocoded_at"])
            except Exception:
                still_pending.append(row)
                continue
            entry = {**{k: row[k] for k in ADDRESS}, **out, "source": raw_path.name, "retry_count": "0"}
            recovered.append((row, entry, raw_path.name, meta))
        remaining = still_pending
    return recovered, remaining


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--fetch", action="store_true", help="submit pending addresses to Census")
    ap.add_argument("--input", type=Path, help="use this input file instead of exporting from dbt")
    ap.add_argument("--reclassify", metavar="RAW", help="re-apply classify() to the ledger rows from this "
                    "saved batch in geocode_history/ (after a rule change; nothing is resubmitted)")
    args = ap.parse_args()
    started = time.monotonic()

    input_path = args.input or export_input()
    digest = sha256(input_path)
    rows = read_csv(input_path)
    ids = [r["geo_id"] for r in rows]
    assert len(ids) == len(set(ids)), "Duplicate input IDs"
    ledger = normalize_ledger(read_csv(LEDGER) if LEDGER.exists() else seed_ledger())
    if args.reclassify:
        raw_path = HISTORY / args.reclassify
        meta = json.loads(raw_path.with_name(raw_path.name.replace("_raw.csv", "_meta.json")).read_text(encoding="utf-8"))
        assert sha256(raw_path) == meta["raw_sha256"]
        raw = {r[0]: r for r in csv.reader(io.StringIO(raw_path.read_text(encoding="utf-8-sig")))}
        current = {r["geo_id"]: r for r in rows}
        for i, entry in enumerate(ledger):
            if entry["source"] == raw_path.name:
                assert raw[entry["geo_id"]][1].rstrip() == echo(entry)
                ask = {**entry, "current_lat": "", "current_lon": ""}
                if entry["geo_id"] in current and key(current[entry["geo_id"]]) == key(entry):
                    ask.update({k: current[entry["geo_id"]][k] for k in ("current_lat", "current_lon")})
                ledger[i] = {**entry, **classify(ask, raw[entry["geo_id"]], meta["geocoded_at"])}
        try:
            write_ledger(ledger)
        except OSError as exc:
            print(f"geocode: failed to persist ledger {LEDGER}: {exc}", file=sys.stderr)
            return 1
        # classify() ran without direction_proven, so this batch's direction proofs no
        # longer show in the ledger: forget their reviews and let review_directions redo them.
        forget_reviews(raw_path.name)
    known = {key(r): r for r in ledger}
    index_by_key = {key(r): i for i, r in enumerate(ledger)}

    def upsert(entry: dict) -> None:
        k = key(entry)
        if k in index_by_key:
            ledger[index_by_key[k]] = entry
        else:
            index_by_key[k] = len(ledger)
            ledger.append(entry)
        known[k] = entry

    # A row without a city cannot be placed reliably; set that row aside alone
    # with a row-level failure instead of submitting it or failing its batch.
    set_aside = [row for row in rows if not str(row.get("city") or "").strip()]
    set_aside_ids = {row["geo_id"] for row in set_aside}
    pending = []
    for row in rows:
        if row["geo_id"] in set_aside_ids:
            continue
        entry = known.get(key(row))
        if entry is None or retryable(entry):
            pending.append(row)
    print(f"{input_path.name}: {len(rows)} rows, {len(rows) - len(pending)} with a result, {len(pending)} pending")
    max_pending = int(os.environ.get("CHURCHMAP_GEOCODE_MAX_PENDING") or MAX_PENDING_ROWS)
    if len(pending) > max_pending:
        raise SystemExit(
            f"geocode: {len(pending)} pending rows exceeds the safety cap of {max_pending}; "
            "refusing to submit. Check the input export before raising CHURCHMAP_GEOCODE_MAX_PENDING.")
    if pending and not args.fetch:
        print("run with --fetch to submit them to Census")
        return 1

    batch = None
    batches = []
    new_ids = set()
    failed_batch_ids = set()
    failed_batches = 0
    failed_rows = 0
    if set_aside:
        changed = False
        for row in set_aside:
            previous = known.get(key(row))
            if previous and previous.get("status") == "ok":
                continue
            # Record a missing-city failure once. Later runs reuse the same
            # set-aside entry instead of writing/counting/listing it as new again.
            if (previous and previous.get("status") == "failed"
                    and previous.get("source") == "missing_city"):
                continue
            entry = row_failure_entry(row, "missing_city",
                                      "Missing city; set aside without Census submission",
                                      MAX_BATCH_RETRIES)
            entry["source"] = "missing_city"
            upsert(entry)
            new_ids.add(row["geo_id"])
            failed_rows += 1
            changed = True
        if changed and (args.fetch or not LEDGER.exists()):
            try:
                write_ledger(ledger)
            except OSError as exc:
                print(f"geocode: failed to persist ledger {LEDGER} after missing-city set-aside: {exc}", file=sys.stderr)
                return 1
    retry_rows = sum(1 for row in pending if key(row) in known)
    if pending:
        HISTORY.mkdir(exist_ok=True)
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")

        recovered, remaining = _recover_archived_responses(pending, digest, known)
        if recovered:
            by_archive: dict[str, dict] = {}
            for row, entry, raw_name, meta in recovered:
                upsert(entry)
                new_ids.add(row["geo_id"])
                group = by_archive.setdefault(raw_name, {"metadata": meta, "ids": []})
                group["ids"].append(row["geo_id"])
            try:
                write_ledger(ledger)
            except OSError as exc:
                print(f"geocode: failed to persist ledger {LEDGER} after archive recovery: {exc}", file=sys.stderr)
                return 1
            for raw_name, group in by_archive.items():
                batches.append({
                    "number": len(batches) + 1, "status": "ok", "recovered": True,
                    "rows": len(group["ids"]), "raw_file": raw_name,
                    "metadata": group["metadata"], "ids": sorted(group["ids"]),
                    "failed_rows": 0,
                })

        chunks = [remaining[i:i + BATCH_ROWS] for i in range(0, len(remaining), BATCH_ROWS)]
        for number, chunk in enumerate(chunks, 1):
            suffix = "" if len(chunks) == 1 else f"_b{number:02d}"
            raw_path, meta_path = _next_history_paths(stamp, suffix)
            fetch_error = None
            meta = None
            raw = None
            try:
                fetch(chunk, digest, raw_path=raw_path, metadata_path=meta_path)
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                raw = {r[0]: r for r in csv.reader(io.StringIO(raw_path.read_text(encoding="utf-8-sig")))}
            except Exception as exc:
                fetch_error = f"{type(exc).__name__}: {exc}"

            if fetch_error is None:
                batch_failed_rows = 0
                for row in chunk:
                    try:
                        assert raw[row["geo_id"]][1].rstrip() == echo(row), \
                            f"Census echoed a different address: {row['geo_id']}"
                        out = classify(row, raw[row["geo_id"]], meta["geocoded_at"])
                        entry = {**{k: row[k] for k in ADDRESS}, **out, "source": raw_path.name,
                                 "retry_count": "0"}
                    except Exception as exc:
                        previous = known.get(key(row))
                        attempt = min(retry_count(previous) + 1, MAX_BATCH_RETRIES)
                        entry = row_failure_entry(row, raw_path.name, f"{type(exc).__name__}: {exc}", attempt)
                        failed_rows += 1
                        batch_failed_rows += 1
                    upsert(entry)
                    new_ids.add(row["geo_id"])
                try:
                    write_ledger(ledger)  # keep each finished batch before the next can fail
                except OSError as exc:
                    print(f"geocode: failed to persist ledger {LEDGER} after batch {number}: {exc}", file=sys.stderr)
                    return 1
                batches.append({"number": len(batches) + 1, "status": "ok", "rows": len(chunk),
                                "raw_file": raw_path.name, "metadata": meta,
                                "ids": sorted(r["geo_id"] for r in chunk),
                                "failed_rows": batch_failed_rows})
            else:
                failed_batches += 1
                ids = []
                for row in chunk:
                    previous = known.get(key(row))
                    if previous and previous.get("match_type") == ROW_ERROR_MATCH_TYPE and retryable(previous):
                        entry = previous
                    else:
                        entry = batch_failure_entry(row, fetch_error)
                    upsert(entry)
                    failed_rows += 1
                    ids.append(row["geo_id"])
                    failed_batch_ids.add(row["geo_id"])
                try:
                    write_ledger(ledger)
                except OSError as exc:
                    print(f"geocode: failed to persist ledger {LEDGER} after failed batch {number}: {exc}", file=sys.stderr)
                    return 1
                batches.append({"number": len(batches) + 1, "status": "failed", "rows": len(chunk),
                                "error": " ".join(fetch_error.split())[:400], "ids": sorted(ids)})
        successful = [b for b in batches if b["status"] == "ok"]
        if len(batches) == 1 and successful:
            b = successful[0]
            batch = {"raw_file": b["raw_file"], "metadata": b["metadata"], "ids": b["ids"]}
    elif not LEDGER.exists():
        try:
            write_ledger(ledger)
        except OSError as exc:
            print(f"geocode: failed to persist ledger {LEDGER}: {exc}", file=sys.stderr)
            return 1
    try:
        directions = review_directions(rows, ledger, args.fetch)
    except OSError as exc:
        print(f"geocode: failed to persist direction reviews or ledger {LEDGER}: {exc}", file=sys.stderr)
        return 1
    known = {key(r): r for r in ledger}

    output = [{k: known[key(r)][k] for k in FIELDS} for r in rows]
    shared = validate_clusters(output, {r["geo_id"]: r for r in rows})
    assert all(bool(o["latitude"]) == (o["status"] == "ok") for o in output)
    assert sha256(input_path) == digest
    publish(output, {"input_sha256": digest, "input_file": input_path.name, "rows": len(rows),
                     "ledger_sha256": sha256(LEDGER),
                     "new_request_ids": sorted(r["geo_id"] for r in pending),
                     "batch": batch, "batches": batches, "failed_batches": failed_batches,
                     "sources": dict(collections.Counter(known[key(r)]["source"] for r in rows))})

    by_id = {r["geo_id"]: r for r in rows}
    counts = collections.Counter(o["status"] for o in output)
    new = [o for o in output if o["geo_id"] in new_ids]
    if batches:
        if len(batches) == 1 and batch:
            detail = (f" (`{batch['raw_file']}`, HTTP {batch['metadata']['http_status']}, "
                      f"{batch['metadata']['request_seconds']} s).")
        else:
            detail = (f" ({len(batches)} Census batches: {len(batches) - failed_batches} ok, "
                      f"{failed_batches} failed; {failed_rows} failed rows recorded; "
                      "failed batch rows stay pending for the next cycle).")
        batch_line = (f"- Reused from the ledger: {len(rows) - len(new) - len(failed_batch_ids)}. "
                      f"New Census results: {len(new)} rows{detail}")
    else:
        batch_line = f"- Reused from the ledger: {len(rows)}. No new Census batch."
    log = [f"# Census geocoding: incremental run over a {len(rows)}-row input", "",
           f"- Input `{input_path.name}`, SHA-256 `{digest}`. Addresses are submitted unchanged.",
           f"- Status: {dict(sorted(counts.items()))}. Same-address shared pins: {len(shared)}.",
           batch_line,
           f"- Command: {time.monotonic() - started:.2f} s. Census only; no database writes or address edits.",
           "", "## New results", "", "| ID | Status | Census matched address | Note |", "|---|---|---|---|"]
    log += [f"| {o['geo_id']} | {o['status']} | {o['matched_address']} | {o['notes']} |" for o in new]
    log += ["", "## Direction-only rows settled from Census ranges", "", "| ID | Input street | Status | Note |", "|---|---|---|---|"]
    log += [f"| {d['geo_id']} | {d['street']} | {d['status']} | {d['notes']} |" for d in directions]
    log += ["", "## Existing pins moved over 150 m", "", "| ID | Reason | Distance (m) |", "|---|---|---:|"]
    log += [f"| {o['geo_id']} | {by_id[o['geo_id']]['reason']} | {o['distance_from_current_pin_m']} |"
            for o in output if o["distance_from_current_pin_m"] and float(o["distance_from_current_pin_m"]) > 150]
    log += ["", "## Unresolved", "", "| ID | Status | Note |", "|---|---|---|"]
    log += [f"| {o['geo_id']} | {o['status']} | {o['notes']} |" for o in output if o["status"] != "ok"]
    log += ["", "Offline reproduction: `python analytics/scripts/geocode_incremental.py --input "
            f"analytics/exports/{input_path.name}` rebuilds this output from the ledger.", ""]
    (EXPORTS / "geocode_run_log.md").write_text("\n".join(log), encoding="utf-8")
    print(json.dumps({"rows": len(rows), "status": dict(counts), "new_requests": len(pending),
                      "failed_batches": failed_batches, "failed_rows": failed_rows,
                      "retry_rows": retry_rows,
                      "directions_reviewed": len(directions),
                      "directions_proven": sum(d["status"] == "ok" for d in directions)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
