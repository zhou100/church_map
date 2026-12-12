"""US state boundaries for Census pin acceptance, cached and fetched on demand.

The source is the Census Bureau's public cartographic boundary file for the
states (``cb_<year>_us_state_500k.zip``). It is downloaded once into the
gitignored analytics exports directory and verified against the sha256 recorded
at download time; later offline runs reuse it. Nothing here writes a database
or changes an address.

``classify`` needs exactly one question answered: does this latitude/longitude
fall inside the state the address states? The shapefile is parsed directly
(no extra packages) and point-in-polygon uses even-odd ray casting over every
ring of that state, so a point inside a hole (a lake or an enclave) is outside.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import struct
import time
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / "analytics" / "exports" / "geocode_state_boundaries"
SOURCE_YEAR = 2024
SOURCE_NAME = f"cb_{SOURCE_YEAR}_us_state_500k.zip"
SOURCE_URL = f"https://www2.census.gov/geo/tiger/GENZ{SOURCE_YEAR}/shp/{SOURCE_NAME}"

# USPS two-letter code -> state FIPS. The Census file also carries DC, Puerto
# Rico and the island territories; they are accepted where an address states
# them so a territory is not silently treated as a state.
STATE_FIPS = {
    "AL": "01", "AK": "02", "AZ": "04", "AR": "05", "CA": "06", "CO": "08",
    "CT": "09", "DE": "10", "DC": "11", "FL": "12", "GA": "13", "HI": "15",
    "ID": "16", "IL": "17", "IN": "18", "IA": "19", "KS": "20", "KY": "21",
    "LA": "22", "ME": "23", "MD": "24", "MA": "25", "MI": "26", "MN": "27",
    "MS": "28", "MO": "29", "MT": "30", "NE": "31", "NV": "32", "NH": "33",
    "NJ": "34", "NM": "35", "NY": "36", "NC": "37", "ND": "38", "OH": "39",
    "OK": "40", "OR": "41", "PA": "42", "RI": "44", "SC": "45", "SD": "46",
    "TN": "47", "TX": "48", "UT": "49", "VT": "50", "VA": "51", "WA": "53",
    "WV": "54", "WI": "55", "WY": "56", "AS": "60", "GU": "66", "MP": "69",
    "PR": "72", "VI": "78",
}
class BoundaryError(ValueError):
    pass


def state_code(value) -> str | None:
    """The USPS code a stated state names, or None when it cannot be checked."""
    code = " ".join(str(value or "").split()).upper()
    return code if code in STATE_FIPS else None


def _read_dbf(data: bytes) -> list[dict]:
    """Rows of an unzipped dBase table, in file order (deleted rows become None)."""
    if len(data) < 32:
        raise BoundaryError("truncated DBF header")
    count = struct.unpack_from("<I", data, 4)[0]
    header = struct.unpack_from("<H", data, 8)[0]
    size = struct.unpack_from("<H", data, 10)[0]
    fields = []
    offset = 32
    while offset + 32 <= len(data) and data[offset] != 13:
        descriptor = data[offset:offset + 32]
        fields.append((descriptor[:11].split(b"\0")[0].decode(), descriptor[16]))
        offset += 32
    rows = []
    for index in range(count):
        start = header + index * size
        record = data[start:start + size]
        if len(record) < size:
            raise BoundaryError("truncated DBF record")
        if record[:1] == b"*":
            rows.append(None)
            continue
        position, row = 1, {}
        for name, length in fields:
            row[name] = record[position:position + length].decode("utf-8", errors="replace").strip()
            position += length
        rows.append(row)
    return rows


def _polygon_records(data: bytes):
    """(record index, rings) for each shape; rings are [(lon, lat), ...] loops."""
    position, ordinal = 100, 0
    while position + 8 <= len(data):
        _, words = struct.unpack_from(">ii", data, position)
        content = position + 8
        shape_type = struct.unpack_from("<i", data, content)[0]
        if shape_type in (5, 15, 25):
            base = content + 4
            parts, points = struct.unpack_from("<ii", data, base + 32)
            parts_at = base + 40
            starts = list(struct.unpack_from(f"<{parts}i", data, parts_at)) + [points]
            points_at = parts_at + 4 * parts
            coords = struct.unpack_from(f"<{2 * points}d", data, points_at)
            rings = [[(coords[2 * i], coords[2 * i + 1]) for i in range(start, stop)]
                     for start, stop in zip(starts, starts[1:])]
            yield ordinal, rings
        elif shape_type == 0:
            yield ordinal, []
        else:
            raise BoundaryError(f"unsupported shape type {shape_type}")
        position = content + words * 2
        ordinal += 1


def _bbox(ring):
    xs = [point[0] for point in ring]
    ys = [point[1] for point in ring]
    return min(xs), min(ys), max(xs), max(ys)


def _crosses(ring, lon: float, lat: float) -> bool:
    """Even-odd ray casting, one ring."""
    inside = False
    previous = ring[-1]
    for current in ring:
        x1, y1 = previous
        x2, y2 = current
        if (y2 > lat) != (y1 > lat) and lon < (x1 - x2) * (lat - y2) / (y1 - y2) + x2:
            inside = not inside
        previous = current
    return inside


class StateBoundaries:
    """Point-in-state lookup from one parsed Census state boundary file."""

    def __init__(self, states: dict[str, list[list[tuple[float, float]]]]):
        self.states = {}
        for code, rings in states.items():
            kept = [(ring, _bbox(ring)) for ring in rings if len(ring) >= 3]
            if kept:
                self.states[code.upper()] = kept

    @classmethod
    def from_rings(cls, states):
        return cls(states)

    @classmethod
    def from_zip(cls, path: Path):
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            shape = archive.read(next(name for name in names if name.endswith(".shp")))
            table = archive.read(next(name for name in names if name.endswith(".dbf")))
        rows = _read_dbf(table)
        states: dict[str, list] = {}
        for index, rings in _polygon_records(shape):
            if index >= len(rows) or rows[index] is None:
                continue
            row = rows[index]
            code = (row.get("STUSPS") or "").upper()
            fips = (row.get("STATEFP") or "").strip()
            if not code or STATE_FIPS.get(code) != fips:
                raise BoundaryError(f"state record {index} names {code!r} with FIPS {fips!r}")
            states.setdefault(code, []).extend(rings)
        if not states:
            raise BoundaryError("state boundary file contains no state polygons")
        return cls(states)

    def contains(self, state: str, lat: float, lon: float) -> bool:
        """True when (lat, lon) is inside the state's boundary (holes excluded)."""
        rings = self.states.get(str(state or "").upper())
        if not rings:
            return False
        inside = False
        for ring, (minx, miny, maxx, maxy) in rings:
            if not (minx <= lon <= maxx and miny <= lat <= maxy):
                continue
            if _crosses(ring, lon, lat):
                inside = not inside
        return inside

    def states_containing(self, lat: float, lon: float) -> set[str]:
        return {code for code in self.states if self.contains(code, lat, lon)}


