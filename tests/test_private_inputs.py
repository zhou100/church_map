"""Private-input recovery: a clean checkout rebuilds its seeds from R2 alone (#124)."""
from __future__ import annotations

import io
import json
import os
import shutil
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

from analytics.scripts import first_baseline as fb
from analytics.scripts import private_inputs as pi
from scripts import muse_state_store as m


class MemoryS3:
    def __init__(self):
        self.objects = {}

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch, **kw):
        assert IfNoneMatch == "*" and Key.startswith("analytics_private/v1/")
        if Key in self.objects:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.objects[Key] = Body

    def get_object(self, *, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Key])}


STATE = {"muse_handoff/returns/received.csv": b"file,received_at\nresults_A.csv,2026-05-01\n",
         "muse_handoff/returns/recheck/history/results_A.json": b'{"verified":1}',
         "muse_handoff/outbox/WP-0001/manifest.csv": b"church_id\n1\n",
         "analytics/exports/geocode_ledger.csv": b"geo_id\n",
         "analytics/exports/geocode_history/census_x_raw.csv": b"raw\n"}
_ROOT = Path(__file__).resolve().parents[1]


def owner_tree(tmp_path):
    root = tmp_path / "holyhub"
    for name, data in STATE.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return root


def clean_checkout(tmp_path):
    checkout = tmp_path / "checkout"
    (checkout / "analytics" / "dbt" / "seeds").mkdir(parents=True)
    return checkout


def fake_build(checkout, log_path):
    # Stand-in for build_seeds.py: seeds derived from the restored inputs only.
    received = (checkout / "muse_handoff/returns/received.csv").read_bytes()
    for name in pi.PRIVATE_SEEDS:
        (checkout / "analytics/dbt/seeds" / name).write_bytes(name.encode() + received)
    log_path.write_text("ok")
    return pi.seed_hashes(checkout)


def test_clean_checkout_rebuilds_seeds_from_r2_alone(tmp_path, monkeypatch):
    client = MemoryS3()
    store = m.Store(client, "private")
    receipt = m.save(store, owner_tree(tmp_path), "inputs-1", "a" * 40)
    monkeypatch.setattr(pi, "rebuild_seeds", fake_build)
    checkout, private = clean_checkout(tmp_path), tmp_path / "private"
    private.mkdir()
    result = pi.restore_seeds(store, checkout, private, "inputs-1", receipt["manifest_sha256"])
    assert result == {"files": len(STATE), "matched": len(STATE), "seeds": len(pi.PRIVATE_SEEDS)}
    for name, data in STATE.items():
        assert (checkout / name).read_bytes() == data
    inputs = json.loads((private / "inputs.json").read_text())
    assert set(inputs["seed_sha256"]) == set(pi.PRIVATE_SEEDS)
    assert inputs["manifest_sha256"] == receipt["manifest_sha256"]
    assert not (private / "restored").exists()
    if os.name == "posix":
        assert (private / "inputs.json").stat().st_mode & 0o777 == 0o600


def test_workflow_restore_seeds_generates_untracked_public_seeds(tmp_path, monkeypatch):
    """Fresh checkout without the generated public seeds: restore-seeds builds both."""
    checkout = tmp_path / "checkout"
    for rel in (
        "analytics/scripts/build_seeds.py",
        "analytics/scripts/fact_fingerprint.py",
        "muse_handoff/validate_returns.py",
        "muse_handoff/dataless_io.py",
        "muse_handoff/peninsula_seed_v1.csv",
        "muse_handoff/batch_C_manifest.csv",
        "muse_handoff/batch_D_manifest.csv",
        "muse_handoff/batch_F_manifest.csv",
        "dedup_report.csv",
        "analytics/dbt/seeds/denomination_scope.csv",
        "analytics/dbt/seeds/fact_holds.csv",
    ):
        dst = checkout / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_ROOT / rel, dst)
    generated = ("muse_manifest.csv", "dedup_candidates.csv")
    for name in generated:
        assert not (checkout / "analytics/dbt/seeds" / name).exists()

    state = {
        "muse_handoff/returns/received.csv": b"file,received_at\n",
        "muse_handoff/outbox/WP-0001/manifest.csv": b"church_id\n1\n",
        "analytics/exports/geocode_ledger.csv": b"geo_id\n",
    }
    source = tmp_path / "state"
    for name, data in state.items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    store = m.Store(MemoryS3(), "private")
    receipt = m.save(store, source, "inputs-1", "a" * 40)
    private = tmp_path / "private"
    private.mkdir()
    result = pi.restore_seeds(store, checkout, private, "inputs-1", receipt["manifest_sha256"])

    assert result["seeds"] == len(pi.PRIVATE_SEEDS) + len(generated) + 2
    inputs = json.loads((private / "inputs.json").read_text())
    for name in generated:
        path = checkout / "analytics/dbt/seeds" / name
        assert path.is_file() and path.stat().st_size > 0
        assert name in inputs["seed_sha256"]

    from analytics.scripts import cloud_dbt  # noqa: PLC0415
    monkeypatch.setattr(cloud_dbt, "PROJECT", checkout / "analytics" / "dbt")
    hashes = cloud_dbt.seed_hashes()
    assert set(generated) <= set(hashes)


