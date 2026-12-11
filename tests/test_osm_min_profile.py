"""OSM minimum profile (#133): matcher, field mapping, plan/report, review,
website gating and denomination defaults. Pure tests, no database or OSM file."""
from __future__ import annotations

import json

import pytest

from backend.demand_priority import Metro
from backend.denomination_defaults import defaults_for, family_for
from backend.osm.fields import clean_phone, clean_website, plan_fills
from backend.osm.match import (
    DEFAULT_THRESHOLD,
    OsmIndex,
    anchor_node_id,
    distance_factor,
    match_church,
    name_conflict,
    name_similarity,
    resolve_shared_elements,
)
from scripts import osm_min_profile as omp

# ~ metres per degree of latitude; longitude offsets near 40N are ~0.766 of that.
LAT0, LON0 = 40.0, -75.0
M = 1 / 111_195.0


def el(osm_type, osm_id, name, dlat_m=0.0, dlon_m=0.0, **tags):
    return {"osm_type": osm_type, "osm_id": osm_id, "lat": LAT0 + dlat_m * M,
            "lon": LON0 + dlon_m * M / 0.766, "version": 3, "timestamp": "2026-01-02T00:00:00Z",
            "extract": "x-latest.osm.pbf", "extract_timestamp": "2026-12-09T21:20:55Z",
            "tags": {"name": name, "amenity": "place_of_worship", "religion": "christian", **tags}}


def church(cid=1, name="Grace Baptist Church", external_id=None, **values):
    return {"church_id": cid, "name": name, "latitude": LAT0, "longitude": LON0,
            "external_id": external_id, "metro_rank": 1, "state": "PA", **values}


# --- names -------------------------------------------------------------------

@pytest.mark.parametrize("a,b", [
    ("St. Mary's Catholic Church", "Saint Marys Catholic Church"),
    ("First Baptist Church", "1st Baptist Church"),
    ("Mt Zion AME Church", "Mount Zion African Methodist Episcopal Church"),
    ("The Church of St. John", "St John Church"),
])
def test_abbreviations_and_word_order_match(a, b):
    assert name_similarity(a, b) >= 0.9
    assert not name_conflict(a, b)


@pytest.mark.parametrize("a,b", [
    ("First Baptist Church", "First Presbyterian Church"),
    ("First Baptist Church", "Second Baptist Church"),
    ("Grace Lutheran Church", "Grace Methodist Church"),
])
def test_conflicting_denomination_or_ordinal_is_a_conflict(a, b):
    assert name_conflict(a, b)


def test_different_saints_are_dissimilar():
    assert name_similarity("St Mary Church", "St Joseph Church") < 0.7


def test_distance_factor_bounds():
    assert distance_factor(10) == 1.0
    assert distance_factor(75) == 1.0
    assert distance_factor(250) == pytest.approx(0.75)
    assert distance_factor(251) == 0.0


def test_anchor_node_id_only_reads_the_v1_shape():
    assert anchor_node_id("osm:123") == 123
    assert anchor_node_id("WP12-001") is None
    assert anchor_node_id(None) is None


# --- matching ----------------------------------------------------------------

def test_id_anchor_wins_when_the_name_still_agrees():
    idx = OsmIndex([el("node", 77, "Grace Baptist Church", 300), el("way", 5, "Grace Baptist", 10)])
    m = match_church(church(external_id="osm:77"), idx)
    assert m.matched and m.method == "id_anchor" and m.element["osm_id"] == 77
    assert m.confidence >= 0.97


def test_retagged_anchor_node_falls_back_to_spatial():
    # The node id now carries another congregation's name: not an identity.
    idx = OsmIndex([el("node", 77, "Iglesia Nueva Vida", 5), el("way", 5, "Grace Baptist Church", 30)])
    m = match_church(church(external_id="osm:77"), idx)
    assert m.matched and m.method == "spatial" and m.element["osm_type"] == "way"


def test_spatial_match_needs_name_and_distance():
    near = OsmIndex([el("way", 5, "Grace Baptist Church", 60)])
    assert match_church(church(), near).matched
    far = OsmIndex([el("way", 5, "Grace Baptist Church", 240)])
    m = match_church(church(), far)
    assert m.status == "below_threshold" and m.confidence < DEFAULT_THRESHOLD


def test_subset_names_need_two_shared_words_and_proximity_to_match_spatially():
    one_word = OsmIndex([el("way", 5, "Grace Church", 30)])
    assert not match_church(church(name="Grace Community Church"), one_word).matched
    two_words = OsmIndex([el("way", 5, "Geneva Presbyterian Church", 20)])
    assert match_church(church(name="Geneva United Presbyterian Church"), two_words).matched
    farther = OsmIndex([el("way", 5, "Geneva Presbyterian Church", 160)])
    assert not match_church(church(name="Geneva United Presbyterian Church"), farther).matched


