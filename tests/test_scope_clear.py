from datetime import datetime, timezone
import csv

import pytest

from scripts import scope_clear as sc
from muse_handoff.mac import intake_counts
from scripts.publish_approved import BLOCKING, section
from scripts.publish_gate import evaluate


def current(**overrides):
    return {
        "church_id": 101,
        "name": "Example Church",
        "address": "10 Sample Street",
        "city": "Sampleton",
        "state": "CA",
        "zip_code": "94000",
        "phone": "555-010-0100",
        "website": "https://example.org/",
        "scope_status": None,
        **overrides,
    }


def evidence(**overrides):
    return {
        "entity_type": "business",
        "muse_status": "active",
        "status_source_url": "https://example.org/about",
        "status_source_type": "own_site",
        "address_source_url": "",
        "address_source_type": "",
        "duplicate_of_church_id": None,
        "current_name": "Example Church",
        "street_address": "10 Sample Street",
        "phone": "555-010-0100",
        "official_url": "https://example.org/",
        "notes": "Own site gives the address and a dated Sunday service.",
        **overrides,
    }


def hidden_entry(church_id=101, label="not_a_congregation", old=""):
    return {
        "kind": "update",
        "subject": str(church_id),
        "church_id": church_id,
        "changes": [("scope_status", "fill" if not old else "replace", old, label)],
        "row": {"scope_status": label},
        "current": current(church_id=church_id, scope_status=old or None),
    }


def test_settled_and_notes_and_primary_source_criteria():
    assert sc.is_clear(evidence(), "not_a_congregation", current())
    assert sc.is_clear(evidence(muse_status="closed"), "out_of_scope", current())
    assert not sc.is_clear(evidence(muse_status="unresolved"), "out_of_scope", current())
    assert not sc.is_clear(evidence(muse_status=""), "out_of_scope", current())
    assert not sc.is_clear(evidence(notes="Flag for intake: entity_type unclear."), "out_of_scope", current())
    assert not sc.is_clear(evidence(notes="Looks unresolved."), "out_of_scope", current())
    assert not sc.is_clear(evidence(notes=""), "out_of_scope", current())
    assert not sc.is_clear(evidence(status_source_type="other",
                                    status_source_url="https://example.org/about"), "out_of_scope", current())
    assert sc.is_clear(evidence(status_source_type="denomination"), "out_of_scope", current())
    assert sc.is_clear(evidence(status_source_url="", status_source_type="",
                                address_source_url="https://example.org/visit",
                                address_source_type="own_site"), "out_of_scope", current())


def test_duplicate_requires_visible_kept_record_and_a_match():
    target = current(church_id=202, name="Kept Church", address="20 Other Road",
                     phone="555-020-0200", website="https://kept.example/")
    ev = evidence(duplicate_of_church_id=202, current_name="Example Church",
                  street_address="10 Sample Street", phone="555-010-0100",
                  official_url="https://example.org/")
    source = current()
    assert not sc.is_clear(ev, "duplicate", source, target_current=None)
    assert sc.is_clear(ev, "duplicate", source, target_current=target) is False
    # Same name and matching phone.
    same_name = {**target, "name": "Example Church", "phone": "555-010-0100"}
    assert sc.is_clear(ev, "duplicate", source, target_current=same_name)
    # Same name alone does not establish identity.
    same_name_only = {**target, "name": "Example Church"}
    assert not sc.is_clear(ev, "duplicate", source, target_current=same_name_only)
    # The same street address alone is two congregations sharing a building.
    same_address = {**target, "address": "10 Sample Street"}
    assert not sc.is_clear(ev, "duplicate", source, target_current=same_address)
    # It passes with the same name, phone or website as well.
    for extra in ({"name": "EXAMPLE  Church"}, {"phone": "+1 (555) 010-0100"},
                  {"website": "http://www.example.org/visit"}):
        assert sc.is_clear(ev, "duplicate", source, target_current={**same_address, **extra})
    # Matching website with the same name.
    same_website = {**target, "name": "Example Church", "website": "https://example.org/"}
    assert sc.is_clear(ev, "duplicate", source, target_current=same_website)
    # Same phone without name or address is not enough.
    phone_only = {**target, "phone": "555-010-0100"}
    assert not sc.is_clear(ev, "duplicate", source, target_current=phone_only)
    # A kept record also proposed hidden is not a safe duplicate target.
    assert not sc.is_clear(ev, "duplicate", source, target_current=same_name, target_in_moving=True)
    # A kept record already hidden is not visible.
    assert not sc.is_clear(ev, "duplicate", source,
                           target_current={**same_name, "scope_status": "duplicate"})


