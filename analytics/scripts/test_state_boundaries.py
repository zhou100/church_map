"""State boundary parsing and point-in-state lookup, offline.

A tiny synthetic shapefile/DBF is written in a temp directory so the real
Census-file parser is exercised without a network download or a large fixture.
"""
import hashlib
import json
from pathlib import Path
import struct
import tempfile
import unittest
import zipfile

from state_boundaries import BoundaryError, SOURCE_NAME, StateBoundaries, load, state_code


def box(minx, miny, maxx, maxy):
    return [(minx, miny), (maxx, miny), (maxx, maxy), (minx, maxy), (minx, miny)]


def dbf(rows):
    fields = [("STATEFP", "C", 2), ("STUSPS", "C", 2), ("NAME", "C", 20)]
    header_len = 32 + 32 * len(fields) + 1
    record_len = 1 + sum(length for _, _, length in fields)
    out = bytearray([3, 124, 1, 1])
    out += struct.pack("<I", len(rows)) + struct.pack("<H", header_len) + struct.pack("<H", record_len)
    out += b"\0" * 20
    for name, kind, length in fields:
        out += name.encode().ljust(11, b"\0") + kind.encode() + b"\0" * 4 + bytes([length]) + b"\0" * 15
    out += b"\x0d"
    for row in rows:
        out += b" "
        for name, _, length in fields:
            out += str(row[name]).encode().ljust(length, b" ")[:length]
    out += b"\x1a"
    return bytes(out)


def shapefile(rings):
    points = [point for ring in rings for point in ring]
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    bbox = (min(xs), min(ys), max(xs), max(ys))
    starts, position = [], 0
    for ring in rings:
        starts.append(position)
        position += len(ring)
    content = struct.pack("<i", 5) + struct.pack("<4d", *bbox)
    content += struct.pack("<ii", len(rings), len(points))
    content += struct.pack(f"<{len(rings)}i", *starts)
    content += b"".join(struct.pack("<2d", *point) for point in points)
    record = struct.pack(">ii", 1, len(content) // 2) + content
    header = struct.pack(">i", 9994) + b"\0" * 20 + struct.pack(">i", (100 + len(record)) // 2)
    header += struct.pack("<i", 1000) + struct.pack("<i", 5) + struct.pack("<4d", *bbox) + b"\0" * 32
    return header + record


def write_zip(path: Path, rows, shapes):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("tiny.shp", shapefile(shapes))
        archive.writestr("tiny.dbf", dbf(rows))


class FromRingsTests(unittest.TestCase):
    def setUp(self):
        self.boundaries = StateBoundaries.from_rings({
            "CA": [box(-124.5, 32.4, -114.1, 42.1)],
            "NV": [box(-120.0, 35.0, -114.0, 42.0)],
        })

    def test_point_inside_and_outside(self):
        self.assertTrue(self.boundaries.contains("CA", 37.432342, -121.885959))
        self.assertFalse(self.boundaries.contains("CA", 39.7392, -104.9903))
        self.assertTrue(self.boundaries.contains("NV", 39.5296, -119.8138))

    def test_lookup_is_per_state_not_any_enclosing_box(self):
        # The crude test rectangles overlap; lookup is by the state asked for,
        # and a point outside every rectangle belongs to no state.
        self.assertTrue(self.boundaries.contains("NV", 39.5296, -119.8138))
        self.assertEqual(self.boundaries.states_containing(39.5296, -119.8138), {"CA", "NV"})
        self.assertEqual(self.boundaries.states_containing(39.7392, -104.9903), set())

    def test_hole_is_outside(self):
        donut = StateBoundaries.from_rings({"CA": [
            box(-124.5, 32.4, -114.1, 42.1),
            box(-120.0, 36.0, -119.0, 37.0),  # a hole, reversed in real shapefiles
        ]})
        self.assertTrue(donut.contains("CA", 38.0, -121.0))
        self.assertFalse(donut.contains("CA", 36.5, -119.5))

    def test_unknown_state_is_outside(self):
        self.assertFalse(self.boundaries.contains("ZZ", 37.0, -122.0))
        self.assertFalse(self.boundaries.contains("", 37.0, -122.0))

    def test_state_code_accepts_only_usps_codes(self):
        self.assertEqual(state_code(" ca "), "CA")
        self.assertEqual(state_code("DC"), "DC")
        self.assertIsNone(state_code("California"))
        self.assertIsNone(state_code(None))


class ShapefileParserTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / SOURCE_NAME

    def test_parses_state_polygons_and_fips(self):
        write_zip(self.path, [{"STATEFP": "06", "STUSPS": "CA", "NAME": "California"}],
                  [box(-124.5, 32.4, -114.1, 42.1)])
        boundaries = StateBoundaries.from_zip(self.path)
        self.assertTrue(boundaries.contains("CA", 37.432342, -121.885959))
        self.assertFalse(boundaries.contains("CA", 39.7392, -104.9903))

    def test_rejects_a_state_whose_code_and_fips_disagree(self):
        write_zip(self.path, [{"STATEFP": "32", "STUSPS": "CA", "NAME": "Wrong"}],
                  [box(-124.5, 32.4, -114.1, 42.1)])
        with self.assertRaises(BoundaryError):
            StateBoundaries.from_zip(self.path)

    def test_cached_file_is_hash_verified_and_not_refetched(self):
        write_zip(self.path, [{"STATEFP": "06", "STUSPS": "CA", "NAME": "California"}],
                  [box(-124.5, 32.4, -114.1, 42.1)])
        self.path.with_suffix(".metadata.json").write_text(json.dumps(
            {"sha256": hashlib.sha256(self.path.read_bytes()).hexdigest()}))
        self.assertTrue(load(self.dir, fetch_allowed=False).contains("CA", 37.0, -122.0))
        self.path.with_suffix(".metadata.json").write_text(json.dumps({"sha256": "0" * 64}))
        with self.assertRaises(BoundaryError):
            load(self.dir, fetch_allowed=False)

    def test_missing_cached_file_without_fetching_fails_closed(self):
        with self.assertRaises(BoundaryError):
            load(self.dir, fetch_allowed=False)

    def test_cached_file_without_metadata_is_not_trusted(self):
        write_zip(self.path, [{"STATEFP": "06", "STUSPS": "CA", "NAME": "California"}],
                  [box(-124.5, 32.4, -114.1, 42.1)])
        with self.assertRaises(BoundaryError):
            load(self.dir, fetch_allowed=False)


if __name__ == "__main__":
    unittest.main()