def test_anchor_renamed_for_a_similar_but_different_congregation_is_refused():
    # Same node id, a different congregation's name: neither anchor nor spatial.
    idx = OsmIndex([el("node", 77, "Bethel Lutheran Church", 0)])
    m = match_church(church(name="Bethany Lutheran Church", external_id="osm:77"), idx)
    assert not m.matched
    # A name that only grew keeps the anchor.
    idx = OsmIndex([el("node", 78, "Grace Memorial Episcopal Church", 0)])
    assert match_church(church(name="Grace Church", external_id="osm:78"), idx).method == "id_anchor"


def test_conflicting_neighbour_is_never_a_candidate():
    idx = OsmIndex([el("node", 9, "First Presbyterian Church", 5)])
    assert match_church(church(name="First Baptist Church"), idx).status == "no_candidate"


def test_two_similar_places_are_ambiguous():
    # Same name, same distance, 180 m apart: two congregations, not one place.
    idx = OsmIndex([el("node", 1, "Grace Church", 90), el("node", 2, "Grace Church", -90)])
    m = match_church(church(name="Grace Church"), idx)
    assert m.status == "ambiguous"


def test_node_and_building_of_one_church_are_not_ambiguous():
    idx = OsmIndex([el("node", 1, "Grace Baptist Church", 10),
                    el("way", 2, "Grace Baptist Church", 25, phone="+1 215 555 0100")])
    m = match_church(church(), idx)
    assert m.matched


def test_no_coordinates_never_matches():
    idx = OsmIndex([el("node", 1, "Grace Baptist Church")])
    assert match_church({**church(), "latitude": None}, idx).status == "no_candidate"


def test_shared_element_keeps_only_the_single_anchored_row():
    idx = OsmIndex([el("node", 77, "Grace Baptist Church", 5)])
    a = match_church(church(1, external_id="osm:77"), idx)
    b = match_church(church(2), idx)
    resolved, demoted = resolve_shared_elements([a, b])
    assert [m.status for m in resolved] == ["matched", "shared_element"] and demoted == 1
    c = match_church(church(3), idx)
    resolved, demoted = resolve_shared_elements([b, c])
    assert [m.status for m in resolved] == ["shared_element", "shared_element"] and demoted == 2


# --- fields ------------------------------------------------------------------

def test_fills_only_empty_fields_and_names_the_tag():
    element = el("way", 5, "Grace", **{"phone": "+1 215 555 0100", "addr:housenumber": "12",
                                       "addr:street": "Elm Street", "service_times": "Su 10:00",
                                       "denomination": "baptist", "wheelchair": "limited",
                                       "opening_hours": "Mo-Fr 09:00-17:00"})
    planned = plan_fills(church(phone="215-555-9999", address=" ", denomination=None), element)
    got = {f["field"]: (f["value"], f["tag"]) for f in planned["fills"]}
    assert got == {
        "street": ("12 Elm Street", "addr:street"),
        "service_times": ("Su 10:00", "service_times"),
        "opening_hours": ("Mo-Fr 09:00-17:00", "opening_hours"),
        "denomination": ("Baptist", "denomination"),
        "wheelchair": ("limited", "wheelchair"),
    }
    assert planned["skipped"] == {"phone": "already_set"}


def test_generic_christian_is_reported_not_overwritten():
    planned = plan_fills(church(denomination="Christian"), el("node", 1, "G", denomination="methodist"))
    assert "denomination" not in {f["field"] for f in planned["fills"]}
    assert planned["generic_denomination_upgrade"] is True


def test_street_withheld_when_element_address_disagrees():
    element = el("node", 1, "G", **{"addr:street": "Elm St", "addr:state": "NJ"})
    planned = plan_fills(church(state="PA"), element)
    assert planned["fills"] == [] and planned["skipped"] == {"street": "state_mismatch"}
    element = el("node", 1, "G", **{"addr:street": "Elm St", "addr:postcode": "19104"})
    assert plan_fills(church(zip_code="19103"), element)["skipped"] == {"street": "postcode_mismatch"}


def test_website_is_gated_and_social_urls_never_proposed():
    planned = plan_fills(church(), el("node", 1, "G", website="gracebaptist.example.org"))
    assert planned["fills"] == [{"field": "website", "column": "website", "gated": True,
                                 "value": "https://gracebaptist.example.org", "tag": "website"}]
    assert clean_website({"website": "https://www.facebook.com/grace"}) is None
    assert clean_website({"contact:website": "not a url"}) is None


def test_phone_needs_ten_digits_and_takes_the_first():
    assert clean_phone({"phone": "+1 215 555 0100;+1 215 555 0101"}) == "+1 215 555 0100"
    assert clean_phone({"phone": "555-0100"}) is None


