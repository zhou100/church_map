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
