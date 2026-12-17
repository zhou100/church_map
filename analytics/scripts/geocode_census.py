"""Census-only, local-file geocoding. Never changes addresses or writes a database.

Run --fetch to submit the original street/city/state/ZIP fields once; subsequent
runs rebuild and validate the output from the saved Census response offline. The
state boundary file is cached on first use (fetched on demand), like the county
TIGER files the direction review uses.
"""
from __future__ import annotations

import argparse
import collections
import csv
import datetime as dt
import hashlib
import io
import json
import math
from pathlib import Path
import re
import sys
import time
import unicodedata
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from muse_handoff.validate_returns import (
    STREET_DIRECTION, STREET_SUFFIX, UNIT_WORDS, street_tokens,
)
from state_boundaries import STATE_FIPS, BoundaryError, default_boundaries, state_code
EXPORTS = ROOT / "analytics" / "exports"
INPUT = EXPORTS / "geocode_input.csv"
RAW = EXPORTS / "geocode_census_raw.csv"
META = EXPORTS / "geocode_census_metadata.json"
BENCHMARK = "Public_AR_Current"
VINTAGE = "Current_Current"
URL = "https://geocoding.geo.census.gov/geocoder/geographies/addressbatch"
BATCH_LIMIT = 10_000
PAYLOAD_LIMIT_BYTES = 5_000_000
FIELDS = ["geo_id", "status", "latitude", "longitude", "match_type",
          "matched_address", "tiger_line_id", "side", "distance_from_current_pin_m",
          "geocoder", "benchmark", "geocoded_at", "notes"]
SANTA_CLARA = {"Campbell", "Cupertino", "Los Altos", "Los Altos Hills",
               "Los Gatos", "Milpitas", "Mountain View", "Palo Alto",
               "San Jose", "Santa Clara", "Stanford", "Sunnyvale"}
ALAMEDA = {"Fremont", "Newark", "Oakland", "Union City"}
SAN_MATEO = {"Burlingame", "Colma", "Daly City", "East Palo Alto", "Foster City",
             "Half Moon Bay", "Menlo Park", "Millbrae", "Pacifica", "Pescadero",
             "Portola Valley", "Redwood City", "San Bruno", "San Carlos",
             "San Mateo", "South San Francisco", "Woodside"}
def utcnow():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


_SIMPLE_ORDINALS = {
    "first": "1", "second": "2", "third": "3", "fourth": "4", "fifth": "5",
    "sixth": "6", "seventh": "7", "eighth": "8", "ninth": "9", "tenth": "10",
    "eleventh": "11", "twelfth": "12", "thirteenth": "13", "fourteenth": "14",
    "fifteenth": "15", "sixteenth": "16", "seventeenth": "17", "eighteenth": "18",
    "nineteenth": "19", "twentieth": "20", "thirtieth": "30", "fortieth": "40",
    "fiftieth": "50", "sixtieth": "60", "seventieth": "70", "eightieth": "80",
    "ninetieth": "90",
}
_TENS_WORDS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
               "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
_ORDINAL_UNITS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
                  "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9}
_SIMPLE_ORDINAL_RE = re.compile(r"\b(" + "|".join(sorted(_SIMPLE_ORDINALS, key=len, reverse=True)) + r")\b")
_COMPOUND_ORDINAL_RE = re.compile(
    r"\b(twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)[\s-]+"
    r"(first|second|third|fourth|fifth|sixth|seventh|eighth|ninth)\b"
)
# Census and USPS abbreviate these street-name words. Mapping both the full word
# and its abbreviation to the same token keeps existing matches (e.g. "El Camino
# Real" is printed in full by Census) working while accepting the abbreviations.
_GEOCODE_TOKENS = {
    "so": "s",  # "900 So. Dora St"
    "camino": "cam", "cam": "cam",
    "calle": "cll", "cll": "cll",
    "avenida": "ave", "avda": "ave", "av": "ave",
    "paseo": "pso", "pso": "pso",
    "vista": "vis", "vis": "vis",
    "callejon": "cjon", "cjon": "cjon",
    "northeast": "ne", "northwest": "nw", "southeast": "se", "southwest": "sw",
}


