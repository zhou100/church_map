"""Withdraw command and withdrawn-package guards (synthetic, no network/Drive)."""
from __future__ import annotations

import csv
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ds = _load("drive_sync_withdraw", _ROOT / "muse_handoff" / "drive_sync.py")
bq = _load("build_bulk_queue_withdraw", _ROOT / "muse_handoff" / "build_bulk_queue.py")
rm = _load("route_identity_conflicts_withdraw",
           _ROOT / "scripts" / "route_identity_conflicts_to_muse.py")


@pytest.fixture
def queue(tmp_path, monkeypatch):
    drive, outbox, ret = tmp_path / "drive", tmp_path / "outbox", tmp_path / "returns"
    for path in (drive / "returns", outbox, ret):
        path.mkdir(parents=True)
    monkeypatch.setattr(ds, "DRIVE", drive)
    monkeypatch.setattr(ds, "OUTBOX", outbox)
    monkeypatch.setattr(ds, "RET", ret)
    monkeypatch.setattr(ds, "STATUS", outbox / "status.csv")
    monkeypatch.setenv("CHURCHMAP_LOCK_HELD", "1")
    ds.save_status({
        "WP-0001": dict(wp_id="WP-0001", title="Facebook second pass test",
                        state="queued", published_at="2026-12-24T00:00:00Z"),
        "WP-0002": dict(wp_id="WP-0002", title="another", state="queued",
                        published_at="2026-12-24T00:00:00Z"),
    })
    for wp in ("WP-0001", "WP-0002"):
        pkg = outbox / wp
        pkg.mkdir()
        (pkg / "TASK.md").write_text(f"# {wp}\n", encoding="utf-8")
    return drive, outbox, ret


def test_withdraw_queued_package_keeps_outbox_and_status_row(queue):
    drive, outbox, ret = queue
    assert ds.main(["withdraw", "WP-0001", "--note", "replaced by smaller packages"]) == 0
    row = ds.load_status()["WP-0001"]
    assert row["state"] == "withdrawn"
    assert row["title"] == "Facebook second pass test"
    assert row["note"] == "replaced by smaller packages"
    assert (outbox / "WP-0001" / "TASK.md").exists()
    # the Drive mirror is written by the normal status saver
    assert (drive / "status.csv").read_text(encoding="utf-8").count("withdrawn") == 1
    # other queued packages are untouched
    assert ds.load_status()["WP-0002"]["state"] == "queued"


@pytest.mark.parametrize("state", ["started", "needs_fix", "delivered", "pending_build",
                                   "build_failed", "ingested", "withdrawn"])
def test_withdraw_refuses_any_non_queued_state_without_changes(queue, state):
    _, outbox, _ = queue
    status = ds.load_status()
    status["WP-0001"]["state"] = state
    ds.save_status(status)
    assert ds.main(["withdraw", "WP-0001"]) == 1
    assert ds.load_status()["WP-0001"]["state"] == state
    assert (outbox / "WP-0001").is_dir()


def test_withdraw_refuses_queued_package_with_started_marker(queue):
    drive, outbox, _ = queue
    started = drive / "returns" / "WP-0001" / "STARTED.md"
    started.parent.mkdir(parents=True)
    started.write_text("2026-12-25T05:00:00Z original account\n", encoding="utf-8")
    assert ds.main(["withdraw", "WP-0001"]) == 1
    assert ds.load_status()["WP-0001"]["state"] == "queued"
    assert (outbox / "WP-0001").is_dir()


def test_withdraw_refuses_unknown_and_batch_is_atomic(queue):
    _, outbox, _ = queue
    assert ds.main(["withdraw", "WP-0001", "WP-0099"]) == 1
    status = ds.load_status()
    assert status["WP-0001"]["state"] == "queued" and "WP-0099" not in status
    # second package is started -> whole batch refused
    status["WP-0002"]["state"] = "started"
    ds.save_status(status)
    assert ds.main(["withdraw", "WP-0001", "WP-0002"]) == 1
    assert ds.load_status()["WP-0001"]["state"] == "queued"
    assert (outbox / "WP-0001").is_dir()


def test_done_md_for_withdrawn_package_is_reported_not_processed(queue):
    drive, _, ret = queue
    status = ds.load_status()
    status["WP-0001"]["state"] = "withdrawn"
    ds.save_status(status)
    wp = drive / "returns" / "WP-0001"
    wp.mkdir(parents=True)
    (wp / "new_candidates.csv").write_text("candidate_ref,task\nX,WP0001\n", encoding="utf-8")
    (wp / "DONE.md").write_text("new_candidates.csv rows=1 sha256=" + "0" * 64 + "\n", encoding="utf-8")
    result = ds.pull_package(wp, status, recheck=False)
    assert result.startswith("withdrawn:") and "DONE.md" in result
    assert status["WP-0001"]["state"] == "withdrawn"
    assert not list(ret.glob("*WP0001*"))


def test_withdrawn_counts_as_closed_for_duplicate_checks(tmp_path):
    outbox = tmp_path / "outbox"
    for wp, state, cid in (("WP-0001", "withdrawn", "1"), ("WP-0002", "queued", "2")):
        pkg = outbox / wp
        pkg.mkdir(parents=True)
        with (pkg / "verify_input.csv").open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["church_id"])
            w.writerow([cid])
    status = {"WP-0001": {"state": "withdrawn"}, "WP-0002": {"state": "queued"}}
    assert bq.queued_subjects(outbox, status) == {"2"}
    assert "withdrawn" in rm.FINISHED_STATES
    assert rm.queued_subjects(outbox, status) == {"2"}


def test_withdraw_wrapper_acquires_and_releases_intake_lock(tmp_path):
    repo = tmp_path / "repo"
    handoff = repo / "muse_handoff"
    handoff.mkdir(parents=True)
    for name in ("withdraw_package.sh", "private_env.sh", "intake_lock.sh"):
        shutil.copy2(_ROOT / "muse_handoff" / name, handoff / name)
    (handoff / "withdraw_package.sh").chmod(0o755)
    (handoff / "drive_sync.py").write_text(
        "import os, pathlib, sys\n"
        "drive = pathlib.Path(os.environ['CHURCHMAP_DRIVE'])\n"
        "lock = (drive / '.churchmap-intake.lock').read_text(encoding='utf-8')\n"
        "pathlib.Path(os.environ['FAKE_LOG']).write_text(\n"
        "    os.environ.get('CHURCHMAP_LOCK_HELD', '') + '|' + lock + '|' + ' '.join(sys.argv[1:]),\n"
        "    encoding='utf-8')\n",
        encoding="utf-8")
    drive = tmp_path / "drive"
    drive.mkdir()
    registry = tmp_path / "registry"
    registry.mkdir()
    log = tmp_path / "wrapper.log"
    env = {**os.environ,
           "CHURCHMAP_DRIVE": str(drive),
           "CHURCHMAP_REGISTRY_DIR": str(registry),
           "CHURCHMAP_PYTHON": sys.executable,
           "FAKE_LOG": str(log)}
    proc = subprocess.run(["bash", str(handoff / "withdraw_package.sh"), "WP-0001"],
                          env=env, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    text = log.read_text(encoding="utf-8")
    assert text.startswith("1|")
    assert "state=held" in text and "withdraw WP-0001" in text
    assert "state=released" in (drive / ".churchmap-intake.lock").read_text(encoding="utf-8")
