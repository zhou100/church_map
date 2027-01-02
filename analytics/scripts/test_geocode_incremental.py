"""A ledger result is reused only for the exact address it was made from."""
import csv
import collections
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import geocode_incremental as gi
import geocode_census as gc
from geocode_incremental import cell, key
from state_boundaries import StateBoundaries

BOUNDARIES = StateBoundaries.from_rings({
    "CA": [[(-124.5, 32.4), (-114.1, 32.4), (-114.1, 42.1), (-124.5, 42.1), (-124.5, 32.4)]],
})

class LedgerTests(unittest.TestCase):
    def row(self, **overrides):
        return {"geo_id": "candidate:test", "street": "22 Waller Street", "city": "San Francisco",
                "state": "CA", "zip": "94102", **overrides}

    def test_same_address_reuses(self):
        self.assertEqual(key(self.row()), key(self.row(name="Renamed", profile_ready="t")))

    def test_any_address_part_change_needs_fresh_census_work(self):
        for part, value in (("street", "24 Waller Street"), ("city", "Daly City"), ("zip", ""), ("state", "NV")):
            with self.subTest(part=part):
                self.assertNotEqual(key(self.row()), key(self.row(**{part: value})))

    def test_other_subject_never_borrows_a_result(self):
        self.assertNotEqual(key(self.row()), key(self.row(geo_id="church:1")))

    def test_export_cells_match_psql_csv(self):
        self.assertEqual([cell(None), cell(True), cell(False), cell("x")], ["", "t", "f", "x"])


