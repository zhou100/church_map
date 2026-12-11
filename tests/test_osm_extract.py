"""pyosmium extraction of Christian places of worship (#133) from a tiny local
OSM XML file: nodes, closed ways (centroid) and what is skipped."""
from __future__ import annotations

import gzip
import json

import pytest

pytest.importorskip("osmium")

from backend.osm.extract import iter_places, write_places  # noqa: E402

OSM_XML = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="test">
  <node id="1" version="2" timestamp="2026-01-02T03:04:05Z" lat="40.0" lon="-75.0">
    <tag k="amenity" v="place_of_worship"/><tag k="religion" v="christian"/>
    <tag k="name" v="Grace Baptist Church"/><tag k="phone" v="+1 215 555 0100"/>
    <tag k="note" v="dropped"/>
  </node>
  <node id="2" version="1" timestamp="2026-01-02T03:04:05Z" lat="40.1" lon="-75.1">
    <tag k="amenity" v="place_of_worship"/><tag k="religion" v="muslim"/><tag k="name" v="Masjid"/>
  </node>
  <node id="3" version="1" timestamp="2026-01-02T03:04:05Z" lat="40.2" lon="-75.2">
    <tag k="amenity" v="place_of_worship"/><tag k="religion" v="christian"/>
  </node>
  <node id="10" version="1" timestamp="2026-01-02T03:04:05Z" lat="40.000" lon="-75.000"/>
  <node id="11" version="1" timestamp="2026-01-02T03:04:05Z" lat="40.000" lon="-74.998"/>
  <node id="12" version="1" timestamp="2026-01-02T03:04:05Z" lat="40.002" lon="-74.998"/>
  <node id="13" version="1" timestamp="2026-01-02T03:04:05Z" lat="40.002" lon="-75.000"/>
  <way id="100" version="5" timestamp="2026-02-03T04:05:06Z">
    <nd ref="10"/><nd ref="11"/><nd ref="12"/><nd ref="13"/><nd ref="10"/>
    <tag k="amenity" v="place_of_worship"/><tag k="religion" v="christian"/>
    <tag k="building" v="church"/><tag k="name" v="Hope Chapel"/>
    <tag k="service_times" v="Su 10:00"/>
  </way>
</osm>
"""


def test_nodes_and_closed_ways_are_extracted(tmp_path):
    path = tmp_path / "tiny.osm"
    path.write_text(OSM_XML, encoding="utf-8")
    places = {(p["osm_type"], p["osm_id"]): p for p in iter_places(path)}
    assert set(places) == {("node", 1), ("way", 100)}
    node = places[("node", 1)]
    assert (node["lat"], node["lon"], node["version"]) == (40.0, -75.0, 2)
    assert node["tags"]["phone"] == "+1 215 555 0100" and "note" not in node["tags"]
    way = places[("way", 100)]
    assert way["tags"]["service_times"] == "Su 10:00" and way["version"] == 5
    assert way["lat"] == pytest.approx(40.0008, abs=1e-3)
    assert way["lon"] == pytest.approx(-74.9992, abs=1e-3)

    out = tmp_path / "places.jsonl.gz"
    counts = write_places([path, path], out)
    assert counts == {"written": 2, "duplicates": 2}
    with gzip.open(out, "rt") as fh:
        assert len([json.loads(line) for line in fh]) == 2
