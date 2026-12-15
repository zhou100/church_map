"""validate_returns: a results row stays in its directory record's state (no network).

Verification packages (drive_sync new-verify, WP-0053) list directory records
nationwide, but the old rule rejected every state other than CA.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "muse_handoff"))
import validate_returns as vr  # noqa: E402


def errors(row, state="CA"):
    vr.problems.clear()
    vr.check_common("631", {"checked_at": "2026-11-25T20:00:00Z", **row}, None, state)
    msgs = [m for level, _, m in vr.problems if level == "ERROR" and "state" in m or "zip" in m]
    vr.problems.clear()
    return msgs


def test_a_row_in_its_manifest_state_passes():
    assert errors({"state": "FL", "zip": "32940", "city": "Melbourne"}, state="FL") == []
    assert errors({"state": "QC", "zip": "H4Y 1H1", "city": "Dorval"}, state="QC") == []


def test_a_row_outside_its_manifest_state_fails():
    assert any("manifest record is in FL" in m for m in errors({"state": "GA"}, state="FL"))


def test_california_rows_keep_the_california_rules():
    assert any("state='NV'" in m for m in errors({"state": "NV"}))
    assert any("not 5 digits" in m for m in errors({"state": "CA", "zip": "9401"}))


def test_manifest_states(tmp_path):
    path = tmp_path / "manifest.csv"
    path.write_text("church_id,state,batch\n631,FL,WP0053\n96132,NE,WP0053\n")
    assert vr.manifest_states(path) == {"631": "FL", "96132": "NE"}


def test_a_record_without_a_state_takes_the_sources_state_with_a_warning():
    vr.problems.clear()
    vr.check_common("131960", {"checked_at": "2026-11-25T20:00:00Z", "state": "QC"}, None, None)
    assert [(level, m[:10]) for level, _, m in vr.problems if "state" in m] == [("WARN", "state='QC'")]
    vr.problems.clear()


def test_national_candidates_accept_valid_usps_states_and_reject_invalid():
    # Discovery packages outside California run `validate_returns.py ALL - new_candidates.csv`:
    # valid USPS states must pass instead of forcing Muse to leave `state` blank.
    assert errors({"state": "IL", "zip": "60601", "city": "Chicago"}, state="ANY") == []
    assert errors({"state": "DC", "zip": "20001", "city": "Washington"}, state="ANY") == []
    assert any("not a recognized USPS" in m for m in errors({"state": "XX"}, state="ANY"))
    # California ZIP validation still applies when a national candidate states CA.
    assert any("not 5 digits" in m for m in errors({"state": "CA", "zip": "9401"}, state="ANY"))
    # Non-CA ZIPs with blank state in national mode do not trigger CA-only ZIP rules.
    assert errors({"state": "", "zip": "60601", "city": "Chicago"}, state="ANY") == []


def test_irs_bmf_lead_is_an_allowed_found_via():
    assert "irs_bmf_lead" in vr.ENUMS["found_via"]


def test_main_accepts_non_ca_candidates_in_all_batch_and_enforces_state_flag(tmp_path):
    cand = tmp_path / "new_candidates.csv"
    cols = [
        "candidate_ref", "task", "candidate_name", "current_name_native", "denomination_stated",
        "city", "state", "official_url", "url_evidence", "facebook_page_url", "fb_page_evidence",
        "fb_last_post_date", "status", "status_source_url", "status_source_type", "status_excerpt",
        "street_address", "zip", "address_source_url", "address_source_type", "address_excerpt",
        "address_is_worship_location", "meets_in_building_of", "phone", "phone_source_url",
        "phone_source_type", "phone_excerpt", "service_times_verbatim", "service_languages",
        "service_source_url", "service_source_type", "service_excerpt", "kids_program_verbatim",
        "kids_source_url", "kids_source_type", "kids_excerpt", "possible_match_id", "match_note",
        "found_via", "match_confidence", "notes", "checked_at", "minutes_spent",
    ]
    row = {c: "" for c in cols}
    row.update(
        candidate_ref="WP0328-001", task="WP0328", candidate_name="Grace Chicago", city="Chicago",
        state="IL", status="active", status_source_url="https://grace.example/events",
        status_source_type="own_site", status_excerpt="Worship Service January 11, 2026",
        street_address="100 Main St", zip="60601", address_source_url="https://grace.example/visit",
        address_source_type="own_site", address_excerpt="100 Main St, Chicago, IL 60601",
        address_is_worship_location="yes", found_via="web_search", match_confidence="high",
        checked_at="2026-12-12T10:00:00Z", minutes_spent="3",
    )
    import csv
    with cand.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerow(row)

    vr.problems.clear()
    assert vr.main(["validate_returns.py", "ALL", "-", str(cand)]) == 0
    vr.problems.clear()
    assert vr.main(["validate_returns.py", "ALL", "-", str(cand), "--state", "IL"]) == 0
    vr.problems.clear()
    assert vr.main(["validate_returns.py", "ALL", "-", str(cand), "--state", "TX"]) == 1
    vr.problems.clear()
