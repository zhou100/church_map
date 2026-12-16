"""Bulk Muse queue: ordering, exclusions, staggering and package sizing (synthetic data)."""
from __future__ import annotations

from pathlib import Path

from muse_handoff import build_bulk_queue as q


def row(cid, city="Metro City", state="NY", website="", phone="", address="",
        source="osm", external_id="", denomination="", name=None):
    return {"church_id": str(cid), "name": name or f"Church {cid}", "city": city,
            "state": state, "address": address, "website": website, "phone": phone,
            "source": source, "external_id": external_id, "denomination": denomination,
            "latitude": "", "longitude": ""}


def index_for(rank=1, city="Metro City", state="NY"):
    return {(city.lower(), state): (rank, f"Metro {rank}")}


def items_for(rows, index, sent=(), sample=(), i123=None, osm=None):
    return q.directory_items(rows, index, set(sent), set(sample), i123 or {}, osm or set())


def make_item(cid, rank=1, tier="2_website", host="", state="NY"):
    return {"kind": "verify", "church_id": str(cid), "rank": rank, "metro": f"Metro {rank}",
            "state": state, "tier": tier, "host": host,
            "reference_sha256": f"ref-{cid}", "row": row(cid), "i123": {}}


def test_tier_order_prefers_evidence():
    assert q.tier_of(row(1), {}, set()) == "5_no_website"
    assert q.tier_of(row(1, phone="555"), {}, set()) == "4_contact_or_osm"
    assert q.tier_of(row(1, website="https://www.facebook.com/x"), {}, set()) == "3_fb_lead"
    assert q.tier_of(row(1, website="https://church.org"), {}, set()) == "2_website"
    # an ambiguous #123 candidate with no website on record comes first
    assert q.tier_of(row(1), {"1": {"checker_verdict": "C2:address"}}, set()) == "1_i123"
    # an OSM minimum-profile match is evidence even with no phone or address
    assert q.tier_of(row(1), {}, {"1"}) == "4_contact_or_osm"


def test_exclusions_keep_muse_sent_and_sample_rows_out():
    rows = [row(1, source="muse"), row(2), row(3), row(4), row(5)]
    items = items_for(rows, index_for(), sent={"2"}, sample={"3", "4"})
    assert {i["church_id"] for i in items} == {"5"}
    # an ambiguous #123 sample row is queued in tier 1; plain sample rows are not
    items = items_for(rows, index_for(), sent={"2"}, sample={"3", "4"},
                      i123={"4": {"checker_verdict": "C6:x"}})
    assert {i["church_id"] for i in items} == {"4", "5"}


def test_stagger_round_robins_lanes_and_keeps_hosts_apart():
    items = []
    for cid in range(1, 7):
        items.append(make_item(cid, rank=1, host=f"h{cid}"))
    for cid in range(7, 13):
        items.append(make_item(cid, rank=2, host=f"h{cid}"))
    batches = q.stagger_batches(items, 3)
    # consecutive packages come from different metros
    assert {b[0]["rank"] for b in batches} == {1, 2}
    # every row appears exactly once
    seen = [i["church_id"] for b in batches for i in b]
    assert sorted(seen) == sorted(i["church_id"] for i in items)
    assert len(batches) == 4


def test_a_host_stays_in_one_package():
    items = [make_item(1, host="same"), make_item(2, host="same"),
             make_item(3, host="other"), make_item(4, host="third")]
    batches = q.stagger_batches(items, 2)
    where: dict[str, set] = {}
    for n, batch in enumerate(batches):
        for item in batch:
            where.setdefault(item["host"], set()).add(n)
    assert all(len(packages) == 1 for packages in where.values())
    assert sorted(i["church_id"] for b in batches for i in b) == ["1", "2", "3", "4"]


def test_packages_fill_to_the_max_size_and_never_below_the_minimum():
    items = [make_item(i, host="a") for i in range(1, 61)]
    items += [make_item(i, host="b") for i in range(61, 121)]
    items += [make_item(i, host="c") for i in range(121, 181)]
    batches = q.stagger_batches(items, size=150, min_size=100)
    assert [len(b) for b in batches] == [120, 60]
    assert sorted(i["church_id"] for b in batches for i in b) == sorted(i["church_id"] for i in items)