class PublishTests(unittest.TestCase):
    """Review of e734ff1: output and receipt are one publication; a torn one binds nothing."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        for name, path in (("EXPORTS", self.dir), ("OUTPUT", self.dir / "geocode_output.csv"),
                           ("RECEIPT", self.dir / "geocode_reconciliation.json")):
            patcher = mock.patch.object(gi, name, path)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.input = self.dir / "geocode_input_aaaa.csv"
        self.input.write_text("geo_id,street,city,state,zip\ncandidate:X-1,100 Main St,San Mateo,CA,94401\n")
        self.row = {k: "" for k in gi.FIELDS}

    def test_a_complete_publication_binds_its_input(self):
        gi.publish([{**self.row, "geo_id": "candidate:X-1"}], {"input_sha256": gi.sha256(self.input)})
        self.assertEqual(gi.bound_input(), self.input)
        self.assertFalse(list(self.dir.glob("*.tmp")))

    def test_an_interrupted_publication_binds_nothing(self):
        gi.publish([{**self.row, "geo_id": "candidate:X-1"}], {"input_sha256": gi.sha256(self.input)})
        meta = self.dir / "geocode_census_metadata.json"  # the old fallback must not rescue it
        meta.write_text(json.dumps({"input_sha256": gi.sha256(self.input)}))
        real, calls = os.replace, []

        def replace_then_die(src, dst):
            calls.append(dst)
            if len(calls) == 2:
                raise KeyboardInterrupt
            real(src, dst)
        with mock.patch.object(gi.os, "replace", replace_then_die), self.assertRaises(KeyboardInterrupt):
            gi.publish([{**self.row, "geo_id": "candidate:X-1", "status": "ok", "latitude": "1"}],
                       {"input_sha256": gi.sha256(self.input)})
        self.assertIsNone(gi.bound_input())


class DirectionProofTests(unittest.TestCase):
    """Direction-only rows: accepted only when the county's complete ranges leave no
    competing directional segment for the house in the input ZIP."""

    ENTRY = {"street": "306 W Eaton Ave", "zip": "95376"}
    RAW = ["candidate:X-1", "306 W Eaton Ave, Tracy, CA, 95376", "Match", "Exact",
           "306 EATON AVE, TRACY, CA, 95376", "-121.43,37.73", "111", "L", "06", "077", "1", "1"]

    def tables(self, extra=()):
        names = {"111": ["Eaton Ave"], "222": ["E Eaton Ave"], "333": ["Grant Line Rd"]}
        ranges = [{"TLID": "111", "FROMHN": "300", "TOHN": "398", "ZIP": "95376"},
                  {"TLID": "333", "FROMHN": "300", "TOHN": "398", "ZIP": "95376"},  # other street
                  {"TLID": "111", "FROMHN": "301", "TOHN": "399", "ZIP": "95376"}]  # odd side
        return names, ranges + list(extra)

    def test_the_only_segment_covering_the_house_proves_it(self):
        proven, ev = gi.prove_direction(self.ENTRY, self.RAW, self.tables())
        self.assertTrue(proven)
        self.assertEqual(ev["segments_covering_house"], ["111"])

    def test_a_competing_directional_segment_blocks_it(self):
        extra = [{"TLID": "222", "FROMHN": "300", "TOHN": "350", "ZIP": "95376"}]
        proven, ev = gi.prove_direction(self.ENTRY, self.RAW, self.tables(extra))
        self.assertFalse(proven)
        self.assertEqual(ev["segments_covering_house"], ["111", "222"])

    def test_a_census_zip_other_than_the_input_zip_blocks_it(self):
        proven, _ = gi.prove_direction({**self.ENTRY, "zip": "95377"}, self.RAW, self.tables())
        self.assertFalse(proven)

    def test_a_segment_in_another_zip_does_not_compete(self):
        extra = [{"TLID": "222", "FROMHN": "300", "TOHN": "350", "ZIP": "95304"}]
        self.assertTrue(gi.prove_direction(self.ENTRY, self.RAW, self.tables(extra))[0])


    def test_a_post_direction_contradicting_a_prefix_stays_in_review(self):
        # Review of 59b5cad: "100 N Main St" against "100 MAIN ST S" read as N vs nothing.
        raw = list(self.RAW)
        raw[4] = "100 MAIN ST S, TRACY, CA, 95376"
        names = {"111": ["Main St S"]}
        ranges = [{"TLID": "111", "FROMHN": "100", "TOHN": "198", "ZIP": "95376"}]
        proven, ev = gi.prove_direction({"street": "100 N Main St", "zip": "95376"}, raw, (names, ranges))
        self.assertFalse(proven)
        self.assertEqual((ev["input_direction"], ev["census_direction"], ev["contradicts"]), (["N"], ["S"], True))

    def test_an_intercardinal_post_direction_contradicting_a_prefix_stays_in_review(self):
        # Review of 80a54e5: "MAIN ST SW" read as no direction, so N vs SW passed.
        raw = list(self.RAW)
        raw[4] = "100 MAIN ST SW, TRACY, CA, 95376"
        names = {"111": ["Main St SW"]}
        ranges = [{"TLID": "111", "FROMHN": "100", "TOHN": "198", "ZIP": "95376"}]
        proven, ev = gi.prove_direction({"street": "100 N Main St", "zip": "95376"}, raw, (names, ranges))
        self.assertFalse(proven)
        self.assertEqual((ev["input_direction"], ev["census_direction"], ev["contradicts"]), (["N"], ["SW"], True))

    def test_intercardinal_spellings_read_the_same(self):
        for street in ("100 Main St SW", "100 Main St Southwest", "100 S.W. Main St", "100 South West Main St"):
            with self.subTest(street=street):
                self.assertEqual(gi.stated_directions(street), {"SW"})
        self.assertEqual(gi.stated_directions("100 N Main St"), {"N"})
        self.assertEqual(gi.stated_directions("100 Main St Suite S"), set())

    def test_an_alphanumeric_house_number_stays_in_review_without_raising(self):
        # Review of 59b5cad: competing_ranges int()s the house number; "306A" aborted the run.
        raw = list(self.RAW)
        raw[4] = "306A EATON AVE, TRACY, CA, 95376"
        proven, ev = gi.prove_direction({"street": "306A W Eaton Ave", "zip": "95376"}, raw, self.tables())
        self.assertFalse(proven)
        self.assertEqual((ev["house_number"], ev["house_number_supported"]), ("306a", False))

    def test_two_stated_directions_that_disagree_stay_in_review(self):
        raw = list(self.RAW)
        raw[4] = "306 E EATON AVE, TRACY, CA, 95376"
        names, ranges = self.tables()
        names["111"] = ["E Eaton Ave"]
        proven, ev = gi.prove_direction(self.ENTRY, raw, (names, ranges))
        self.assertFalse(proven)
        self.assertTrue(ev["contradicts"])
        self.assertEqual((ev["input_direction"], ev["census_direction"]), (["W"], ["E"]))

    def test_a_direction_only_census_states_can_be_proven(self):
        raw = list(self.RAW)
        raw[4] = "3700 N PACIFIC AVE, STOCKTON, CA, 95204"
        names = {"111": ["N Pacific Ave"]}
        ranges = [{"TLID": "111", "FROMHN": "3700", "TOHN": "3798", "ZIP": "95204"}]
        proven, ev = gi.prove_direction({"street": "3700 Pacific Avenue", "zip": "95204"}, raw, (names, ranges))
        self.assertTrue(proven)
        self.assertFalse(ev["contradicts"])

    def test_evidence_names_the_matched_state_and_county(self):
        raw = list(self.RAW)
        raw[8], raw[9] = "32", "031"
        _, evidence = gi.prove_direction(self.ENTRY, raw, self.tables())
        self.assertEqual(evidence["county"], "32031")

    def test_intercardinal_prefix_direction_can_be_proven_and_blocks_competitors(self):
        raw = ["candidate:X-1", "100 NW Main St, Portland, OR, 97209", "Match", "Exact",
               "100 MAIN ST, PORTLAND, OR, 97209", "-122.68,45.52", "111", "L", "41", "051", "1", "1"]
        names = {"111": ["Main St"], "222": ["SE Main St"]}
        only = [{"TLID": "111", "FROMHN": "100", "TOHN": "198", "ZIP": "97209"}]
        proven, ev = gi.prove_direction({"street": "100 NW Main St", "zip": "97209"}, raw, (names, only))
        self.assertTrue(proven)
        self.assertEqual(ev["segments_covering_house"], ["111"])
        # A competing SE Main St segment in the same ZIP blocks the proof.
        both = only + [{"TLID": "222", "FROMHN": "100", "TOHN": "198", "ZIP": "97209"}]
        proven2, ev2 = gi.prove_direction({"street": "100 NW Main St", "zip": "97209"}, raw, (names, both))
        self.assertFalse(proven2)
        self.assertEqual(ev2["segments_covering_house"], ["111", "222"])

    def test_blank_zip_never_proves_direction_and_zip_plus_4_is_normalized(self):
        raw_blank = list(self.RAW)
        raw_blank[4] = "306 EATON AVE, TRACY, CA, "
        proven, _ = gi.prove_direction({"street": "306 W Eaton Ave", "zip": ""}, raw_blank, self.tables())
        self.assertFalse(proven)
        raw_plus4 = list(self.RAW)
        raw_plus4[4] = "306 EATON AVE, TRACY, CA, 95376-1234"
        proven_plus4, _ = gi.prove_direction(self.ENTRY, raw_plus4, self.tables())
        self.assertTrue(proven_plus4)


class TigerFetchTests(unittest.TestCase):
    """Direction review fetches any county's TIGER files on demand, not just California's."""

    class Response:
        status = 200

        def __init__(self, body):
            self.body = body

        def read(self):
            return self.body

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        patcher = mock.patch.object(gi, "EVIDENCE", self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_county_outside_california_is_fetched_on_demand(self):
        calls = []

        def urlopen(request, timeout):
            calls.append(request.full_url)
            return self.Response(b"zipbytes")

        with mock.patch.object(gi.urllib.request, "urlopen", urlopen):
            path = gi.tiger_file("addr", "32", "003", True)
        self.assertEqual(path.name, "tl_2026_32003_addr.zip")
        self.assertEqual(calls, ["https://www2.census.gov/geo/tiger/TIGER2026/ADDR/tl_2026_32003_addr.zip"])
        metadata = json.loads(path.with_suffix(".metadata.json").read_text())
        self.assertEqual(metadata["sha256"], hashlib.sha256(b"zipbytes").hexdigest())

    def test_without_fetching_a_missing_county_returns_none(self):
        self.assertIsNone(gi.tiger_file("addr", "32", "003", False))

    def test_a_non_numeric_county_is_not_fetched(self):
        self.assertIsNone(gi.tiger_file("addr", "", "", True))


class ReclassifyKeepsDirectionProofsTests(unittest.TestCase):
    """Review of 59b5cad: --reclassify reset a proven direction-only row to needs_review and
    the saved review then kept it there for good. The whole main() sequence, offline."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        history = self.dir / "geocode_history"
        history.mkdir()
        for name, path in (("EXPORTS", self.dir), ("OUTPUT", self.dir / "geocode_output.csv"),
                           ("RECEIPT", self.dir / "geocode_reconciliation.json"), ("HISTORY", history),
                           ("LEDGER", self.dir / "geocode_ledger.csv"),
                           ("DIRECTION_REVIEWS", self.dir / "geocode_direction_reviews.json")):
            patcher = mock.patch.object(gi, name, path)
            patcher.start()
            self.addCleanup(patcher.stop)
        tables = ({"111": ["Eaton Ave"]}, [{"TLID": "111", "FROMHN": "300", "TOHN": "398", "ZIP": "95376"}],
                  {"tl_2026_06077_addr.zip": "a" * 64, "tl_2026_06077_featnames.zip": "b" * 64})
        patcher = mock.patch.object(gi, "county_tables", lambda state, county, fetch, cache: tables)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(gc, "default_boundaries", lambda: BOUNDARIES)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.row = {"geo_id": "candidate:X-1", "name": "Grace", "street": "306 W Eaton Ave", "city": "Tracy",
                    "state": "CA", "zip": "95376", "current_lat": "", "current_lon": "", "reason": "new_congregation",
                    "profile_ready": "t"}
        self.input = self.dir / "geocode_input_aaaa.csv"
        gi.write_csv(self.input, gi.INPUT_COLS, [self.row])
        raw = ["candidate:X-1", "306 W Eaton Ave, Tracy, CA, 95376", "Match", "Exact", "306 EATON AVE, TRACY, CA, 95376",
               "-121.430000,37.730000", "111", "L", "06", "077", "1", "1"]
        self.raw_name = "census_20261022T000000Z_raw.csv"
        raw_path = history / self.raw_name
        with raw_path.open("w", newline="", encoding="utf-8") as f:
            csv.writer(f, quoting=csv.QUOTE_ALL).writerow(raw)
        (history / self.raw_name.replace("_raw.csv", "_meta.json")).write_text(json.dumps(
            {"raw_sha256": gi.sha256(raw_path), "geocoded_at": "2026-10-22T00:00:00+00:00"}))
        entry = gi.classify(self.row, raw, "2026-10-22T00:00:00+00:00")
        self.assertEqual(entry["status"], "needs_review")
        gi.write_csv(gi.LEDGER, gi.LEDGER_COLS, [{**{k: self.row[k] for k in gi.ADDRESS}, **entry, "source": self.raw_name}])

    def status(self, *argv):
        with mock.patch.object(sys, "argv", ["geocode_incremental.py", "--input", str(self.input), *argv]), \
                mock.patch("builtins.print"):
            self.assertEqual(gi.main(), 0)
        return next(csv.DictReader(gi.OUTPUT.open(encoding="utf-8")))["status"]

    def test_first_review_then_reclassify_then_an_ordinary_run_all_end_ok(self):
        self.assertEqual(self.status(), "ok")
        self.assertEqual(self.status("--reclassify", self.raw_name), "ok")
        self.assertEqual(self.status(), "ok")
        reviews = json.loads(gi.DIRECTION_REVIEWS.read_text())
        self.assertTrue(reviews and all(v["proven"] for v in reviews.values()))