def test_checkout_with_existing_private_state_is_refused(tmp_path, monkeypatch):
    store = m.Store(MemoryS3(), "private")
    receipt = m.save(store, owner_tree(tmp_path), "inputs-1", "a" * 40)
    monkeypatch.setattr(pi, "rebuild_seeds", lambda *a: pytest.fail("must not build"))
    checkout, private = clean_checkout(tmp_path), tmp_path / "private"
    private.mkdir()
    (checkout / "muse_handoff/returns").mkdir(parents=True)
    with pytest.raises(ValueError, match="already has private state"):
        pi.restore_seeds(store, checkout, private, "inputs-1", receipt["manifest_sha256"])


def test_wrong_manifest_hash_installs_nothing(tmp_path):
    store = m.Store(MemoryS3(), "private")
    m.save(store, owner_tree(tmp_path), "inputs-1", "a" * 40)
    checkout, private = clean_checkout(tmp_path), tmp_path / "private"
    private.mkdir()
    with pytest.raises(ValueError):
        pi.restore_seeds(store, checkout, private, "inputs-1", "f" * 64)
    assert not (checkout / "muse_handoff").exists()


def test_inventory_mismatch_is_detected(tmp_path):
    store = m.Store(MemoryS3(), "private")
    receipt = m.save(store, owner_tree(tmp_path), "inputs-1", "a" * 40)
    checkout = owner_tree(tmp_path / "copy")
    assert pi.verify_inventory(store, checkout, "inputs-1", receipt["manifest_sha256"]) == {
        "files": len(STATE), "matched": len(STATE)}
    (checkout / "analytics/exports/geocode_ledger.csv").write_bytes(b"changed\n")
    with pytest.raises(ValueError, match="inventory mismatch"):
        pi.verify_inventory(store, checkout, "inputs-1", receipt["manifest_sha256"])


def test_missing_private_seed_fails(tmp_path):
    checkout = clean_checkout(tmp_path)
    (checkout / "analytics/dbt/seeds/muse_results.csv").write_text("x")
    with pytest.raises(ValueError, match="seed missing"):
        pi.seed_hashes(checkout)


def test_sqlite_snapshot_roundtrip_and_integrity(tmp_path):
    client = MemoryS3()
    store = m.Store(client, "private")
    db = tmp_path / "holyhub.db"
    db.write_bytes(b"SQLite format 3\x00" + b"rows" * 100)
    saved = pi.save_sqlite(store, db)
    assert pi.save_sqlite(store, db) == saved  # idempotent
    out = tmp_path / "restored.db"
    assert pi.restore_sqlite(store, saved["sha256"], out) == {"bytes": saved["bytes"]}
    assert out.read_bytes() == db.read_bytes()
    with pytest.raises(ValueError, match="must be new"):
        pi.restore_sqlite(store, saved["sha256"], out)
    client.objects[f"{pi.SQLITE_PREFIX}/blobs/{saved['sha256']}"] = b"SQLite format 3\x00tampered"
    with pytest.raises(ValueError, match="integrity"):
        pi.restore_sqlite(store, saved["sha256"], tmp_path / "again.db")


def test_non_sqlite_file_is_refused(tmp_path):
    path = tmp_path / "notes.txt"
    path.write_text("not a database")
    with pytest.raises(ValueError):
        pi.save_sqlite(m.Store(MemoryS3(), "private"), path)


def test_cli_output_is_status_only(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("R2_PRIVATE_CONFIRMED", raising=False)
    assert pi.main(["restore-seeds", "--run-id", "x", "--manifest-sha256", "f" * 64,
                    "--private-dir", str(tmp_path / "p")]) == 1
    assert json.loads(capsys.readouterr().out) == {"step": "private_inputs_restore_seeds",
                                                   "status": "failed"}


# --- first baseline -----------------------------------------------------------

INSPECTION = {"identity": "a" * 64, "scope": "all_congregations_v1", "expected_rows": 999,
              "accepted": False, "sha256": "b" * 64}


def test_baseline_takes_identity_from_inspection_and_count_from_owner(tmp_path, capsys):
    report, out = tmp_path / "inspection.json", tmp_path / "baseline.json"
    report.write_text(json.dumps(INSPECTION))
    assert fb.main(["--inspection", str(report), "--expected-rows", "134987",
                    "--out", str(out)]) == 0
    assert json.loads(out.read_text()) == {"identity": "a" * 64,
                                           "scope": "all_congregations_v1",
                                           "expected_rows": 134987}
    printed = capsys.readouterr().out
    assert "134987" not in printed and "a" * 64 not in printed
    if os.name == "posix":
        assert out.stat().st_mode & 0o777 == 0o600
    assert fb.main(["--inspection", str(report), "--expected-rows", "134987",
                    "--out", str(out)]) == 1  # never overwrites


@pytest.mark.parametrize("inspection,rows", [
    ({**INSPECTION, "scope": "CA"}, "134987"),
    ({**INSPECTION, "accepted": True}, "134987"),
    ({**INSPECTION, "identity": "short"}, "134987"),
    (INSPECTION, "0"),
    (INSPECTION, "-5"),
    (INSPECTION, "12e4"),
])
def test_baseline_rejects_bad_inputs(tmp_path, inspection, rows):
    report, out = tmp_path / "inspection.json", tmp_path / "baseline.json"
    report.write_text(json.dumps(inspection))
    assert fb.main(["--inspection", str(report), "--expected-rows", rows, "--out", str(out)]) == 1
    assert not out.exists()