def _prepare_geocode_text(value: str) -> str:
    """Normalize address text for comparison only (the submitted address is verbatim)."""
    text = unicodedata.normalize("NFKD", value or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower()
    text = text.replace("'", "").replace("\u2019", "")
    # "1209-B Main St" and "100A Main St" keep the unit letter on the house
    # token for direction proof, while matching treats the letter as a unit.
    text = re.sub(r"^\s*(\d+)\s*-\s*([a-z])(?=\s|$)", r"\1\2", text)
    # Grid street names: Census "Q-15" equals "Q15".
    text = re.sub(r"\b([a-z])-\s*(\d+)\b", r"\1\2", text)
    # Spelled-out ordinals: "Second St" = "2nd St" = Census "2ND ST".
    text = _COMPOUND_ORDINAL_RE.sub(
        lambda m: str(_TENS_WORDS[m.group(1)] + _ORDINAL_UNITS[m.group(2)]), text
    )
    return _SIMPLE_ORDINAL_RE.sub(lambda m: _SIMPLE_ORDINALS[m.group(1)], text)


def _geocode_tokens(text: str) -> list[str]:
    toks = street_tokens(_prepare_geocode_text(text))
    out: list[str] = []
    for raw in toks:
        tok = _GEOCODE_TOKENS.get(raw, raw)
        # "State Highway 41" / "US Hwy 67" are printed by Census as "HWY 41"/"US HWY 67";
        # "State Rte 134" is the same state road type for matching.
        if out and out[-1] == "state" and tok in ("hwy", "rte", "route"):
            out[-1] = "hwy"
            continue
        if out and out[-1] == "us" and tok == "hwy":
            out[-1] = "hwy"
            continue
        out.append(tok)
    return out


def _house_base(token: str) -> str:
    m = re.fullmatch(r"(\d+)[a-z]?", token or "")
    return m.group(1) if m else token


def street_key(value):
    # Comparison only: original address is submitted verbatim. Suites/buildings
    # are not part of a TIGER street segment. Only the shared punctuation/type/
    # direction/ordinal normalizations above apply; no fuzzy name corrections.
    value = re.split(r",|\b(?:SUITE|STE|BLDG|BUILDING|APT|UNIT)\b|#|\(",
                     value, maxsplit=1, flags=re.I)[0]
    tokens = _geocode_tokens(value)
    if tokens and re.fullmatch(r"\d+[a-z]?", tokens[0]):
        tokens[0] = _house_base(tokens[0])
    return tuple(tokens)


CA_COUNTIES = {}
for _city in SANTA_CLARA:
    CA_COUNTIES[_city] = "085"
for _city in ALAMEDA:
    CA_COUNTIES[_city] = "001"
for _city in SAN_MATEO:
    CA_COUNTIES[_city] = "081"
CA_COUNTIES["San Francisco"] = "075"


def county_for(city, state="CA"):
    """The county FIPS we hold for a city, only where an expected county is known."""
    if str(state or "").upper() != "CA":
        return None
    return CA_COUNTIES.get(city)


def expected_county(state, city):
    """(state FIPS, county FIPS) we can check, or None when we hold no expectation."""
    if state is None:
        return None
    county = county_for(city, state)
    return (STATE_FIPS[state], county) if county is not None else None


# Intercardinal directions as street_tokens leaves them ("SW", "Southwest", "N.E." -> "ne").
INTERCARDINAL = {"ne": "NE", "nw": "NW", "se": "SE", "sw": "SW",
                 "northeast": "NE", "northwest": "NW", "southeast": "SE", "southwest": "SW"}
ALL_DIRECTIONS = set(STREET_DIRECTION.values()) | set(INTERCARDINAL)
STREET_SUFFIXES = set(STREET_SUFFIX.values())
GEO_UNIT_WORDS = set(UNIT_WORDS) | {"suites", "units", "apts", "rooms", "floors", "bldgs", "buildings"}


def stated_directions(street: str) -> set[str]:
    """Every direction the street states, before the name ("N Main St") or after the
    suffix ("Main St S"), up to a unit word, intercardinals included ("Main St SW",
    "North East Main St" = NE). street_key stops at the suffix, so it can't see a
    post-direction."""
    cardinal = set(STREET_DIRECTION.values())
    parts = street.split(",")
    street_line = parts[0]
    for part in parts[1:]:
        extra = _geocode_tokens(part)
        if extra and all(tok in ALL_DIRECTIONS for tok in extra):
            street_line += " " + part  # "220 2nd Street, SW"
        else:
            break  # suite/city text after a comma is not a direction
    toks, out, i = _geocode_tokens(street_line)[1:], set(), 0
    while i < len(toks) and toks[i] not in GEO_UNIT_WORDS:
        tok, nxt = toks[i], toks[i + 1] if i + 1 < len(toks) else ""
        if tok in INTERCARDINAL:
            out.add(INTERCARDINAL[tok])
        elif tok in ("n", "s") and nxt in ("e", "w"):  # "North East" tokenizes as n, e
            out.add((tok + nxt).upper())
            i += 1
        elif tok in cardinal:
            out.add(tok.upper())
        i += 1
    return out


def complete_street_key(street: str) -> tuple[str, tuple[str, ...]] | None:
    """(house number, normalized street-name tokens up to the suffix).

    Shared by the address matcher and the direction-proof house-number lookup. A
    suffix word only ends the name when it is followed solely by a direction/unit
    (e.g. "Main St S"); a thoroughfare word used as a prefix ("Avenue Stanford",
    "W Ave Stanford") or a middle word stays part of the name.
    """
    toks = _geocode_tokens(street.split(",")[0])
    if not toks or not re.fullmatch(r"\d+[a-z]?", toks[0]) or len(toks) < 2:
        return None
    rest = []
    for tok in toks[1:]:
        if tok in GEO_UNIT_WORDS:
            break
        rest.append(tok)
    if not rest:
        return None
    end = len(rest)
    non_direction_before = 0
    for i, tok in enumerate(rest):
        if tok in STREET_SUFFIXES:
            # A thoroughfare word as the first name word followed by more of the
            # name ("Avenue Stanford", "W Ave Stanford") is a prefix, not the suffix.
            if non_direction_before == 0 and any(t not in ALL_DIRECTIONS for t in rest[i + 1:]):
                non_direction_before += 1
                continue
            end = i + 1
            break
        if tok not in ALL_DIRECTIONS:
            non_direction_before += 1
    name = tuple(rest[:end])
    return (toks[0], name) if name else None


def _supports_street(page_street: str, target_street: str) -> bool:
    """True if page_street states target_street's house number and full street name.

    The target's suffix may be omitted in the page ("107 San Pedro, Colma") as
    long as no other suffix stands in its place.
    """
    key = complete_street_key(target_street)
    if not key:
        return False
    number, name = key
    toks = _geocode_tokens(page_street)
    seqs = [[_house_base(number), *name]]
    if len(name) > 1 and name[-1] in STREET_SUFFIXES:
        seqs.append([_house_base(number), *name[:-1]])
    for seq in seqs:
        n = len(seq)
        for i in range(len(toks) - n + 1):
            if _house_base(toks[i]) == seq[0] and toks[i + 1:i + n] == seq[1:]:
                nxt = toks[i + n] if i + n < len(toks) else ""
                full = len(seq) == len(name) + 1
                if full or not nxt or nxt in ALL_DIRECTIONS or nxt in GEO_UNIT_WORDS:
                    return True
    return False


def strip_directions(key):
    """Remove cardinal and intercardinal direction tokens from a street_key tuple.

    Returns None if no non-suffix street-name token remains (e.g. "100 West St"),
    so direction-named streets ("West St" vs "East St") are never treated as a
    direction-only difference.
    """
    if not key:
        return None
    base = tuple(t for t in key[1] if t not in ALL_DIRECTIONS)
    if not any(t not in STREET_SUFFIXES for t in base):
        return None
    return (key[0], base)


def _same_street_key(a, b) -> bool:
    return bool(a and b and _house_base(a[0]) == _house_base(b[0]) and a[1] == b[1])


def assess_street(matched_address, input_street, direction_proven=False):
    """The shared complete-address rule, with an explicit direction-only gate.

    direction_proven must mean matching ZIP and a complete Census range/name
    check found no competing segment for this house number. Callers must retain
    that evidence; merely getting one geocoder candidate is insufficient.
    """
    matched_street = matched_address.split(",")[0]
    said = stated_directions(input_street)
    census = stated_directions(matched_street)
    if _supports_street(matched_street, input_street):
        # street_key stops at the street suffix, so post-directions (NW, SE, N, S
        # after Ave/St/Blvd) must be compared explicitly here.
        if said == census:
            return "ok", "Shared excerpt_supports_street complete-address rule passes."
        # Opposite stated directions are never settled by a range proof: the
        # source and the map disagree about which side of the street it is on.
        if said and census and said != census:
            return "needs_review", (
                f"Direction contradiction ({'/'.join(sorted(said))} vs "
                f"{'/'.join(sorted(census))}); manual review required."
            )
        if direction_proven:
            return "ok", "Direction-only difference: house/name/suffix and ZIP agree; complete Census ZIP/range check establishes no competing directional segment."
        return "needs_review", "Direction-only difference; required same-ZIP/no-competing-segment proof is missing."
    original = complete_street_key(input_street)
    matched = complete_street_key(matched_street)
    stripped_orig = strip_directions(original)
    stripped_matched = strip_directions(matched)
    if _same_street_key(stripped_orig, stripped_matched):
        if said and census and said != census:
            return "needs_review", (
                f"Direction contradiction ({'/'.join(sorted(said))} vs "
                f"{'/'.join(sorted(census))}); manual review required."
            )
        if direction_proven:
            return "ok", "Direction-only difference: house/name/suffix and ZIP agree; complete Census ZIP/range check establishes no competing N/S segment."
        return "needs_review", "Direction-only difference; required same-ZIP/no-competing-segment proof is missing."
    return "failed", "Different house number, street name or suffix; rejected by the shared complete-address rule."


def distance_m(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 6371008.8 * 2 * math.asin(min(1, math.sqrt(a)))


def fetch(rows, digest, raw_path=None, metadata_path=None):
    payload = io.StringIO(newline="")
    writer = csv.writer(payload, lineterminator="\n")
    for row in rows:
        writer.writerow([row[k] for k in ("geo_id", "street", "city", "state", "zip")])
    batch = payload.getvalue().encode("utf-8")
    assert len(rows) <= BATCH_LIMIT and len(batch) < PAYLOAD_LIMIT_BYTES
    boundary = "ChurchMap" + uuid.uuid4().hex
    body = b""
    for key, value in (("benchmark", BENCHMARK), ("vintage", VINTAGE)):
        body += (f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n').encode()
    body += (f'--{boundary}\r\nContent-Disposition: form-data; name="addressFile"; filename="addresses.csv"\r\nContent-Type: text/csv\r\n\r\n').encode() + batch
    body += f"\r\n--{boundary}--\r\n".encode()
    request = urllib.request.Request(URL, data=body, headers={
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "User-Agent": "ChurchMapCensusGeocoding/1.0"})
    started_at, start = utcnow(), time.monotonic()
    with urllib.request.urlopen(request, timeout=240) as response:
        content = response.read()
        http_status = response.status
    decoded = content.decode("utf-8-sig")
    result = list(csv.reader(io.StringIO(decoded)))
    if len(result) != len(rows) or {r[0] for r in result} != {r["geo_id"] for r in rows}:
        raise ValueError("Census response does not contain precisely the input IDs")
    (raw_path or RAW).write_bytes(content)
    (metadata_path or META).write_text(json.dumps({"input_sha256": digest, "request_started_at": started_at,
        "geocoded_at": utcnow(), "request_seconds": round(time.monotonic()-start, 2),
        "endpoint": URL, "benchmark": BENCHMARK, "vintage": VINTAGE,
        "http_status": http_status, "rows_submitted": len(rows),
        "raw_sha256": hashlib.sha256(content).hexdigest()}, indent=2)+"\n", encoding="utf-8")


def classify(row, raw, timestamp, direction_proven=False, boundaries=None):
    """Accept a Census street-segment pin under the same rules in every state.

    direction_proven: see assess_street; set only from complete Census range evidence.
    boundaries: a StateBoundaries-like object used for the stated-state check; the
    default loads the cached Census boundary file and fetches it on demand.
    """
    out = dict.fromkeys(FIELDS, "")
    out.update(geo_id=row["geo_id"], geocoder="census", benchmark=BENCHMARK,
               geocoded_at=timestamp, status="failed")
    indicator, match = raw[2], raw[3] if len(raw) > 3 else ""
    out["match_type"] = match if match else indicator
    if indicator == "Tie":
        out.update(status="needs_review", match_type="Tie", notes="Census returned a tie; no candidate selected.")
        return out
    if indicator != "Match":
        out.update(match_type="No_Match", notes="Census returned no street-level match for the unchanged input address.")
        return out
    if len(raw) < 12:
        raise ValueError(f"Missing Census geography columns: {raw}")
    out.update(matched_address=raw[4], tiger_line_id=raw[6], side=raw[7])
    lon, lat = map(float, raw[5].split(","))
    problems = []
    if match not in ("Exact", "Non_Exact"):
        problems.append(f"Unrecognized Census match type {match!r}")
    street_status, street_note = assess_street(raw[4], row["street"], direction_proven)
    if street_status == "failed":
        out.update(status="failed", notes=street_note)
        return out
    if street_status == "needs_review":
        problems.append(street_note)
    if not raw[6] or raw[7] not in ("L", "R"):
        problems.append("Missing street-segment TIGER line ID or side; centroid/unknown precision rejected")
    if not (-15 <= lat <= 72 and (-180 <= lon <= -64 or 144 <= lon <= 180) and (lat, lon) != (0, 0)):
        problems.append("Outside repository US envelope")
    state = state_code(row.get("state"))
    state_fips = STATE_FIPS.get(state) if state else None
    if state is None:
        problems.append(f"Input state {row.get('state')!r} is missing or not a recognized USPS code; "
                        "the pin cannot be checked against a stated state")
    else:
        # The stated-state rule is the boundary file, not the Census county table:
        # a pin must fall inside the state the address names. The Census-returned
        # state FIPS must agree; disagreement is not silently resolved.
        if not raw[8]:
            problems.append("Census returned no state FIPS for the matched address")
        elif raw[8] != state_fips:
            problems.append(f"Census state FIPS {raw[8]} differs from stated {state} ({state_fips})")
        checker = boundaries
        if checker is None:
            try:
                checker = default_boundaries()
            except (BoundaryError, OSError, ValueError) as error:
                checker = None
                problems.append(f"State boundary evidence unavailable ({error}); cannot verify the stated state")
        if checker is not None:
            try:
                inside = checker.contains(state, lat, lon)
            except (KeyError, TypeError, ValueError):
                inside = None
            if inside is False:
                problems.append(f"Census pin falls outside the stated state {state}")
            elif inside is None:
                problems.append(f"State boundary check could not be evaluated for {state}")
    # Locality holds for every state: the matched address must be in the input's
    # ZIP, or with no input ZIP in the input's own city. A same-numbered street in
    # a different city/ZIP fails this even when the street itself matched.
    parts = [p.strip() for p in raw[4].split(",")]
    matched_city, matched_zip = (parts[-3], parts[-1]) if len(parts) >= 4 else ("", "")
    matched_zip = matched_zip[:5]
    input_zip = str(row.get("zip") or "").strip()[:5]
    input_city = " ".join(str(row.get("city") or "").upper().split())
    if input_zip:
        if matched_zip != input_zip:
            problems.append(f"Census ZIP {matched_zip} differs from input ZIP {row['zip']}")
        locality = f"Census ZIP {matched_zip} equals input ZIP"
    else:
        if not input_city or not matched_city:
            problems.append(
                f"No input ZIP, and city is missing (Census city {matched_city!r}, input city {row.get('city')!r})"
            )
        elif " ".join(matched_city.upper().split()) != input_city:
            problems.append(f"No input ZIP, and Census city {matched_city!r} differs from input city {row['city']!r}")
        locality = f"no input ZIP; Census city {matched_city} equals input city"
    county = expected_county(state, row["city"])
    if county is not None:
        if raw[8] != county[0] or raw[9] != county[1]:
            problems.append(f"County check requires review: Census state/county {raw[8]}/{raw[9]}, "
                            f"city expects {county[0]}/{county[1]}")
        locality += f"; Census county {raw[8]}/{raw[9]} verified"
    else:
        locality += f"; no expected county held (Census county {raw[8]}/{raw[9]})"
    if problems:
        out.update(status="needs_review", notes="; ".join(problems))
    else:
        out.update(status="ok", latitude=f"{lat:.6f}", longitude=f"{lon:.6f}",
                   notes=f"Street-segment interpolation; input house number/street agree; {locality}.")
        if row["current_lat"] and row["current_lon"]:
            out["distance_from_current_pin_m"] = f"{distance_m(float(row['current_lat']), float(row['current_lon']), lat, lon):.1f}"
    return out


def validate_clusters(output, by_id):
    """Withhold different-address collisions; return legitimate shared pins."""
    clusters = collections.defaultdict(list)
    for out in output:
        if out["status"] == "ok":
            clusters[out["latitude"], out["longitude"]].append(out)
    shared = []
    for coords, cluster in clusters.items():
        if len(cluster) < 2:
            continue
        addresses = {(street_key(by_id[o["geo_id"]]["street"]),
                      str(by_id[o["geo_id"]].get("city") or "").upper(),
                      str(by_id[o["geo_id"]].get("state") or "").upper()) for o in cluster}
        if len(addresses) != 1:
            for out in cluster:
                out.update(status="needs_review", latitude="", longitude="", distance_from_current_pin_m="", notes="Different input addresses share a Census coordinate; withheld for review.")
        else:
            shared.append((coords, cluster))
    return shared


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch", action="store_true", help="Submit unchanged input addresses to Census; otherwise process saved response offline")
    args = parser.parse_args()
    started = time.monotonic()
    digest = hashlib.sha256(INPUT.read_bytes()).hexdigest()
    rows = list(csv.DictReader(INPUT.open(encoding="utf-8-sig", newline="")))
    ids = [r["geo_id"] for r in rows]
    assert len(ids) == len(set(ids)), "Duplicate input IDs"
    if args.fetch:
        fetch(rows, digest)
    offline_started = time.monotonic()
    meta = json.loads(META.read_text(encoding="utf-8"))
    assert meta["input_sha256"] == digest, "Input changed since Census submission"
    assert meta["raw_sha256"] == hashlib.sha256(RAW.read_bytes()).hexdigest()
    raw_rows = list(csv.reader(RAW.open(encoding="utf-8-sig", newline="")))
    raw_by_id = {r[0]: r for r in raw_rows}
    assert len(raw_rows) == len(rows) == len(raw_by_id) and set(raw_by_id) == set(ids)
    for row in rows:
        expected_address = ", ".join(row[key] for key in ("street", "city", "state", "zip"))
        # Census echoes the input; ZIP-less rows may omit trailing whitespace.
        assert raw_by_id[row["geo_id"]][1].rstrip() == expected_address.rstrip(), f"Changed submitted address: {row['geo_id']}"
    output = [classify(row, raw_by_id[row["geo_id"]], meta["geocoded_at"]) for row in rows]
    by_id = {r["geo_id"]: r for r in rows}
    shared = validate_clusters(output, by_id)
    with (EXPORTS / "geocode_output.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(output)
    counts = collections.Counter(r["status"] for r in output)
    types = collections.Counter(r["match_type"] for r in output)
    log = ["# Census geocoding run", "", f"- Input: `{INPUT.name}`; SHA-256 `{digest}`; {len(rows)} unique IDs.",
        f"- Submitted: {meta['request_started_at']}; completed: {meta['geocoded_at']} (UTC).",
        f"- One {len(rows)}-row geographies batch; HTTP {meta['http_status']}; benchmark `{BENCHMARK}`, vintage `{VINTAGE}`.",
        f"- Original Census request: {meta['request_seconds']} seconds; latest offline processing: {time.monotonic()-offline_started:.2f} seconds; latest {'fetch-and-process' if args.fetch else 'offline rebuild'} command: {time.monotonic()-started:.2f} seconds.",
        f"- Status: {dict(sorted(counts.items()))}; Census match types: {dict(sorted(types.items()))}.",
        "- Raw evidence: `geocode_census_raw.csv`; request metadata/hashes: `geocode_census_metadata.json`.",
        "- Every original address was submitted unchanged, including missing ZIPs and unit/building text. No alternate addresses or providers used.",
        "- Census echoed input address text was checked against all original street/city/state/ZIP combinations; the input file hash is unchanged. Offline safety tests cover ambiguous matches, number mismatches, state boundaries, county failures, segment evidence and coordinate collisions.",
        "- Matches are TIGER street-range interpolations, not rooftop confirmation. Number/street equality permits punctuation, standard suffix/direction abbreviations and spelled ordinals only. Units/buildings are excluded only for comparison.",
        "- Acceptance: every input ID exactly once; successful coordinates checked against the repository US envelope, the stated state's Census boundary file and (where we hold an expected county) Census-returned state/county FIPS. A county assumption can be too strict for a ZIP that crosses county lines; that stays needs_review until a person reviews it.",
        "- Exact-coordinate clusters with different normalized addresses are withheld. Same-address shared pins are listed below. No database, schema, API, UI or production changes.", "",
        "## Existing pins: accepted replacements over 150 m", "", "| ID | Reason | Distance (m) |", "|---|---|---:|"]
    for out in output:
        if out["distance_from_current_pin_m"] and float(out["distance_from_current_pin_m"]) > 150:
            log.append(f"| {out['geo_id']} | {by_id[out['geo_id']]['reason']} | {out['distance_from_current_pin_m']} |")
    log += ["", "## All pin-off rows", "", "| ID | Status | Distance (m) | Note |", "|---|---|---:|---|"]
    for out in output:
        if by_id[out["geo_id"]]["reason"] == "pin_off":
            log.append(f"| {out['geo_id']} | {out['status']} | {out['distance_from_current_pin_m'] or 'unavailable'} | {out['notes']} |")
    log += ["", "## Same-address shared coordinates", ""]
    for coords, cluster in shared:
        log.append(f"- {', '.join(o['geo_id'] for o in cluster)}: {by_id[cluster[0]['geo_id']]['street']}, {by_id[cluster[0]['geo_id']]['city']} ({coords[0]}, {coords[1]}).")
    log += ["", "## Unresolved rows", "", "| ID | Status | Census match | Reason |", "|---|---|---|---|"]
    for out in output:
        if out["status"] != "ok":
            log.append(f"| {out['geo_id']} | {out['status']} | {out['match_type']} | {out['notes']} |")
    log += ["", "## Reproduce", "", "`python analytics/scripts/geocode_census.py` rebuilds offline from raw evidence; `--fetch` explicitly submits a new Census batch.", "", "Source: https://geocoding.geo.census.gov/geocoder/Geocoding_Services_API.html", ""]
    (EXPORTS / "geocode_run_log.md").write_text("\n".join(log), encoding="utf-8")
    assert hashlib.sha256(INPUT.read_bytes()).hexdigest() == digest
    print(json.dumps({"rows": len(output), "status": dict(counts), "match_type": dict(types), "input_sha256": digest}))


if __name__ == "__main__":
    main()