def test_plan_takes_top20_first_then_other_by_tier_and_caps_at_target():
    rows = [row(1, website="https://a.org")]
    rows += [row(10 + n, city="Elsewhere", state="TX", phone="555" if n < 5 else "") for n in range(10)]
    index = index_for(rank=1)
    plan = q.plan_queue(rows, index, set(), set(), {}, set(), target=4, reserved=0)
    chosen = plan["chosen"]
    assert len(chosen) == 4
    assert chosen[0]["rank"] == 1 and chosen[0]["tier"] == "2_website"
    # the national remainder is taken by tier: phone/address rows before bare rows
    assert [x["tier"] for x in chosen].count("2_website") == 1
    assert chosen[1]["tier"] == "4_contact_or_osm"


def test_remaining_places_are_ordered_by_church_count_then_long_tail():
    # The seed only ranks the top 20, so a bigger (state, city) group must come first and
    # the one-church towns last.
    rows = [row(n, city="Big Place", state="TX") for n in range(1, 8)]
    rows += [row(20 + n, city="Little Town", state="TX") for n in range(1, 3)]
    rows += [row(30, city="Big Place", state="TX")]
    items = items_for(rows, index_for(rank=1))
    ordered = q.ordered(items)
    assert ordered[0]["row"]["city"] == "Big Place"
    assert ordered[-1]["row"]["city"] == "Little Town"
    # a remaining-metro #123 candidate leads its own phase
    i123 = {str(30): {"checker_verdict": "C2:address", "candidate_urls": ["https://x.org"]}}
    plan = q.plan_queue([row(30, city="Big Place", state="TX")], index_for(rank=1),
                        set(), set(), i123, set(), target=10, reserved=0)
    assert [x["tier"] for x in plan["chosen"]] == ["1_i123"]


def test_a_tiny_tail_is_rebalanced_not_left_below_the_minimum():
    # 683 packages would be 682 x 150 + 24; the last three must be re-split to ~108 each.
    items = [make_item(i, host="") for i in range(1, 102325)]
    batches = q.stagger_batches(items, size=150, min_size=100)
    assert len(batches) == 683
    assert all(100 <= len(b) <= 150 for b in batches)
    assert sum(len(b) for b in batches) == len(items)
    # ordering is preserved, so the queue is still contiguous
    assert [i["church_id"] for b in batches for i in b] == [i["church_id"] for i in items]


def test_facebook_rows_are_a_separate_queue():
    rows = [row(1, website="https://www.facebook.com/page")]
    plan = q.plan_queue(rows, index_for(), set(), set(), {}, set(), target=10, reserved=0)
    assert plan["chosen"] == []
    assert [x["church_id"] for x in plan["fb"]] == ["1"]
    assert q.website_reading_for(plan["fb"][0]).startswith("known Facebook Page lead")
    # a Page URL never goes back into the recorded website
    assert q.reference_row(plan["fb"][0])["website"] == ""


def test_handling_uses_the_directory_denomination_as_a_hint_only():
    assert q.handling_of(row(1, denomination="Buddhist")) == "scope_check_only"
    assert q.handling_of(row(1, denomination="Latter-day Saints")) == "labeled_minimal"
    assert q.handling_of(row(1, denomination="Presbyterian")) == "full"


def test_host_and_facebook_normalisation():
    assert q.host_of("https://www.Example.org/path") == "example.org"
    assert q.host_of("") == ""
    assert q.is_facebook("https://m.facebook.com/x")
    assert not q.is_facebook("https://notfacebook.com/x")


def test_find_note_uses_the_v39_discovery_sources():
    note = q.FIND_NOTE
    assert "web search" in note and "denomination locators" in note and "IRS EO BMF" in note
    assert "churchfinder.com" in note and "church.oursweb.net" in note
    assert "must not be used" in note
    assert "directory sweep" not in note


def test_a_subject_goes_into_at_most_one_new_package_pool():
    used = {"CH-1"}
    rows = [
        {"subject_id": "CH-1", "name": "already used"},
        {"subject_id": "CH-2", "name": "first"},
        {"subject_id": "CH-2", "name": "same subject twice"},
        {"subject_id": "CH-3", "name": "different"},
    ]
    kept = q.drop_used_subjects(rows, used)
    assert [r["subject_id"] for r in kept] == ["CH-2", "CH-3"]
    assert used == {"CH-1", "CH-2", "CH-3"}


