"""Offline safety tests: python -m unittest discover -s analytics/scripts -p test_geocode_census.py.

State fixtures are rectangles around real states, so every test is hermetic; the
production path loads the Census boundary file instead (test_state_boundaries.py
exercises that parser on a synthetic shapefile).
"""
import unittest

from geocode_census import (assess_street, classify, distance_m, expected_county,
                            state_code, street_key, validate_clusters)
from state_boundaries import BoundaryError, StateBoundaries

# Rough rectangles, not survey boundaries: enough to put a test point on the
# correct side of a state line without network access.
STATE_BOXES = {
    "CA": [[(-124.5, 32.4), (-114.1, 32.4), (-114.1, 42.1), (-124.5, 42.1), (-124.5, 32.4)]],
    "NV": [[(-120.0, 35.0), (-114.0, 35.0), (-114.0, 42.0), (-120.0, 42.0), (-120.0, 35.0)]],
    "CO": [[(-109.1, 37.0), (-102.0, 37.0), (-102.0, 41.0), (-109.1, 41.0), (-109.1, 37.0)]],
    "NY": [[(-79.8, 40.5), (-71.8, 40.5), (-71.8, 45.0), (-79.8, 45.0), (-79.8, 40.5)]],
    "AZ": [[(-114.9, 31.3), (-109.0, 31.3), (-109.0, 37.0), (-114.9, 37.0), (-114.9, 31.3)]],
}
BOUNDARIES = StateBoundaries.from_rings(STATE_BOXES)


class UnavailableBoundaries:
    def contains(self, state, lat, lon):
        raise BoundaryError("boundary file not cached and fetching disabled")


def source(**overrides):
    row = dict(geo_id="candidate:test", street="137 Dempsey Road", city="Milpitas",
               state="CA", zip="95035", current_lat="", current_lon="")
    row.update(overrides)
    return row


def response(match="Exact", address="137 DEMPSEY RD, MILPITAS, CA, 95035", county="085",
             state_fips="06", coords="-121.885959,37.432342", line="1234", side="L"):
    return ["candidate:test", f"{address}", "Match", match, address, coords,
            line, side, state_fips, county, "123456", "1001"]


def accepted(row=None, raw=None):
    return classify(row or source(), raw or response(), "now", boundaries=BOUNDARIES)