def test_clear_keeps_label_but_marks_held_and_pending_rewrites_label():
    plan = [
        hidden_entry(101, "duplicate"),
        hidden_entry(102, "out_of_scope"),
        hidden_entry(103, "not_a_congregation"),
    ]
    production = {
        101: current(church_id=101),
        102: current(church_id=102),
        103: current(church_id=103),
    }
    ev = {
        101: evidence(duplicate_of_church_id=201, notes="Same congregation and address."),
        102: evidence(notes="unresolved identity flag"),
        103: evidence(notes="Clear business description."),
    }
    production[201] = current(church_id=201, name="Example Church", phone="555-010-0100")
    result = sc.apply_scope_clear(plan, ev, production)
    by_id = {p["church_id"]: p for p in result["plan"]}
    assert by_id[101]["changes"] == [("scope_status", "fill", "", "duplicate")]
    assert by_id[101]["held_reason"] == sc.HELD_REASON
    assert by_id[101]["row"]["scope_status"] == "duplicate"
    assert by_id[102]["changes"] == [("scope_status", "fill", "", "pending")]
    assert by_id[102]["row"]["scope_status"] == "pending"
    assert by_id[103]["changes"] == [("scope_status", "fill", "", "not_a_congregation")]
    assert by_id[103]["held_reason"] == sc.HELD_REASON
    assert by_id[103]["row"]["scope_status"] == "not_a_congregation"
    assert result["counts"]["held"] == 2
    assert result["counts"]["pending"] == 1
    assert [h["church_id"] for h in result["held"]] == [101, 103]


@pytest.mark.parametrize("old", ["in_scope", "in_scope_labeled", "pending"])
def test_a_failed_row_keeps_the_visible_label_it_has(old):
    entry = hidden_entry(101, "out_of_scope", old=old)
    result = sc.apply_scope_clear([entry], {101: evidence(muse_status="unresolved")},
                                  {101: current(scope_status=old)})
    assert result["plan"] == []
    assert result["pending"] == [] and result["held"] == []
    assert [(k["church_id"], k["from_label"]) for k in result["kept"]] == [(101, old)]
    assert result["counts"] == {"tested": 1, "held": 0, "pending": 0, "kept": 1, "removed_noop": 1}


def test_a_kept_label_leaves_the_rest_of_the_row_replannable():
    """publish_approved re-plans each row and refuses the run when it differs."""
    from scripts.publish_verified import CHURCH_FIELDS, plan_fields
    now = current(scope_status="in_scope_labeled", display_tradition=None)
    row = {"scope_status": "duplicate", "display_tradition": "Example Tradition"}
    entry = {**hidden_entry(101, "duplicate", old="in_scope_labeled"), "row": row, "current": now}
    entry["changes"] = plan_fields(now, row, CHURCH_FIELDS)
    assert len(entry["changes"]) == 2
    (out,) = sc.apply_scope_clear([entry], {}, {101: now})["plan"]
    assert out["changes"] == [("display_tradition", "fill", None, "Example Tradition")]
    assert plan_fields(now, out["row"], CHURCH_FIELDS) == out["changes"]
    assert row["scope_status"] == "duplicate" and len(entry["changes"]) == 2  # the input is not edited