def _write_csv(path, header, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        f.write(",".join(header) + "\n")
        for row in rows:
            f.write(",".join(row) + "\n")


def test_queued_subjects_reads_registry_status_and_only_keeps_unfinished(tmp_path, monkeypatch):
    outbox = tmp_path / "outbox"
    _write_csv(outbox / "WP-0001" / "verify_input.csv", ["church_id"], [["1"]])
    _write_csv(outbox / "WP-0002" / "verify_input.csv", ["church_id"], [["2"]])
    _write_csv(outbox / "WP-0003" / "recheck_input.csv", ["candidate_ref"], [["C3"]])
    _write_csv(outbox / "WP-0004" / "recheck_input.csv", ["candidate_ref"], [["C4"]])
    registry = tmp_path / "registry"
    _write_csv(registry / "status.csv", ["wp_id", "state"], [
        ["WP-0001", "ingested"], ["WP-0002", "started"],
        ["WP-0003", "needs_fix"], ["WP-0004", "ingested"],
    ])
    monkeypatch.setenv("CHURCHMAP_REGISTRY_DIR", str(registry))
    status = q.load_status()
    assert set(status) == {"WP-0001", "WP-0002", "WP-0003", "WP-0004"}
    assert q.queued_subjects(outbox, status) == {"2", "C3"}


def test_load_status_falls_back_to_drive_when_registry_is_unset(tmp_path, monkeypatch):
    drive = tmp_path / "drive"
    _write_csv(drive / "status.csv", ["wp_id", "state"], [["WP-0009", "ingested"]])
    monkeypatch.delenv("CHURCHMAP_REGISTRY_DIR", raising=False)
    monkeypatch.setenv("CHURCHMAP_DRIVE", str(drive))
    monkeypatch.setattr(q, "OUTBOX", tmp_path / "empty-outbox")
    assert q.load_status()["WP-0009"]["state"] == "ingested"


def test_facebook_second_pass_text_does_not_loop():
    d = q._drive_sync_module()
    texts = (q.FB_NOTE, q.why_for(make_item(1, tier="3_fb_lead")), d.FB_RECHECK_TASK)
    for text in texts:
        low = text.casefold()
        assert "second pass" in low
        assert "do not write" in low and "facebook lead" in low
        assert "write `facebook lead` in notes and keep" not in low
    assert "open" in d.FB_RECHECK_TASK.casefold() and "page" in d.FB_RECHECK_TASK.casefold()


def test_facebook_second_pass_classification_uses_notes_or_known_page():
    row = {"candidate_ref": "C1"}
    assert q.is_facebook_second_pass(row, {}, {"C1": "Research note: facebook lead found."})
    assert q.is_facebook_second_pass(row, {"facebook_page_url": "https://facebook.com/x"}, {})
    assert q.is_facebook_second_pass(row, {"official_url": "https://www.facebook.com/x"}, {})
    assert not q.is_facebook_second_pass(row, {"official_url": "https://example.org"}, {"C1": "no dates"})


def test_twice_rechecked_without_new_only_excludes_unchanged_last_two(tmp_path):
    outbox, returns = tmp_path / "outbox", tmp_path / "returns"
    header = ["candidate_ref", "status"] + list(q.CANDIDATE_FACT_FIELDS)
    for wp in ("WP-0001", "WP-0002"):
        _write_csv(outbox / wp / "recheck_input.csv", header,
                   [["C1"] + [""] * (len(header) - 1), ["C2"] + [""] * (len(header) - 1),
                    ["C3"] + [""] * (len(header) - 1)] if wp == "WP-0001" else
                   [["C1"] + [""] * (len(header) - 1), ["C2"] + [""] * (len(header) - 1)])
    unchanged = ["C1", "unresolved"] + [""] * len(q.CANDIDATE_FACT_FIELDS)
    changed = ["C2", "unresolved", "9 New St"] + [""] * (len(q.CANDIDATE_FACT_FIELDS) - 1)
    _write_csv(returns / "new_candidates_WP0001.csv", header, [unchanged,
               ["C2", "unresolved"] + [""] * len(q.CANDIDATE_FACT_FIELDS),
               ["C3", "unresolved"] + [""] * len(q.CANDIDATE_FACT_FIELDS)])
    _write_csv(returns / "new_candidates_WP0002.csv", header, [unchanged, changed,
               ["C3", "unresolved"] + [""] * len(q.CANDIDATE_FACT_FIELDS)])
    status = {"WP-0001": {"state": "ingested"}, "WP-0002": {"state": "ingested"}}
    rows = [{"candidate_ref": "C1"}, {"candidate_ref": "C2"}, {"candidate_ref": "C3"}]
    excluded, report = q.twice_rechecked_without_new(rows, status, outbox, [returns])
    assert excluded == {"C1"}
    assert report == {"excluded": 1, "all_rounds_nothing": 1}