class CensusSafetyTests(unittest.TestCase):
    def test_wrong_street_and_suffix_always_fail(self):
        for matched in ("101 Del Monte Ave, Los Altos, CA, 94022", "101 El Monte Ct, Los Altos, CA, 94022"):
            self.assertEqual(assess_street(matched, "101 N El Monte Ave", direction_proven=True)[0], "failed")

    def test_direction_only_requires_explicit_range_proof(self):
        matched = "1870 WINCHESTER BLVD, CAMPBELL, CA, 95008"
        self.assertEqual(assess_street(matched, "1870 S Winchester Blvd")[0], "needs_review")
        self.assertEqual(assess_street(matched, "1870 S Winchester Blvd", direction_proven=True)[0], "ok")

    def test_post_direction_contradiction_is_withheld(self):
        # street_key stops at the suffix, so NW vs SE or N vs S after Ave/St must not slip through.
        for matched, street in (
            ("1600 PENNSYLVANIA AVE SE, WASHINGTON, DC, 20003", "1600 Pennsylvania Ave NW"),
            ("100 MAIN ST S, MINNEAPOLIS, MN, 55401", "100 Main St N"),
            ("100 MAIN ST S, TRACY, CA, 95376", "100 N Main St"),
        ):
            with self.subTest(matched=matched, street=street):
                status, note = assess_street(matched, street)
                self.assertEqual(status, "needs_review")
                self.assertIn("Direction contradiction", note)

    def test_post_direction_omission_requires_range_proof(self):
        for matched, street in (
            ("100 MAIN ST, WASHINGTON, DC, 20001", "100 Main St NW"),
            ("100 MAIN ST NW, WASHINGTON, DC, 20001", "100 Main St"),
            ("100 MAIN ST, PORTLAND, OR, 97201", "100 NW Main St"),
            ("100 NW MAIN ST, PORTLAND, OR, 97201", "100 Main St"),
        ):
            with self.subTest(matched=matched, street=street):
                status, note = assess_street(matched, street)
                self.assertEqual(status, "needs_review")
                self.assertIn("Direction-only difference", note)
                self.assertEqual(assess_street(matched, street, direction_proven=True)[0], "ok")

    def test_matching_post_direction_and_direction_named_streets(self):
        self.assertEqual(
            assess_street("1600 PENNSYLVANIA AVE NW, WASHINGTON, DC, 20006", "1600 Pennsylvania Ave NW")[0],
            "ok",
        )
        self.assertEqual(assess_street("100 WEST ST, NEW YORK, NY, 10006", "100 West St")[0], "ok")
        # Direction word IS the street name: West St vs East St is a different street, not direction-only.
        self.assertEqual(assess_street("100 EAST ST, NEW YORK, NY, 10006", "100 West St")[0], "failed")

    def test_blank_city_and_whitespace_zip_fail_closed(self):
        row = source(city="", zip="   ")
        out = accepted(row, response(address="137 DEMPSEY RD, MILPITAS, CA, 95035"))
        self.assertEqual(out["status"], "needs_review")
        self.assertIn("city is missing", out["notes"])
        # Malformed matched address with no city must not match a blank input city.
        out_malformed = accepted(source(city="", zip=""), response(address="137 DEMPSEY RD"))
        self.assertEqual(out_malformed["status"], "needs_review")
        self.assertIn("city is missing", out_malformed["notes"])

    def test_shared_validator_handles_name_abbreviations(self):
        self.assertEqual(assess_street("10 ST LAWRENCE AVE, TEST CITY, CA", "10 Saint Lawrence Avenue")[0], "ok")

    def test_tie_does_not_choose_coordinates(self):
        out = classify(source(), ["candidate:test", "address", "Tie"], "now", boundaries=BOUNDARIES)
        self.assertEqual((out["status"], out["match_type"], out["latitude"]), ("needs_review", "Tie", ""))

    def test_no_match_is_failed(self):
        out = classify(source(), ["candidate:test", "address", "No_Match"], "now", boundaries=BOUNDARIES)
        self.assertEqual((out["status"], out["match_type"], out["longitude"]), ("failed", "No_Match", ""))

    def test_exact_with_wrong_house_number_is_withheld(self):
        out = accepted(raw=response(address="138 DEMPSEY RD, MILPITAS, CA, 95035"))
        self.assertEqual(out["status"], "failed")
        self.assertEqual(out["latitude"], "")

    def test_non_exact_same_street_is_accepted(self):
        self.assertEqual(accepted(raw=response(match="Non_Exact"))["status"], "ok")

    def test_wrong_county_is_withheld(self):
        self.assertEqual(accepted(raw=response(county="081"))["status"], "needs_review")

    def test_unknown_city_without_zip_or_city_proof_fails_closed(self):
        row = source()
        row["city"] = "Unknown City"
        row["zip"] = ""
        self.assertEqual(accepted(row, response())["status"], "needs_review")
        row["zip"] = "95036"
        self.assertEqual(accepted(row, response())["status"], "needs_review")

    def test_unknown_county_city_without_zip_accepted_on_same_city(self):
        row = source()
        row["city"] = "Petaluma"
        row["zip"] = ""
        out = accepted(row, response(address="137 DEMPSEY RD, PETALUMA, CA, 94954", county="097"))
        self.assertEqual(out["status"], "ok")
        self.assertIn("Census city PETALUMA equals input city", out["notes"])

    def test_state_must_be_recognised(self):
        row = source()
        row["state"] = "XX"
        out = accepted(row)
        self.assertEqual(out["status"], "needs_review")
        self.assertIn("not a recognized USPS code", out["notes"])

    def test_missing_state_is_withheld(self):
        row = source()
        row["state"] = ""
        out = accepted(row)
        self.assertEqual(out["status"], "needs_review")
        self.assertIn("missing or not a recognized USPS code", out["notes"])

    def test_unknown_city_accepted_on_matching_zip(self):
        row = source()
        row["city"] = "Unknown City"
        out = accepted(row)
        self.assertEqual(out["status"], "ok")
        self.assertIn("Census ZIP 95035 equals input ZIP", out["notes"])

    def test_out_of_state_pin_is_withheld(self):
        # The matched address text still says CA, so only the boundary file catches this.
        out = accepted(raw=response(coords="-104.990000,39.740000"))
        self.assertEqual(out["status"], "needs_review")
        self.assertIn("outside the stated state CA", out["notes"])

    def test_census_state_fips_disagreement_is_withheld(self):
        out = accepted(raw=response(state_fips="32"))
        self.assertEqual(out["status"], "needs_review")
        self.assertIn("Census state FIPS 32 differs from stated CA", out["notes"])

    def test_zip_centroid_is_withheld(self):
        # A ZIP or city centroid has no house number and no TIGER segment.
        out = accepted(raw=response(address="MILPITAS, CA, 95035", line="", side=""))
        self.assertEqual(out["status"], "failed")
        self.assertEqual(out["latitude"], "")

    def test_city_centroid_is_withheld(self):
        out = accepted(raw=response(address="SAN JOSE, CA, 95035", line="", side=""))
        self.assertEqual(out["status"], "failed")
        self.assertEqual(out["latitude"], "")

    def test_mismatched_zip_is_withheld(self):
        out = accepted(raw=response(address="137 DEMPSEY RD, MILPITAS, CA, 95036"))
        self.assertEqual(out["status"], "needs_review")
        self.assertIn("Census ZIP 95036 differs from input ZIP 95035", out["notes"])

    def test_several_states_are_accepted_under_the_same_rules(self):
        cases = [
            dict(street="100 Main Street", city="Reno", state="NV", zip="89501",
                 address="100 MAIN ST, RENO, NV, 89501", county="031", fips="32",
                 coords="-119.813800,39.529600"),
            dict(street="200 Broadway", city="Denver", state="CO", zip="80203",
                 address="200 BROADWAY, DENVER, CO, 80203", county="031", fips="08",
                 coords="-104.987600,39.731000"),
            dict(street="350 5th Avenue", city="New York", state="NY", zip="10118",
                 address="350 5TH AVE, NEW YORK, NY, 10118", county="061", fips="36",
                 coords="-73.985700,40.748400"),
        ]
        for case in cases:
            with self.subTest(state=case["state"]):
                row = source(street=case["street"], city=case["city"], state=case["state"], zip=case["zip"])
                out = accepted(row, response(address=case["address"], county=case["county"],
                                             state_fips=case["fips"], coords=case["coords"]))
                self.assertEqual(out["status"], "ok", out["notes"])

    def test_county_checks_only_where_an_expected_county_is_held(self):
        # Nevada: no expected county, so an odd Census county is not a failure
        # as long as ZIP, state boundary and street hold.
        row = source(street="100 Main Street", city="Reno", state="NV", zip="89501")
        out = accepted(row, response(address="100 MAIN ST, RENO, NV, 89501", county="999",
                                     state_fips="32", coords="-119.813800,39.529600"))
        self.assertEqual(out["status"], "ok", out["notes"])
        self.assertIn("no expected county held", out["notes"])
        self.assertIsNone(expected_county("NV", "Milpitas"))
        self.assertEqual(expected_county("CA", "Milpitas"), ("06", "085"))

    def test_state_boundary_evidence_unavailable_fails_closed(self):
        out = classify(source(), response(), "now", boundaries=UnavailableBoundaries())
        self.assertEqual(out["status"], "needs_review")
        self.assertIn("State boundary check could not be evaluated", out["notes"])

    def test_missing_segment_evidence_is_withheld(self):
        for kwargs in ({"line": ""}, {"side": ""}):
            with self.subTest(kwargs=kwargs):
                out = accepted(raw=response(**kwargs))
                self.assertEqual(out["status"], "needs_review")
                self.assertEqual(out["longitude"], "")

    def test_different_address_collision_withheld_for_both(self):
        rows = {"a": source(), "b": source()}
        rows["b"]["street"] = "139 Dempsey Road"
        output = [{"geo_id": key, "status": "ok", "latitude": "37.432342", "longitude": "-121.885959"} for key in rows]
        self.assertEqual(validate_clusters(output, rows), [])
        self.assertTrue(all(o["status"] == "needs_review" and o["latitude"] == "" for o in output))

    def test_allowed_dempsey_normalization(self):
        self.assertEqual(street_key("137 Dempsey Road"), street_key("137 Dempsey Rd"))
        rows = {"candidate:D-107": source(), "candidate:CN-014": source()}
        rows["candidate:D-107"]["street"] = "137 Dempsey Rd"
        output = [{"geo_id": key, "status": "ok", "latitude": "37.432342", "longitude": "-121.885959"} for key in rows]
        self.assertEqual(len(validate_clusters(output, rows)), 1)
        self.assertTrue(all(o["status"] == "ok" for o in output))

    def test_direction_not_discarded(self):
        self.assertNotEqual(street_key("137 N Dempsey Rd"), street_key("137 Dempsey Rd"))
        self.assertEqual(street_key("137 North Dempsey Road"), street_key("137 N Dempsey Rd"))

    def test_distance_is_meters(self):
        self.assertEqual(distance_m(37, -122, 37, -122), 0)
        self.assertAlmostEqual(distance_m(0, 0, 0, 1), 111195.08, places=1)

    def test_state_code_normalisation(self):
        self.assertEqual(state_code(" ca "), "CA")
        self.assertIsNone(state_code("California"))
        self.assertIsNone(state_code(None))


if __name__ == "__main__":
    unittest.main()