def test_both_hidden_duplicate_pair_leaves_kept_record_visible_or_held():
    plan = [
        hidden_entry(101, "duplicate"),
        hidden_entry(201, "not_a_congregation"),
    ]
    production = {
        101: current(church_id=101, name="Example Church"),
        201: current(church_id=201, name="Kept Church", address="10 Sample Street"),
    }
    ev = {
        101: evidence(duplicate_of_church_id=201),
        201: evidence(notes="Clear religious house with no doubt."),
    }
    result = sc.apply_scope_clear(plan, ev, production)
    by_id = {p["church_id"]: p for p in result["plan"]}
    # The duplicate fails because its kept record is also being hidden.
    assert by_id[101]["changes"][0][3] == "pending"
    # The kept record passes Clear, but is held so it is not automatically hidden.
    assert by_id[201]["held_reason"] == sc.HELD_REASON


def test_hidden_to_hidden_and_non_scope_entries_are_untouched():
    hidden_to_hidden = hidden_entry(101, "out_of_scope", old="not_a_congregation")
    other = {"kind": "update", "subject": "102", "church_id": 102,
             "changes": [("phone", "fill", "", "555-010-0100")], "row": {}, "current": current(church_id=102)}
    result = sc.apply_scope_clear([hidden_to_hidden, other], {}, {})
    assert result["plan"][0]["changes"] == [("scope_status", "replace", "not_a_congregation", "out_of_scope")]
    assert result["counts"]["tested"] == 0


def test_evidence_loader_reads_notes_without_touching_returns(tmp_path):
    returns = tmp_path / "returns"
    returns.mkdir()
    (returns / "results_WP0001.csv").write_text(
        "church_id,notes\n101,Own site states the address; no flags.\n", encoding="utf-8")
    row = {
        "church_id": 101, "muse_status": "active", "status_source_type": "own_site",
        "status_source_url": "https://example.org/", "address_source_type": "",
        "address_source_url": "", "duplicate_of_church_id": None,
        "current_name": "Example Church", "street_address": "10 Sample Street",
        "phone": "555-010-0100", "official_url": "https://example.org/",
        "source_file": "results_WP0001.csv",
    }
    loaded = sc.evidence_from_rows([row], returns)
    assert loaded[101]["notes"] == "Own site states the address; no flags."
    assert sc.is_clear(loaded[101], "out_of_scope", current())

    row_missing = dict(row, church_id=102)
    loaded_missing = sc.evidence_from_rows([row_missing], returns)
    assert loaded_missing[102]["notes"] is None
    assert not sc.is_clear(loaded_missing[102], "out_of_scope", current(church_id=102))


@pytest.mark.parametrize("left, right, same", [
    ("https://www.example.org/", "http://example.org", True),
    ("https://example.org/about", "example.org", True),
    ("https://example.org/north", "https://example.org/south", False),
    ("https://facebook.com/alpha", "https://www.facebook.com/beta", False),
    ("https://facebook.com/profile.php?id=1", "https://facebook.com/profile.php?id=2", False),
    ("https://example.org", "https://example.net", False),
    ("", "", False),
    (None, "https://example.org", False),
])
def test_a_shared_host_is_not_a_matching_website(left, right, same):
    assert sc._website_same(left, right) is same
    assert sc._website_same(right, left) is same


def test_the_same_street_in_another_town_is_not_the_same_address():
    ev = evidence(duplicate_of_church_id=202, phone="", official_url="")
    source = current(phone="", website="")
    kept = {**source, "church_id": 202}
    assert sc.is_clear(ev, "duplicate", source, target_current=kept)
    elsewhere = {**kept, "city": "Otherville", "zip_code": "95000"}
    assert not sc.is_clear(ev, "duplicate", source, target_current=elsewhere)
    no_zip = {**source, "zip_code": None}
    assert sc.is_clear(ev, "duplicate", no_zip, target_current=kept)
    assert not sc.is_clear(ev, "duplicate", no_zip, target_current={**kept, "state": "OR"})
    assert not sc.is_clear(ev, "duplicate", {**no_zip, "city": None}, target_current=kept)