def test_non_christian_element_never_fills_denomination():
    element = el("node", 1, "G", denomination="baptist")
    element["tags"]["religion"] = "muslim"
    assert plan_fills(church(), element)["fills"] == []


# --- plan, report, review, apply helpers ------------------------------------

METROS = [Metro("phl", "Philadelphia", 1, {"PA": ("philadelphia",)}),
          Metro("bos", "Boston", 2, {"MA": ("boston",)})]


def _plan():
    idx = OsmIndex([el("node", 77, "Grace Baptist Church", 5, phone="+1 215 555 0100",
                       website="https://grace.example.org"),
                    el("way", 8, "Hope Chapel", 20, 300, **{"service_times": "Su 9:00"})])
    rows = [church(1, external_id="osm:77"),
            {**church(2, name="Hope Chapel"), "longitude": LON0 + 300 * M / 0.766},
            {**church(3, name="Nowhere Church"), "latitude": LAT0 + 0.5, "metro_rank": 2}]
    return omp.build_plan(rows, idx, METROS)


def test_plan_and_summary_count_per_metro_without_private_values():
    plan = _plan()
    summary = omp.summarize(plan, METROS)
    phl, bos = summary["metros"]
    assert (phl["churches"], phl["matched"], phl["method"]) == (2, 2, {"id_anchor": 1, "spatial": 1})
    assert phl["fillable"]["phone"] == 1 and phl["fillable"]["website"] == 1
    assert phl["fillable"]["hours_or_service_times"] == 1
    assert (bos["churches"], bos["matched"], bos["match_rate"]) == (1, 0, 0.0)
    report = omp.render_report(summary, {"observed_at": "t", "threshold": 0.85})
    for private in ("Grace", "Hope", "555", "example.org"):
        assert private not in report
        assert private not in json.dumps(summary)


def test_review_sample_is_stratified_and_deterministic():
    plan = _plan()
    a = omp.select_review(plan, per_stratum=1, seed=1)
    assert sorted((r["metro"], r["method"]) for r in a) == [("phl", "id_anchor"), ("phl", "spatial")]
    assert a == omp.select_review(plan, per_stratum=1, seed=1)
    assert all(r["verdict"] is None for r in a)


def test_review_summary_counts_uncertain_against_precision():
    reviews = ([{"method": "id_anchor", "verdict": "true_positive"}] * 48
               + [{"method": "spatial", "verdict": "false_positive", "error_type": "wrong_church"}]
               + [{"method": "spatial", "verdict": "uncertain"}])
    out = omp.review_summary(reviews)
    assert out["overall"]["reviewed"] == 50 and out["overall"]["precision"] == pytest.approx(0.96)
    assert out["overall"]["error_types"] == {"wrong_church": 1}
    assert out["meets_target"] is True
    lo, hi = out["overall"]["wilson95"]
    assert lo < 0.96 < hi


def test_apply_writes_websites_only_after_a_same_host_identity_match():
    plan = _plan()
    fills, withheld = omp.fills_for_apply(plan, "phl", min_confidence=0.85, websites_ok=set())
    assert "website" not in {f["field"] for f in fills}
    assert withheld == {"website:identity_unconfirmed": 1}
    ok, counts = omp.confirmed_websites(
        [{"church_id": 1, "checker_verdict": "match", "selected_url": "https://www.grace.example.org/"}], plan)
    assert ok == {1} and counts["match"] == 1
    fills, withheld = omp.fills_for_apply(plan, "phl", min_confidence=0.85, websites_ok=ok)
    web = [f for f in fills if f["field"] == "website"]
    assert web and web[0]["osm_type"] == "node" and web[0]["osm_id"] == 77
    assert web[0]["match_method"] == "id_anchor" and not withheld
    other, counts = omp.confirmed_websites(
        [{"church_id": 1, "checker_verdict": "match", "selected_url": "https://elsewhere.example.net/"}], plan)
    assert other == set() and counts["match_other_host"] == 1


def test_generic_denomination_upgrade_never_reaches_apply():
    # Owner decision (#133): an existing denomination, even generic "Christian",
    # is never overwritten; the upgrade is only counted in the report.
    idx = OsmIndex([el("node", 77, "Grace Baptist Church", 5, denomination="baptist")])
    plan = omp.build_plan([church(1, external_id="osm:77", denomination="Christian")], idx, METROS)
    assert plan[0]["generic_denomination_upgrade"] is True
    fills, _ = omp.fills_for_apply(plan, "phl", min_confidence=0.85, websites_ok=set())
    assert "denomination" not in {f["field"] for f in fills}
    assert omp.summarize(plan, METROS)["total"]["generic_denomination_upgrade"] == 1


