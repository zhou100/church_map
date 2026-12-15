from datetime import datetime, timezone
import csv

from scripts import scope_clear as sc
from scripts.publish_approved import section
from scripts.publish_gate import evaluate


def current(**overrides):
    return {
        "church_id": 101,
        "name": "Example Church",
        "address": "10 Sample Street",
        "phone": "555-010-0100",
        "website": "https://example.org/",
        "scope_status": None,
        **overrides,
    }


def evidence(**overrides):
    return {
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
    # Matching street counts as address plus street match.
    same_address = {**target, "address": "10 Sample Street"}
    assert sc.is_clear(ev, "duplicate", source, target_current=same_address)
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


def test_old_pending_row_is_removed_as_noop_but_counted_pending():
    plan = [hidden_entry(101, "out_of_scope", old="pending")]
    production = {101: current(church_id=101, scope_status="pending")}
    ev = {101: evidence(muse_status="unresolved")}
    result = sc.apply_scope_clear(plan, ev, production)
    assert result["plan"] == []
    assert result["counts"]["pending"] == 1
    assert result["counts"]["already_pending"] == 1
    assert result["counts"]["removed_noop"] == 1
    assert result["pending"][0]["already_pending"] is True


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


def test_gate_holds_clear_scope_label_for_a_person_not_auto():
    plan = [hidden_entry(101, "out_of_scope")]
    plan[0]["held_reason"] = sc.HELD_REASON
    now = datetime(2026, 12, 15, 8, tzinfo=timezone.utc)
    result = evaluate(
        plan,
        {"results": [{"status": "pass"}]},
        "2026-12-15",
        [],
        {"read_only": False},
        now=now,
    )
    row = result["rows"][0]
    assert "scope_clear_held" in row["reasons"]
    assert "d1_write" in row["reasons"]
    assert row["decision"] == "pending"
    assert result["summary"]["publish_reason_scope_clear_held"] == 1
    assert section(row, {"d1_write", "auto_limit"}) is None