def test_names_that_differ_only_in_non_latin_letters_do_not_match():
    ev = evidence(duplicate_of_church_id=202, current_name="", phone="", official_url="")
    source = current(name="\u7532 Church", phone="", website="")
    kept = {**source, "church_id": 202, "name": "\u4e59 Church"}
    assert not sc.is_clear(ev, "duplicate", source, target_current=kept)
    assert sc.is_clear(ev, "duplicate", source, target_current={**kept, "name": source["name"]})


@pytest.mark.parametrize("entity_type, clear", [
    ("religious_house", True), ("business", True), ("congregation", False), ("unknown", False), (None, False)])
def test_not_a_congregation_needs_muse_to_say_so(entity_type, clear):
    assert sc.is_clear(evidence(entity_type=entity_type), "not_a_congregation", current()) is clear


def test_a_label_the_api_does_not_know_counts_as_hiding_and_is_never_clear():
    for new in ("Duplicate", "closed", " pending"):
        entry = hidden_entry(101, new)
        assert sc.hides_visible(entry)
        result = sc.apply_scope_clear([entry], {101: evidence()}, {101: current()})
        assert result["plan"][0]["changes"][0][3] == "pending" and result["held"] == []


def gate(plan):
    return evaluate(plan, {"results": [{"status": "pass"}]}, "2026-12-15", [], {"read_only": False},
                    now=datetime(2026, 12, 15, 20, tzinfo=timezone.utc))


def fact(church_id, **row):
    return {"kind": "update", "subject": str(church_id), "church_id": church_id,
            "changes": [("phone", "fill", None, "555-010-0100")], "row": row, "current": current()}


def held_entry(church_id=101, label="out_of_scope", old=""):
    return {**hidden_entry(church_id, label, old), "held_reason": sc.HELD_REASON}


def test_held_rows_are_set_aside_and_the_rest_is_evaluated():
    held = held_entry(101)
    # Set aside whole: its tradition label is not written either.
    held["changes"] = held["changes"] + [("display_tradition", "fill", None, "Example Tradition")]
    result = gate([held, held_entry(102, "duplicate", old="in_scope"), fact(103), hidden_entry(104, "pending")])
    assert [r["decision"] for r in result["rows"]] == ["pending", "pending", "auto", "auto"]
    assert result["run_reasons"] == []
    assert result["rows"][0]["reasons"] == ["scope_clear_held"]
    assert result["summary"]["publish_gate"] == "auto_eligible"
    assert result["summary"]["publish_reason_scope_clear_held"] == 2
    assert (result["summary"]["publish_auto_rows"], result["summary"]["publish_pending_rows"]) == (2, 2)
    # Only a person can approve a held row, by name.
    assert [section(r, set()) for r in result["rows"]] == [None, None, None, "E"]


def test_a_row_pending_for_another_reason_still_marks_the_run():
    replaced = fact(103)
    replaced["changes"] = [("phone", "replace", "555-010-0199", "555-010-0100")]
    assert gate([held_entry(101), replaced])["summary"]["publish_gate"] == "pending"