def test_diff_skips_fields_set_since_the_plan():
    fills = [{"church_id": 1, "field": "phone"}, {"church_id": 1, "field": "street"},
             {"church_id": 9, "field": "phone"}]
    diff = omp.diff_against_current(fills, {1: {"phone": "x", "address": None}})
    assert diff == {"phone:now_set_skip": 1, "street:would_write": 1, "phone:church_missing_skip": 1}


def test_apply_requires_a_top_20_metro(tmp_path, capsys):
    plan = tmp_path / "plan.jsonl"
    plan.write_text("")
    assert omp.main(["apply", "--plan", str(plan), "--metro", "nowhere"]) == 1
    assert "top-20" in capsys.readouterr().err


# --- denomination defaults ---------------------------------------------------

@pytest.mark.parametrize("label,family", [
    ("Baptist", "baptist"), ("Southern Baptist", "baptist"), ("Roman Catholic", "catholic"),
    ("African Methodist Episcopal Zion", "methodist"), ("Episcopal", "anglican"),
    ("Church of God in Christ", "pentecostal"), ("Church of Christ", "church_of_christ"),
    ("United Church Of Christ", "ucc"), ("Greek Orthodox", "orthodox"),
    ("Evangelical Lutheran", "lutheran"), ("Seventh-day Adventist", "adventist"),
])
def test_denomination_families(label, family):
    assert family_for(label)["key"] == family


@pytest.mark.parametrize("label", ["Christian", "Protestant", "Evangelical", "Jewish", "Reform",
                                   "Christ Scientist", "Mormon", "Armenian Apostolic", "", None,
                                   "Latter-Day Saints", "Church of Jesus Christ of Latter-day Saints",
                                   "Jehovahs Witness", "Jehovah's Witnesses",
                                   # Not under the Pope: never the Catholic block.
                                   "Anglo-Catholic", "Liberal Catholic",
                                   "Independent Catholic", "Old Catholic", "Polish National Catholic",
                                   "Holy Apostolic Catholic Assyrian Church of the East",
                                   # Oriental, not Eastern, Orthodox.
                                   "Coptic Orthodox", "Syriac Orthodox", "Malankara Orthodox Syrian",
                                   "Armenian Orthodox", "Ethiopian Orthodox Tewahedo",
                                   # An association, not an independent congregation.
                                   "Vineyard"])
def test_unknown_or_unmapped_labels_have_no_defaults(label):
    assert family_for(label) is None


@pytest.mark.parametrize("label,family", [
    ("Ukrainian Catholic", "catholic"), ("Chaldean Catholic", "catholic"),
    ("Antiochian Orthodox", "orthodox"), ("Orthodox Church in America", "orthodox"),
    ("Orthodox Presbyterian", "presbyterian"), ("Reformed Episcopal", "anglican"),
    ("Anglican Catholic", "anglican"),
    ("United Pentecostal Church International", "pentecostal"), ("Apostolic", "pentecostal"),
    ("Lutheran Church Missouri Synod", "lutheran"), ("Methodist Episcopal", "methodist"),
])
def test_major_tradition_variants_reach_the_right_family(label, family):
    assert family_for(label)["key"] == family


def test_prerender_feed_carries_osm_sources_for_attribution():
    """Static profiles show address/website/denomination too, so they need the
    same per-field OSM credit as the live page (ODbL)."""
    import asyncio
    from backend.db.repository import ChurchRepository
    from backend.routers import churches as router_mod

    class Cur:
        sql = ""
        async def __aenter__(self): return self
        async def __aexit__(self, *exc): return None
        async def execute(self, sql, params): Cur.sql = sql
        async def fetchall(self): return []

    class Con:
        def cursor(self, **_): return Cur()

    asyncio.run(ChurchRepository(Con()).list_prerender_profiles(5, 0))
    assert "osm_fills" in Cur.sql and "AS osm_sources" in Cur.sql
    row = {"id": 7, "name": "Grace", "address": "12 Elm St",
           "osm_sources": {"street": {"osm_type": "way", "osm_id": 42}}}
    church = router_mod._row_to_prerender_church(row)
    assert church["osm_sources"]["street"]["osm_url"] == "https://www.openstreetmap.org/way/42"
    assert router_mod._row_to_prerender_church({"id": 8, "name": "X"})["osm_sources"] == {}


def test_defaults_prefer_verified_tradition_and_are_labelled_as_inference():
    block = defaults_for({"denomination": "Christian", "display_tradition": "Presbyterian"})
    assert block["family"] == "presbyterian" and block["basis"] == "Inferred from denomination"
    assert block["from_denomination"] == "Presbyterian" and block["traits"]
    assert defaults_for({"denomination": None, "extracted_denomination": "Baptist"}) is None
