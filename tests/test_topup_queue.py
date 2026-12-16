"""Made-up rows: top-up reads registry status, skips known packages, never
overwrites a Drive package, and continues after one package fails."""
import csv
import os
from pathlib import Path
import shutil
import subprocess

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "muse_handoff" / "topup_queue.sh"


def write_csv(path, cols, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def package(outbox, wp, rows=5, body=None):
    pkg = outbox / wp
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "TASK.md").write_text(f"# {wp}\n", encoding="utf-8")
    write_csv(pkg / "verify_input.csv", ["church_id"],
              [{"church_id": str(i)} for i in range(rows)])
    if body is not None:
        (pkg / "verify_input.csv").write_text(body, encoding="utf-8")


def make_repo(tmp_path):
    root = tmp_path / "repo"
    handoff = root / "muse_handoff"
    outbox = handoff / "outbox"
    outbox.mkdir(parents=True)
    shutil.copy2(SCRIPT, handoff / "topup_queue.sh")
    (handoff / "__init__.py").write_text("", encoding="utf-8")
    (handoff / "dataless_io.py").write_text(
        "def allow_dataless_materialization():\n    pass\n", encoding="utf-8")
    (handoff / "drive_sync.py").write_text(
        "import os, pathlib, sys\n"
        "wp = sys.argv[2]\n"
        "with open(os.environ['FAKE_LOG'], 'a', encoding='utf-8') as f: f.write(wp + '\\n')\n"
        "if wp in set(filter(None, os.environ.get('FAKE_FAIL', '').split(','))): sys.exit(1)\n"
        "sys.exit(0)\n", encoding="utf-8")
    registry = tmp_path / "registry"
    registry.mkdir()
    drive = tmp_path / "drive"
    (drive / "outbox").mkdir(parents=True)
    return root, outbox, registry, drive