@pytest.mark.parametrize("change", [
    ("scope_status", "fill", None, "duplicate"),             # hidden, and not through the Clear test
    ("scope_status", "fill", None, "out_of_scope"),
    ("scope_status", "replace", "in_scope", "pending"),
    ("scope_status", "replace", "duplicate", "pending"),
    ("scope_status", "replace", "out_of_scope", "duplicate"),
    ("display_tradition", "fill", None, "Example Tradition"),
])
def test_every_other_scope_or_tradition_write_is_set_aside_not_a_veto(change):
    entry = {**hidden_entry(101), "changes": [change]}
    result = gate([entry, fact(102)])
    assert result["run_reasons"] == []
    assert "d1_write" in result["rows"][0]["reasons"] and result["rows"][0]["decision"] == "pending"
    assert result["rows"][1]["decision"] == "auto"
    assert result["summary"]["publish_reason_d1_write"] == 1
    assert result["d1_held"] == [{"subject": "101", "church_id": 101,
                                  "fields": [change[0]], "reason": "d1_write"}]
    # A pending fill next to a display_tradition write still sets that row aside.
    if change[0] == "display_tradition":
        entry["changes"] = [("scope_status", "fill", None, "pending"), change]
        both = gate([entry])
        assert both["run_reasons"] == []
        assert "d1_write" in both["rows"][0]["reasons"]
        assert both["d1_held"][0]["fields"] == ["display_tradition"]


@pytest.mark.parametrize("label", ["in_scope", "in_scope_labeled", "pending"])
def test_directory_visible_label_fill_stays_in_section_e(label):
    result = gate([hidden_entry(101, label), fact(102)])
    row = result["rows"][0]
    assert result["run_reasons"] == []
    assert row["reasons"] == [] and row["decision"] == "auto"
    assert result["summary"]["publish_reason_d1_write"] == 0
    assert result["d1_held"] == []
    assert section(row, set()) == "E"
    assert intake_counts._section(row, set()) == "E"
    assert result["rows"][1]["decision"] == "auto"


def test_pending_fills_do_not_use_up_the_fact_limit():
    fills = [hidden_entry(1000 + i, "pending") for i in range(300)]
    assert gate(fills + [fact(i) for i in range(200)])["summary"]["publish_auto_rows"] == 500
    over = gate(fills + [fact(i) for i in range(201)])
    assert over["run_reasons"] == ["auto_limit"] and over["summary"]["publish_auto_rows"] == 0
    # A row that also writes a fact counts as a fact row.
    both = [{**hidden_entry(i, "pending"), "changes": hidden_entry(i, "pending")["changes"] + fact(i)["changes"]}
            for i in range(201)]
    assert gate(both)["run_reasons"] == ["auto_limit"]


def test_more_than_2000_pending_fills_stop_the_run():
    fills = [hidden_entry(i, "pending") for i in range(2001)]
    assert gate(fills[:2000])["summary"]["publish_auto_rows"] == 2000
    result = gate(fills + [fact(9999)])
    assert result["run_reasons"] == ["pending_fill_limit"]
    assert result["summary"]["publish_auto_rows"] == 0
    assert "pending_fill_limit" in BLOCKING  # an approval cannot override it


@pytest.mark.parametrize("label, expected", [
    ("pending", "E"), ("in_scope_labeled", "E"),
    ("out_of_scope", None), ("duplicate", None), ("not_a_congregation", None), ("closed", None)])
def test_a_label_that_hides_is_never_in_a_routine_section(label, expected):
    """The unattended cycle approves section E, also from a dry run older than the Clear test."""
    row = gate([hidden_entry(101, label)])["rows"][0]
    assert section(row, set()) == expected
    assert intake_counts._section(row, set()) == (expected or "full_review")


@pytest.mark.parametrize("changes", [
    [["scope_status", "replace", "out_of_scope", "pending"]],
    [["scope_status", "fill", None, "out_of_scope"]],
    [["scope_status", "fill", None, "duplicate"]],
    [["display_tradition", "fill", None, "Example Tradition"]],
])
def test_d1_set_aside_rows_are_full_review_not_routine_sections(changes):
    entry = {**hidden_entry(101), "changes": changes}
    result = gate([entry])
    row = result["rows"][0]
    assert "d1_write" in row["reasons"] and row["decision"] == "pending"
    assert section(row, set()) is None
    assert intake_counts._section(row, set()) == "full_review"
