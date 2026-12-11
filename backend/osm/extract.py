"""Read Christian places of worship out of a local ``.osm.pbf`` extract (#133).

Uses pyosmium (``pip install -r scripts/requirements-osm.txt``; not a runtime
dependency of the API). Input is a downloaded Geofabrik extract kept outside
the repository; nothing here contacts Overpass, Nominatim or any OSM server.

Output: one JSON object per element, ``{osm_type, osm_id, lat, lon, version,
timestamp, tags, extract, extract_timestamp}``. Nodes keep their location;
closed ways and multipolygon relations become areas and use the mean of their
outer-ring vertices (good enough for a 250 m match radius, not a building
entrance). Only the tags :data:`KEEP_TAGS` are kept.
"""
from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any, Iterator

KEEP_TAGS = (
    "name", "alt_name", "official_name", "short_name", "old_name", "amenity", "religion",
    "denomination", "service_times", "opening_hours", "phone", "contact:phone",
    "website", "contact:website", "url", "wheelchair", "addr:housenumber",
    "addr:street", "addr:city", "addr:state", "addr:postcode",
)


def _keep(tags: Any) -> dict[str, str]:
    return {k: tags.get(k) for k in KEEP_TAGS if tags.get(k)}


def _is_christian_pow(tags: Any) -> bool:
    return tags.get("amenity") == "place_of_worship" and tags.get("religion") == "christian"


def _iso(ts: Any) -> str | None:
    if ts is None:
        return None
    try:
        return ts.isoformat().replace("+00:00", "Z")
    except AttributeError:
        return str(ts)


def extract_timestamp(path: Path) -> str | None:
    import osmium

    reader = osmium.io.Reader(str(path), osmium.osm.osm_entity_bits.NOTHING)
    try:
        return reader.header().get("osmosis_replication_timestamp") or None
    finally:
        reader.close()


def iter_places(path: Path) -> Iterator[dict[str, Any]]:
    """Yield every named Christian place of worship in one extract."""
    import osmium

    pow_filter = osmium.filter.TagFilter(("amenity", "place_of_worship"))
    extract = Path(path).name
    extract_ts = extract_timestamp(Path(path))
    fp = (osmium.FileProcessor(str(path))
          .with_areas(pow_filter)
          .with_filter(pow_filter))
    for obj in fp:
        tags = obj.tags
        if not _is_christian_pow(tags) or not tags.get("name"):
            continue
        if obj.is_node():
            if not obj.location.valid():
                continue
            osm_type, osm_id = "node", obj.id
            lat, lon = obj.location.lat, obj.location.lon
        elif obj.is_area():
            pts = [(n.lat, n.lon) for ring in obj.outer_rings() for n in ring if n.location.valid()]
            if not pts:
                continue
            osm_type = "way" if obj.from_way() else "relation"
            osm_id = obj.orig_id()
            lat = sum(p[0] for p in pts) / len(pts)
            lon = sum(p[1] for p in pts) / len(pts)
        else:
            continue          # raw ways/relations: their area object carries them
        yield {
            "osm_type": osm_type,
            "osm_id": int(osm_id),
            "lat": round(lat, 7),
            "lon": round(lon, 7),
            "version": int(obj.version),
            "timestamp": _iso(obj.timestamp),
            "tags": _keep(tags),
            "extract": extract,
            "extract_timestamp": extract_ts,
        }


def write_places(pbfs: list[Path], out: Path) -> dict[str, int]:
    """Extract every PBF into one gzip JSONL. An element present in two state
    extracts (border overlap) is written once."""
    seen: set[tuple[str, int]] = set()
    counts = {"written": 0, "duplicates": 0}
    out.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(out, "wt", encoding="utf-8") as fh:
        for pbf in pbfs:
            for place in iter_places(pbf):
                key = (place["osm_type"], place["osm_id"])
                if key in seen:
                    counts["duplicates"] += 1
                    continue
                seen.add(key)
                fh.write(json.dumps(place, sort_keys=True) + "\n")
                counts["written"] += 1
    return counts


def read_places(path: Path) -> Iterator[dict[str, Any]]:
    opener = gzip.open if str(path).endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                yield json.loads(line)
