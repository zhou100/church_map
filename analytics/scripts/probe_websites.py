"""Live-probe official websites whose Muse URL evidence is only name-only/blank.

Proposal 4: a website marked ``url_evidence = 'name_only'`` (or blank) is accepted
only when a live HTTP-200 fetch of the page shows the church's street address, or
its name and city, and no conflicting street address. The probe respects robots.txt,
public-IP and per-host rules through recheck_sources.Fetcher and writes only a
small receipt in analytics/exports/website_probes.csv (no page text or excerpts).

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
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import sys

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
            "expected_city", "verdict", "match", "http_status", "checked_at", "note"]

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


async def run_probes(targets: list[dict]) -> list[dict]:
    urls = sorted({t["official_url"] for t in targets})
    async with httpx.AsyncClient(headers={"User-Agent": rs.USER_AGENT}) as client:
        fetcher = rs.Fetcher(client)
        fetched = dict(zip(urls, await asyncio.gather(*(fetcher.fetch(u) for u in urls))))
    checked_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = []
    for t in targets:
        res = fetched[t["official_url"]]
        row = {**t, "checked_at": checked_at, "http_status": res.get("http_status", ""),
               "verdict": res.get("verdict", "fetch_failed"), "match": "", "note": res.get("note") or ""}
        if res.get("verdict") == "fetched":
            checked = verify_website_text(res["text"], t["expected_name"],
                                          t["expected_street"], t["expected_city"])
            row.update(verdict=checked["verdict"], match=checked["match"], note=checked["note"])
        rows.append(row)
    return rows


def write_probes(rows: list[dict], out_path: Path) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(out_path.name + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=OUT_COLS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, out_path)
    return out_path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--seeds-dir", type=Path, default=SEEDS)
    ap.add_argument("--out", type=Path, default=EXPORTS / "website_probes.csv")
    args = ap.parse_args(argv)
    targets = website_targets(args.seeds_dir)
    rows = asyncio.run(run_probes(targets))
    write_probes(rows, args.out)
    from collections import Counter
    counts = Counter(r["verdict"] for r in rows)
    print(f"{len(rows)} name-only/blank official URLs probed -> {args.out.name}: " +
          ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