class BatchAndRetryTests(unittest.TestCase):
    """Made-up pending batches: split at the 10,000-row Census limit, keep finished
    batches when a later one fails, keep whole-batch failures pending without
    consuming row retries, limit only row-level errors to three attempts, and
    never re-ask finished rows."""

    def setUp(self):
        base = Path(tempfile.mkdtemp())
        self.exports = base / "exports"
        self.history = self.exports / "geocode_history"
        self.history.mkdir(parents=True)
        for name, path in (
            ("EXPORTS", self.exports),
            ("OUTPUT", self.exports / "geocode_output.csv"),
            ("RECEIPT", self.exports / "geocode_reconciliation.json"),
            ("HISTORY", self.history),
            ("LEDGER", self.exports / "geocode_ledger.csv"),
            ("DIRECTION_REVIEWS", self.exports / "geocode_direction_reviews.json"),
        ):
            patcher = mock.patch.object(gi, name, path)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(gc, "default_boundaries", lambda: BOUNDARIES)
        patcher.start()
        self.addCleanup(patcher.stop)
        gi.write_csv(gi.LEDGER, gi.LEDGER_COLS, [])
        self.calls = []
        self.fail_calls = set()
        self.always_fail = False
        self.bad_rows = set()

    def make_input(self, count):
        rows = []
        for n in range(count):
            rows.append({
                "geo_id": f"candidate:T-{n:05d}", "name": f"Test Church {n}",
                "street": f"{100 + n} Test St", "city": "Testville", "state": "CA",
                "zip": "90001", "current_lat": "", "current_lon": "",
                "reason": "new_congregation", "profile_ready": "t",
            })
        path = self.exports / "geocode_input_test.csv"
        gi.write_csv(path, gi.INPUT_COLS, rows)
        return path, rows

    def fake_fetch(self, rows, digest, raw_path=None, metadata_path=None):
        call = len(self.calls) + 1
        self.calls.append([r["geo_id"] for r in rows])
        if self.always_fail or call in self.fail_calls:
            raise RuntimeError("Census HTTP 503")
        with raw_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f, lineterminator="\n")
            for row in rows:
                n = int(row["geo_id"].rsplit("-", 1)[1])
                lat = 34.0 + (n // 1000) * 0.01
                lon = -120.0 + (n % 1000) * 0.001
                matched = f"{row['street'].upper()}, {row['city'].upper()}, {row['state']}, {row['zip']}"
                echo_text = ("WRONG ECHO" if row["geo_id"] in self.bad_rows else
                             ", ".join(row[k] for k in ("street", "city", "state", "zip")))
                writer.writerow([row["geo_id"], echo_text,
                                 "Match", "Exact", matched, f"{lon:.6f},{lat:.6f}", str(1000 + n),
                                 "L", "06", "037", "1234", "100"])
        meta = {
            "input_sha256": digest, "geocoded_at": "2026-12-17T00:00:00+00:00",
            "request_started_at": "2026-12-17T00:00:00+00:00", "request_seconds": 0.01,
            "http_status": 200, "raw_sha256": gi.sha256(raw_path),
            "rows_submitted": len(rows), "endpoint": "fake-census", "benchmark": gc.BENCHMARK,
            "vintage": gc.VINTAGE,
        }
        metadata_path.write_text(json.dumps(meta), encoding="utf-8")

    def run_main(self, input_path, *args):
        out = io.StringIO()
        with mock.patch.object(gi, "fetch", self.fake_fetch), \
                mock.patch.object(sys, "argv", ["geocode_incremental.py", "--input", str(input_path), *args]), \
                mock.patch("sys.stdout", out):
            self.assertEqual(gi.main(), 0)
        return out.getvalue()

    def output(self):
        return list(csv.DictReader(gi.OUTPUT.open(encoding="utf-8")))

    def ledger(self):
        return list(csv.DictReader(gi.LEDGER.open(encoding="utf-8")))

    def test_row_without_city_is_set_aside_alone(self):
        input_path, rows = self.make_input(2)
        rows[0]["city"] = ""
        gi.write_csv(input_path, gi.INPUT_COLS, rows)
        first = self.run_main(input_path, "--fetch")
        # The city-less row is not submitted; the other row goes to Census alone.
        self.assertEqual(self.calls, [[rows[1]["geo_id"]]])
        output = {r["geo_id"]: r for r in self.output()}
        self.assertEqual(output[rows[0]["geo_id"]]["status"], "failed")
        self.assertEqual(output[rows[0]["geo_id"]]["match_type"], gi.ROW_ERROR_MATCH_TYPE)
        self.assertIn("Missing city", output[rows[0]["geo_id"]]["notes"])
        self.assertEqual(output[rows[1]["geo_id"]]["status"], "ok")
        ledger_before = gi.LEDGER.read_bytes()
        # A later run reuses the same set-aside entry: no rewrite, no failed_rows,
        # no repeat under New results.
        self.calls.clear()
        second = self.run_main(input_path, "--fetch")
        self.assertEqual(self.calls, [])
        self.assertEqual(gi.LEDGER.read_bytes(), ledger_before)
        summary = json.loads(second.strip().splitlines()[-1])
        self.assertEqual((summary["failed_rows"], summary["new_requests"]), (0, 0))
        log = (gi.EXPORTS / "geocode_run_log.md").read_text(encoding="utf-8")
        new_results = log.split("## New results", 1)[1].split("## Direction-only", 1)[0]
        self.assertNotIn(rows[0]["geo_id"], new_results)
        self.assertEqual(collections.Counter(r["status"] for r in self.output()), {"ok": 1, "failed": 1})

    def test_zero_pending_does_not_call_census(self):
        input_path, _ = self.make_input(0)
        gi.write_csv(gi.LEDGER, gi.LEDGER_COLS, [])
        self.run_main(input_path, "--fetch")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.output(), [])
        self.assertEqual(self.ledger(), [])

    def test_10000_pending_is_one_batch_of_10000(self):
        input_path, _ = self.make_input(10_000)
        self.run_main(input_path, "--fetch")
        self.assertEqual([len(c) for c in self.calls], [10_000])
        self.assertEqual(collections.Counter(r["status"] for r in self.output()), {"ok": 10_000})
        self.assertEqual(len(self.ledger()), 10_000)
        self.assertTrue(all(r["retry_count"] == "0" for r in self.ledger()))

    def test_10301_pending_splits_10000_and_301(self):
        input_path, _ = self.make_input(10_301)
        self.run_main(input_path, "--fetch")
        self.assertEqual([len(c) for c in self.calls], [10_000, 301])
        self.assertEqual(collections.Counter(r["status"] for r in self.output()), {"ok": 10_301})
        self.assertEqual(len(self.ledger()), 10_301)

    def test_25000_pending_splits_10000_10000_5000(self):
        input_path, _ = self.make_input(25_000)
        self.run_main(input_path, "--fetch")
        self.assertEqual([len(c) for c in self.calls], [10_000, 10_000, 5_000])
        self.assertEqual(collections.Counter(r["status"] for r in self.output()), {"ok": 25_000})
        self.assertEqual(len(self.ledger()), 25_000)

    def test_one_failed_batch_keeps_finished_batches_and_continues(self):
        input_path, _ = self.make_input(25_000)
        self.fail_calls = {2}
        out = self.run_main(input_path, "--fetch")
        self.assertEqual([len(c) for c in self.calls], [10_000, 10_000, 5_000])
        summary = json.loads(out.strip().splitlines()[-1])
        self.assertEqual((summary["failed_batches"], summary["failed_rows"]), (1, 10_000))
        counts = collections.Counter(r["status"] for r in self.output())
        self.assertEqual(counts, {"ok": 15_000, "failed": 10_000})
        ledger = self.ledger()
        by_id = {r["geo_id"]: r for r in ledger}
        second = self.calls[1]
        self.assertTrue(all(by_id[g]["status"] == "failed" and by_id[g]["match_type"] == "Batch_Error"
                            and by_id[g]["retry_count"] == "0" and by_id[g]["source"] == gi.BATCH_ERROR_SOURCE
                            for g in second))
        self.assertTrue(all(by_id[g]["status"] == "ok" for g in self.calls[0] + self.calls[2]))
        receipt = json.loads(gi.RECEIPT.read_text(encoding="utf-8"))
        self.assertEqual([b["status"] for b in receipt["batches"]], ["ok", "failed", "ok"])
        self.assertEqual(receipt["failed_batches"], 1)
        self.assertEqual(len(receipt["new_request_ids"]), 25_000)
        self.assertTrue(list(self.history.glob("census_*_b01_raw.csv")))
        self.assertTrue(list(self.history.glob("census_*_b02_raw.csv")) == [])
        self.assertTrue(list(self.history.glob("census_*_b03_raw.csv")))

    def test_rerun_does_not_ask_finished_rows_again(self):
        input_path, _ = self.make_input(10_301)
        self.fail_calls = {2}
        self.run_main(input_path, "--fetch")
        self.assertEqual([len(c) for c in self.calls], [10_000, 301])
        first_run = [set(c) for c in self.calls]
        self.calls.clear()
        self.fail_calls = set()
        self.run_main(input_path, "--fetch")
        self.assertEqual([len(c) for c in self.calls], [301])
        self.assertEqual(set(self.calls[0]), first_run[1])
        self.assertEqual(collections.Counter(r["status"] for r in self.output()), {"ok": 10_301})
        # A second rerun asks for nothing: every finished row is reused.
        self.calls.clear()
        self.run_main(input_path, "--fetch")
        self.assertEqual(self.calls, [])
        self.assertEqual(len(self.output()), 10_301)

    def test_whole_batch_failures_stay_pending_and_do_not_use_row_retries(self):
        input_path, _ = self.make_input(3)
        self.always_fail = True
        for _ in range(4):
            self.calls.clear()
            out = self.run_main(input_path, "--fetch")
            self.assertEqual([len(c) for c in self.calls], [3])
            ledger = self.ledger()
            self.assertEqual({r["retry_count"] for r in ledger}, {"0"})
            self.assertTrue(all(r["status"] == "failed" and r["match_type"] == "Batch_Error"
                                and r["source"] == gi.BATCH_ERROR_SOURCE for r in ledger))
            summary = json.loads(out.strip().splitlines()[-1])
            self.assertEqual((summary["failed_batches"], summary["failed_rows"]), (1, 3))
            self.assertIn("stays pending", ledger[0]["notes"])
        self.assertEqual(json.loads(gi.RECEIPT.read_text(encoding="utf-8"))["failed_batches"], 1)
        # A later successful request finishes the same rows without any set-aside.
        self.always_fail = False
        self.calls.clear()
        self.run_main(input_path, "--fetch")
        self.assertEqual([len(c) for c in self.calls], [3])
        self.assertEqual(collections.Counter(r["status"] for r in self.output()), {"ok": 3})
        self.assertEqual({r["retry_count"] for r in self.ledger()}, {"0"})

    def test_rows_that_fail_repeatedly_are_set_aside_after_three_attempts(self):
        input_path, rows = self.make_input(3)
        self.bad_rows = {rows[0]["geo_id"]}
        expected_calls = [[3], [1], [1]]
        for attempt in (1, 2, 3):
            self.calls.clear()
            self.run_main(input_path, "--fetch")
            self.assertEqual([len(c) for c in self.calls], expected_calls[attempt - 1])
            ledger = self.ledger()
            bad = next(r for r in ledger if r["geo_id"] == rows[0]["geo_id"])
            good = [r for r in ledger if r["geo_id"] != rows[0]["geo_id"]]
            self.assertEqual((bad["status"], bad["match_type"], bad["retry_count"]),
                             ("failed", "Row_Error", str(attempt)))
            self.assertTrue(all(r["status"] == "ok" for r in good))
        # After three failed attempts the rows are set aside and not requested again.
        self.calls.clear()
        self.run_main(input_path, "--fetch")
        self.assertEqual(self.calls, [])
        bad = next(r for r in self.ledger() if r["geo_id"] == rows[0]["geo_id"])
        self.assertEqual(bad["retry_count"], "3")
        self.assertEqual(collections.Counter(r["status"] for r in self.output()), {"ok": 2, "failed": 1})
        self.assertIn("set aside", bad["notes"])

    def test_rows_set_aside_for_a_batch_error_are_reset_to_pending(self):
        input_path, rows = self.make_input(2)
        old = []
        for row in rows:
            entry = {k: "" for k in gi.FIELDS}
            entry.update(geo_id=row["geo_id"], status="failed", match_type="Batch_Error",
                         geocoder="census", benchmark=gc.BENCHMARK, geocoded_at="",
                         notes="Census batch failed: old (attempt 3/3; set aside).")
            entry.update({k: row[k] for k in gi.ADDRESS})
            entry.update(source=gi.BATCH_ERROR_SOURCE, retry_count="3")
            old.append(entry)
        gi.write_csv(gi.LEDGER, gi.LEDGER_COLS, old)
        self.calls.clear()
        self.run_main(input_path, "--fetch")
        self.assertEqual([len(c) for c in self.calls], [2])
        self.assertEqual(collections.Counter(r["status"] for r in self.output()), {"ok": 2})
        self.assertEqual({(r["status"], r["retry_count"]) for r in self.ledger()}, {("ok", "0")})

    def test_pending_above_safety_cap_stops_with_a_clear_message(self):
        input_path, _ = self.make_input(3)
        with mock.patch.object(gi, "MAX_PENDING_ROWS", 2), \
                mock.patch.object(gi, "fetch", self.fake_fetch):
            with self.assertRaises(SystemExit) as raised:
                with mock.patch.object(sys, "argv", ["geocode_incremental.py", "--input", str(input_path), "--fetch"]):
                    gi.main()
        self.assertIn("safety cap of 2", str(raised.exception))
        self.assertEqual(self.calls, [])

    def run_main_rc(self, input_path, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(gi, "fetch", self.fake_fetch), \
                mock.patch.object(sys, "argv", ["geocode_incremental.py", "--input", str(input_path), *args]), \
                mock.patch("sys.stdout", out), \
                mock.patch("sys.stderr", err):
            rc = gi.main()
        return rc, out.getvalue(), err.getvalue()

    def test_first_ledger_write_failure_keeps_response_and_recovers_without_refetch(self):
        """Issue #246: checkpoint write OSError must not turn ok responses into Batch_Error or exit 0."""
        input_path, _ = self.make_input(2)
        ledger_before = gi.LEDGER.read_bytes()
        real_open = Path.open
        failed_once = False

        def fail_first_ledger_write(path_self, mode="r", *args, **kwargs):
            nonlocal failed_once
            if not failed_once and "w" in mode and (
                path_self == gi.LEDGER or path_self.name.startswith(f".{gi.LEDGER.name}.")
            ):
                failed_once = True
                raise OSError("transient ledger write error")
            return real_open(path_self, mode, *args, **kwargs)

        with mock.patch.object(Path, "open", fail_first_ledger_write):
            rc, _out, err = self.run_main_rc(input_path, "--fetch")

        self.assertNotEqual(rc, 0)
        self.assertIn("ledger", err.lower())
        self.assertEqual(gi.LEDGER.read_bytes(), ledger_before)
        self.assertEqual(self.ledger(), [])
        self.assertEqual([len(c) for c in self.calls], [2])

        # Recovery run reuses the verified archived response without re-calling Census.
        self.calls.clear()
        rc2, _out2, _err2 = self.run_main_rc(input_path, "--fetch")
        self.assertEqual(rc2, 0)
        self.assertEqual(self.calls, [])
        self.assertEqual(collections.Counter(r["status"] for r in self.ledger()), {"ok": 2})
        self.assertEqual(collections.Counter(r["status"] for r in self.output()), {"ok": 2})

    def test_interrupted_half_write_preserves_prior_ledger_and_cleans_temp_file(self):
        """Issue #246: an interrupted write must never truncate the existing ledger."""
        input_path_1, _ = self.make_input(1)
        self.run_main(input_path_1, "--fetch")
        prior_bytes = gi.LEDGER.read_bytes()
        self.assertEqual(len(self.ledger()), 1)

        input_path_2, _ = self.make_input(2)
        self.calls.clear()
        real_replace = os.replace

        def interrupt_ledger_replace(src, dst):
            if Path(dst) == gi.LEDGER:
                raise KeyboardInterrupt("simulated crash during ledger replace")
            return real_replace(src, dst)

        with mock.patch.object(gi.os, "replace", interrupt_ledger_replace):
            with self.assertRaises(KeyboardInterrupt):
                self.run_main_rc(input_path_2, "--fetch")

        self.assertEqual(gi.LEDGER.read_bytes(), prior_bytes)
        self.assertEqual(list(self.exports.glob("*.tmp")), [])
        self.assertEqual([len(c) for c in self.calls], [1])

        # Recovery run picks up the second row from its verified archive with 0 Census calls.
        self.calls.clear()
        rc, _out, _err = self.run_main_rc(input_path_2, "--fetch")
        self.assertEqual(rc, 0)
        self.assertEqual(self.calls, [])
        self.assertEqual(collections.Counter(r["status"] for r in self.ledger()), {"ok": 2})

    def test_multi_batch_checkpoint_failure_recovers_archived_batch_and_continues_next_batch(self):
        """Issue #246: batch 1 persists, batch 2 checkpoint fails, rerun recovers batch 2 and fetches batch 3."""
        input_path, _ = self.make_input(5)
        real_replace = os.replace
        ledger_replaces = 0

        def fail_second_ledger_checkpoint(src, dst):
            nonlocal ledger_replaces
            if Path(dst) == gi.LEDGER:
                ledger_replaces += 1
                if ledger_replaces == 2:
                    raise OSError("disk full on batch 2 checkpoint")
            return real_replace(src, dst)

        with mock.patch.object(gi, "BATCH_ROWS", 2), \
                mock.patch.object(gi.os, "replace", fail_second_ledger_checkpoint):
            rc, _out, err = self.run_main_rc(input_path, "--fetch")

        self.assertNotEqual(rc, 0)
        self.assertIn("disk full", err)
        # Batch 1 persisted intact; batch 2 was NOT recorded as Batch_Error.
        self.assertEqual(collections.Counter(r["status"] for r in self.ledger()), {"ok": 2})
        self.assertEqual([len(c) for c in self.calls], [2, 2])

        # Rerun recovers batch 2 from its archived response and fetches only batch 3 (1 row).
        self.calls.clear()
        with mock.patch.object(gi, "BATCH_ROWS", 2):
            rc2, _out2, _err2 = self.run_main_rc(input_path, "--fetch")
        self.assertEqual(rc2, 0)
        self.assertEqual([len(c) for c in self.calls], [1])
        self.assertEqual(collections.Counter(r["status"] for r in self.ledger()), {"ok": 5})
        self.assertEqual(collections.Counter(r["status"] for r in self.output()), {"ok": 5})

        # Corrupted archive hash must not be reused.
        input_path_extra, _ = self.make_input(6)
        raw_fake = self.history / "census_20990101T000000Z_raw.csv"
        raw_fake.write_text("tampered\n", encoding="utf-8")
        (self.history / "census_20990101T000000Z_meta.json").write_text(json.dumps({
            "input_sha256": gi.sha256(input_path_extra),
            "raw_sha256": "0" * 64,
            "geocoded_at": "2099-01-01T00:00:00+00:00",
        }), encoding="utf-8")
        self.calls.clear()
        rc3, _out3, _err3 = self.run_main_rc(input_path_extra, "--fetch")
        self.assertEqual(rc3, 0)
        self.assertEqual([len(c) for c in self.calls], [1])
        self.assertEqual(collections.Counter(r["status"] for r in self.output()), {"ok": 6})


if __name__ == "__main__":
    unittest.main()
