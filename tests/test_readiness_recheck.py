"""B3 recheck list export and free-recheck-first wiring (no network)."""
import csv
import importlib.util
import subprocess
from pathlib import Path

_PATH = Path(__file__).resolve().parents[1] / "analytics" / "scripts" / "readiness_recheck.py"
_spec = importlib.util.spec_from_file_location("readiness_recheck", _PATH)
rr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rr)


def test_write_list_keeps_b3_columns(tmp_path):
    out = tmp_path / "recheck.csv"
    rr.write_list([{
        "subject_type": "church", "subject_id": "7", "church_id": 7,
        "current_label": "visit_ready", "keep_reason": "status_check_failure",
        "keep_started_at": "2026-11-01T12:00:00Z", "grace_until": "2026-12-31",
        "recheck_due_at": "2026-12-10", "days_until_expiry": -1,
        "list_status": "expired", "as_of_date": "2027-01-01",
    }], out)
    rows = list(csv.DictReader(out.open(encoding="utf-8")))
    assert rows[0]["subject_id"] == "7"
    assert rows[0]["list_status"] == "expired"
    assert rows[0]["recheck_due_at"] == "2026-12-10"


def test_run_free_passes_subjects_and_raw_files_to_existing_recheck(monkeypatch, tmp_path):
    called = {}
    returns = tmp_path / "muse_handoff" / "returns"
    returns.mkdir(parents=True)
    (returns / "results_WP0001.csv").write_text("church_id\n", encoding="utf-8")

    def fake_run(cmd, cwd):
        called["cmd"] = cmd
        called["cwd"] = cwd
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(rr, "ROOT", tmp_path)
    monkeypatch.setattr(rr.subprocess, "run", fake_run)
    rc = rr.run_free([{"subject_id": "7"}, {"subject_id": "8"}])
    assert rc == 0
    assert "--subjects-from" in called["cmd"]
    assert called["cmd"][-1].endswith("results_WP0001.csv")
    assert "recheck_sources.py" in called["cmd"][1]
    assert not (returns / ".readiness_recheck_subjects.csv").exists()