def _metadata_for(path: Path) -> dict | None:
    metadata = path.with_suffix(".metadata.json")
    if not metadata.exists():
        return None
    return json.loads(metadata.read_text(encoding="utf-8"))


def load(cache_dir: Path | None = None, fetch_allowed: bool = True) -> StateBoundaries:
    """The cached state boundaries, downloaded once on demand and hash-verified."""
    directory = Path(cache_dir or CACHE)
    path = directory / SOURCE_NAME
    if path.exists():
        metadata = _metadata_for(path)
        if metadata is None:
            raise BoundaryError("cached state boundary file has no sha256 metadata")
        if hashlib.sha256(path.read_bytes()).hexdigest() != metadata.get("sha256"):
            raise BoundaryError("cached state boundary file does not match its recorded sha256")
        return StateBoundaries.from_zip(path)
    if not fetch_allowed:
        raise BoundaryError("state boundary file is not cached and fetching is disabled")
    request = urllib.request.Request(SOURCE_URL, headers={"User-Agent": "ChurchMapCensusGeocoding/1.0"})
    started_at, start = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), time.monotonic()
    with urllib.request.urlopen(request, timeout=120) as response:
        content = response.read()
        http_status = response.status
    if not content:
        raise BoundaryError("empty state boundary download")
    directory.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".zip.tmp")
    temporary.write_bytes(content)
    os.replace(temporary, path)
    metadata = {"url": SOURCE_URL, "sha256": hashlib.sha256(content).hexdigest(),
                "retrieved_at": started_at, "http_status": http_status,
                "request_seconds": round(time.monotonic() - start, 2)}
    try:
        path.with_suffix(".metadata.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    except OSError:
        path.unlink(missing_ok=True)  # never leave a cache entry that cannot be verified
        raise
    return StateBoundaries.from_zip(path)


_DEFAULT: StateBoundaries | None = None


def default_boundaries() -> StateBoundaries:
    """Parsed state boundaries for the geocoding run, loaded once per process."""
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = load()
    return _DEFAULT