def run_topup(root, outbox, registry, drive, plan, *, fail="", target=1000, env_extra=None):
    log = root / "publish.log"
    env = {**os.environ,
           "CHURCHMAP_DATALESS_IO_POLICY": "1",
           "CHURCHMAP_REGISTRY_DIR": str(registry),
           "CHURCHMAP_DRIVE": str(drive),
           "MUSE_QUEUE_PLAN": str(plan),
           "MUSE_OPEN_ROWS_TARGET": str(target),
           "FAKE_LOG": str(log),
           "FAKE_FAIL": fail}
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(["bash", str(root / "muse_handoff" / "topup_queue.sh")],
                          cwd=root, env=env, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    calls = log.read_text(encoding="utf-8").split() if log.exists() else []
    return proc, calls


def test_topup_reads_registry_status_skips_known_and_continues_after_failure(tmp_path):
    root, outbox, registry, drive = make_repo(tmp_path)
    package(outbox, "WP-0002", 14)
    package(outbox, "WP-0003", 5)
    package(outbox, "WP-0004", 6)
    package(outbox, "WP-0005", 7)
    write_csv(registry / "status.csv", ["wp_id", "state"], [
        {"wp_id": "WP-0001", "state": "ingested"},
        {"wp_id": "WP-0002", "state": "queued"},
    ])
    plan = root / "plan.csv"
    write_csv(plan, ["wp_id", "kind", "rows"], [
        {"wp_id": "WP-0001", "kind": "verify", "rows": "100"},
        {"wp_id": "WP-0002", "kind": "verify", "rows": "14"},
        {"wp_id": "WP-0003", "kind": "verify", "rows": "5"},
        {"wp_id": "WP-0004", "kind": "verify", "rows": "6"},
        {"wp_id": "WP-0005", "kind": "verify", "rows": "7"},
    ])
    proc, calls = run_topup(root, outbox, registry, drive, plan, fail="WP-0004")
    assert calls == ["WP-0003", "WP-0004", "WP-0005"]
    assert "14 rows open in 1 packages" in proc.stdout
    assert "would" not in proc.stdout
    assert "published 2 package(s), 12 row(s)" in proc.stdout
    assert "set aside 1 package(s) (WP-0004)" in proc.stdout
    assert "set aside WP-0004" in proc.stderr
    assert "continuing" in proc.stderr
    assert not (drive / "outbox" / "WP-0001").exists()
    assert not (drive / "outbox" / "WP-0002").exists()


@pytest.mark.parametrize("same", [True, False])
def test_topup_never_overwrites_or_deletes_existing_drive_package(tmp_path, same):
    root, outbox, registry, drive = make_repo(tmp_path)
    package(outbox, "WP-0003", 5)
    package(outbox, "WP-0004", 6)
    existing = drive / "outbox" / "WP-0003"
    existing.mkdir(parents=True)
    original = "# WP-0003\n" if same else "# WP-0003 OLD\n"
    (existing / "TASK.md").write_text(original, encoding="utf-8")
    write_csv(existing / "verify_input.csv", ["church_id"],
              [{"church_id": str(i)} for i in range(5)])
    if not same:
        (existing / "verify_input.csv").write_text("church_id\nold\n", encoding="utf-8")
    write_csv(registry / "status.csv", ["wp_id", "state"], [])
    plan = root / "plan.csv"
    write_csv(plan, ["wp_id", "kind", "rows"], [
        {"wp_id": "WP-0003", "kind": "verify", "rows": "5"},
        {"wp_id": "WP-0004", "kind": "verify", "rows": "6"},
    ])
    proc, calls = run_topup(root, outbox, registry, drive, plan)
    assert calls == ["WP-0004"]
    assert (existing / "TASK.md").read_text(encoding="utf-8") == original
    assert "Drive outbox already exists" in proc.stderr
    assert ("same package" if same else "different package") in proc.stderr
    assert "set aside 1 package(s) (WP-0003)" in proc.stdout


def test_topup_falls_back_to_drive_status_when_registry_is_unset(tmp_path):
    root, outbox, registry, drive = make_repo(tmp_path)
    package(outbox, "WP-0003", 5)
    package(outbox, "WP-0004", 6)
    write_csv(drive / "status.csv", ["wp_id", "state"], [
        {"wp_id": "WP-0003", "state": "ingested"},
    ])
    plan = root / "plan.csv"
    write_csv(plan, ["wp_id", "kind", "rows"], [
        {"wp_id": "WP-0003", "kind": "verify", "rows": "5"},
        {"wp_id": "WP-0004", "kind": "verify", "rows": "6"},
    ])
    proc, calls = run_topup(root, outbox, registry, drive, plan,
                            env_extra={"CHURCHMAP_REGISTRY_DIR": ""})
    assert calls == ["WP-0004"]
    assert "published 1 package(s), 6 row(s)" in proc.stdout


def test_topup_defaults_to_newest_plan_and_logs_when_plan_is_used_up(tmp_path):
    root, outbox, registry, drive = make_repo(tmp_path)
    package(outbox, "WP-0003", 6)
    write_csv(registry / "status.csv", ["wp_id", "state"], [])
    old = outbox / "bulk-queue-2026-12-12-remaining" / "queue_plan.csv"
    new = outbox / "bulk-queue-2026-12-16-remaining" / "queue_plan.csv"
    write_csv(old, ["wp_id", "kind", "rows"], [
        {"wp_id": "WP-0002", "kind": "verify", "rows": "5"},
    ])
    write_csv(new, ["wp_id", "kind", "rows"], [
        {"wp_id": "WP-0003", "kind": "verify", "rows": "6"},
    ])
    proc, calls = run_topup(root, outbox, registry, drive, root / "ignored.csv",
                            target=1000, env_extra={"MUSE_QUEUE_PLAN": ""})
    assert calls == ["WP-0003"]
    assert "bulk-queue-2026-12-16-remaining/queue_plan.csv" in proc.stdout
    assert "plan used up" in proc.stdout
    assert "open rows 6 < target 1000" in proc.stdout


def test_topup_says_clearly_when_every_plan_entry_is_already_in_status(tmp_path):
    root, outbox, registry, drive = make_repo(tmp_path)
    write_csv(registry / "status.csv", ["wp_id", "state"], [
        {"wp_id": "WP-0001", "state": "ingested"},
    ])
    plan = root / "plan.csv"
    write_csv(plan, ["wp_id", "kind", "rows"], [
        {"wp_id": "WP-0001", "kind": "verify", "rows": "100"},
    ])
    proc, calls = run_topup(root, outbox, registry, drive, plan, target=1000)
    assert calls == []
    assert "plan used up" in proc.stdout
    assert "1 of 1 entries already in status" in proc.stdout
