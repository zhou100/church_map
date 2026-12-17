"""Private-input recovery: a clean checkout rebuilds its seeds from R2 alone (#124)."""
from __future__ import annotations

import io
import hashlib
import json
import os
import shutil
import threading
import time
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

from analytics.scripts import first_baseline as fb
from analytics.scripts import private_inputs as pi
from scripts import muse_state_store as m


class MemoryS3:
    def __init__(self):
        self.objects = {}
        self.etags = {}
        self.version = 0
        self.puts = []
        self.conflict_latest = False
        self._lock = threading.Lock()

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch=None, IfMatch=None, **kw):
        assert Key.startswith("analytics_private/v1/")
        assert IfNoneMatch or IfMatch, "every write must be conditional"
        with self._lock:
            if self.conflict_latest and Key == pi.LATEST_INPUTS_KEY:
                raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
            if IfNoneMatch == "*" and Key in self.objects:
                raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
            if IfMatch is not None and self.etags.get(Key) != IfMatch:
                raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
            self.version += 1
            self.objects[Key] = Body
            self.etags[Key] = f'"{self.version}"'
            self.puts.append(Key)

    def get_object(self, *, Bucket, Key):
        with self._lock:
            if Key not in self.objects:
                raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
            data = self.objects[Key]
            etag = self.etags[Key]
        return {"Body": io.BytesIO(data), "ETag": etag}


_GEOCODE_OUTPUT = (
    b"geo_id,status,latitude,longitude,match_type,matched_address,tiger_line_id,side,"
    b"distance_from_current_pin_m,geocoder,benchmark,geocoded_at,notes\n"
)
_GEOCODE_INPUT = b"geo_id,street,city,zip\n"
_GEOCODE_RECONCILIATION = json.dumps({
    "input_sha256": hashlib.sha256(_GEOCODE_INPUT).hexdigest(),
    "output_sha256": hashlib.sha256(_GEOCODE_OUTPUT).hexdigest(),
}, sort_keys=True).encode()
_WEBSITE_PROBES = (
    b"subject_type,subject_id,official_url,expected_name,expected_street,expected_city,"
    b"verdict,match,http_status,checked_at,note,last_attempt_at\n"
    b"church,1,https://a.example/,Grace Church,1 Main St,Springfield,verified,street,200,"
    b"2026-12-17T00:00:00Z,,2026-12-17T00:00:00Z\n"
)
STATE = {
    "muse_handoff/returns/received.csv": b"file,received_at\nresults_WP0001.csv,2026-05-01\n",
    "muse_handoff/returns/results_WP0001.csv": b"church_id\n1\n",
    "muse_handoff/returns/recheck/results_WP0001.csv": b"row_key,group\n1,status\n",
    "muse_handoff/returns/recheck/history/results_WP0001.csv": b"row_key,group,checked_at\n1,status,2026-12-16\n",
    "muse_handoff/outbox/WP-0001/manifest.csv": b"church_id\n2\n",
    "analytics/exports/geocode_output.csv": _GEOCODE_OUTPUT,
    "analytics/exports/geocode_reconciliation.json": _GEOCODE_RECONCILIATION,
    "analytics/exports/geocode_input_match.csv": _GEOCODE_INPUT,
    "analytics/exports/website_probes.csv": _WEBSITE_PROBES,
}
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
        "analytics/scripts/call_first_screen.py",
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

    geo_out = _GEOCODE_OUTPUT
    geo_in = _GEOCODE_INPUT
    state = {
        "muse_handoff/returns/received.csv": b"file,received_at\n",
        "muse_handoff/outbox/WP-0001/manifest.csv": b"church_id\n1\n",
        "analytics/exports/geocode_output.csv": geo_out,
        "analytics/exports/geocode_input_match.csv": geo_in,
        "analytics/exports/geocode_reconciliation.json": json.dumps({
            "input_sha256": hashlib.sha256(geo_in).hexdigest(),
            "output_sha256": hashlib.sha256(geo_out).hexdigest(),
        }, sort_keys=True).encode(),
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
    (checkout / "analytics/exports/geocode_output.csv").write_bytes(b"changed\n")
    with pytest.raises(ValueError, match="inventory mismatch"):
        pi.verify_inventory(store, checkout, "inputs-1", receipt["manifest_sha256"])


def test_missing_private_seed_fails(tmp_path):
    checkout = clean_checkout(tmp_path)
    (checkout / "analytics/dbt/seeds/muse_results.csv").write_text("x")
    with pytest.raises(ValueError, match="seed missing"):
        pi.seed_hashes(checkout)


def test_upload_manifest_keeps_only_build_read_files(tmp_path):
    root = owner_tree(tmp_path)
    extras = {
        "analytics/exports/geocode_review_evidence/tl_2026_06037_addr.zip": b"zip",
        "analytics/exports/geocode_input_old.csv": b"old input",
        "analytics/exports/geocode_ledger.csv": b"ledger",
        "analytics/exports/geocode_history/census_x_raw.csv": b"history",
        "analytics/exports/website_pages.txt": b"page text that must never be uploaded",
        "muse_handoff/returns/run_log.md": b"run log",
        "muse_handoff/returns/staging/results_WP0001.csv": b"copy",
        "muse_handoff/returns/results_WP0001.muse.csv": b"copy",
        "muse_handoff/returns/recheck/unused.csv": b"unused",
        "muse_handoff/outbox/WP-0002/manifest.csv": b"not delivered",
        "muse_handoff/outbox/WP-0001/known_congregations.csv": b"known",
        "muse_handoff/outbox/WP-0001/TASK.md": b"task",
        "muse_handoff/outbox/WP-0001/service_fix_input.csv": b"unread",
        "muse_handoff/outbox/bulk-queue/queue_plan.csv": b"plan",
        "muse_handoff/outbox/known_congregations_v7.csv": b"known",
    }
    for rel, data in extras.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    # A delivered W package keeps its question input, but not an undelivered
    # package manifest or the unread service-fix question input.
    (root / "muse_handoff/returns/worship_location_WP0002.csv").write_bytes(b"subject_id\n1\n")
    w_input = root / "muse_handoff/outbox/WP-0002/worship_location_input.csv"
    w_input.parent.mkdir(parents=True, exist_ok=True)
    w_input.write_bytes(b"subject_id\n1\n")
    # build_seeds' received-package guard checks this file exists even though
    # lead outcomes are not parsed into a seed.
    (root / "muse_handoff/returns/lead_outcomes_WP0003.csv").write_bytes(b"lead_id,outcome\n1,active\n")

    files = dict(pi.collect_inputs_inventory(root))
    assert set(files) == set(STATE) | {
        "muse_handoff/returns/worship_location_WP0002.csv",
        "muse_handoff/outbox/WP-0002/worship_location_input.csv",
        "muse_handoff/returns/lead_outcomes_WP0003.csv",
    }
    assert files["analytics/exports/geocode_input_match.csv"] == _GEOCODE_INPUT
    assert files["muse_handoff/outbox/WP-0001/manifest.csv"] == STATE["muse_handoff/outbox/WP-0001/manifest.csv"]


def test_missing_optional_website_probe_receipt_still_restores(tmp_path, monkeypatch):
    root = owner_tree(tmp_path)
    (root / "analytics/exports/website_probes.csv").unlink()
    store = m.Store(MemoryS3(), "private")
    receipt = m.save(store, root, "inputs-1", "a" * 40)
    monkeypatch.setattr(pi, "rebuild_seeds", fake_build)
    checkout, private = clean_checkout(tmp_path), tmp_path / "private"
    private.mkdir()
    result = pi.restore_seeds(store, checkout, private, "inputs-1", receipt["manifest_sha256"])
    assert result["files"] == len(STATE) - 1
    assert not (checkout / "analytics/exports/website_probes.csv").exists()


def test_missing_required_file_fails_publish_before_any_write(tmp_path):
    root = owner_tree(tmp_path)
    (root / "analytics/exports/geocode_output.csv").unlink()
    client = MemoryS3()
    with pytest.raises(ValueError, match="geocode_output.csv"):
        pi.publish_inputs(m.Store(client, "private"), root, "a" * 40)
    assert client.puts == []


@pytest.mark.parametrize("missing, pattern", [
    ("analytics/exports/geocode_output.csv", "geocode_output.csv"),
    ("analytics/exports/geocode_reconciliation.json", "geocode_reconciliation.json"),
    ("analytics/exports/geocode_input_match.csv", "geocode_input"),
    ("muse_handoff/returns/received.csv", "received.csv"),
    ("muse_handoff/returns/recheck/results_WP0001.csv", "recheck/results_WP0001.csv"),
    ("muse_handoff/outbox/WP-0001/manifest.csv", "WP-0001/manifest.csv"),
])
def test_restore_fails_clearly_before_build_when_manifest_omits_required_file(
        tmp_path, monkeypatch, missing, pattern):
    root = owner_tree(tmp_path)
    (root / missing).unlink()
    store = m.Store(MemoryS3(), "private")
    receipt = m.save(store, root, "inputs-1", "a" * 40)
    monkeypatch.setattr(pi, "rebuild_seeds", lambda *a: pytest.fail("must not build"))
    checkout, private = clean_checkout(tmp_path), tmp_path / "private"
    private.mkdir()
    with pytest.raises(ValueError, match=pattern) as err:
        pi.restore_seeds(store, checkout, private, "inputs-1", receipt["manifest_sha256"])
    assert "missing required" in str(err.value)
    assert not (checkout / "muse_handoff").exists()


def test_restore_fails_when_geocode_receipt_does_not_match_output(tmp_path, monkeypatch):
    root = owner_tree(tmp_path)
    recon = root / "analytics/exports/geocode_reconciliation.json"
    value = json.loads(recon.read_text(encoding="utf-8"))
    value["output_sha256"] = "0" * 64
    recon.write_text(json.dumps(value), encoding="utf-8")
    store = m.Store(MemoryS3(), "private")
    receipt = m.save(store, root, "inputs-1", "a" * 40)
    monkeypatch.setattr(pi, "rebuild_seeds", lambda *a: pytest.fail("must not build"))
    checkout, private = clean_checkout(tmp_path), tmp_path / "private"
    private.mkdir()
    with pytest.raises(ValueError, match="does not match"):
        pi.restore_seeds(store, checkout, private, "inputs-1", receipt["manifest_sha256"])


def test_restore_fails_clearly_when_w_question_input_is_missing(tmp_path, monkeypatch):
    root = owner_tree(tmp_path)
    (root / "muse_handoff/returns/worship_location_WP0002.csv").write_bytes(b"subject_id\n1\n")
    (root / "muse_handoff/returns/recheck/worship_location_WP0002.csv").write_bytes(
        b"row_key,group\n1,worship\n"
    )
    store = m.Store(MemoryS3(), "private")
    receipt = m.save(store, root, "inputs-1", "a" * 40)
    monkeypatch.setattr(pi, "rebuild_seeds", lambda *a: pytest.fail("must not build"))
    checkout, private = clean_checkout(tmp_path), tmp_path / "private"
    private.mkdir()
    with pytest.raises(ValueError, match="WP-0002/worship_location_input.csv"):
        pi.restore_seeds(store, checkout, private, "inputs-1", receipt["manifest_sha256"])


def test_restore_moves_staged_tree_without_copying(tmp_path, monkeypatch):
    root = owner_tree(tmp_path)
    store = m.Store(MemoryS3(), "private")
    receipt = m.save(store, root, "inputs-1", "a" * 40)
    monkeypatch.setattr(pi, "rebuild_seeds", fake_build)
    monkeypatch.setattr(pi.shutil, "copytree",
                        lambda *a, **kw: pytest.fail("restore must move, not copy"))
    checkout, private = clean_checkout(tmp_path), tmp_path / "private"
    private.mkdir()
    result = pi.restore_seeds(store, checkout, private, "inputs-1", receipt["manifest_sha256"])
    assert result == {"files": len(STATE), "matched": len(STATE), "seeds": len(pi.PRIVATE_SEEDS)}
    assert not (private / "restored").exists()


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


# --- fresh inputs pointer (publish-inputs + restore-seeds --latest) ----------

def test_publish_inputs_and_restore_latest_roundtrip(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    client = MemoryS3()
    store = m.Store(client, "private")
    root = owner_tree(tmp_path)
    t1 = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)

    first = pi.publish_inputs(store, root, "a" * 40, now=t1)
    assert first["action"] == "uploaded"
    assert pi.LATEST_INPUTS_KEY in client.objects

    # Unchanged local tree performs zero R2 writes.
    puts_after_first = len(client.puts)
    same = pi.publish_inputs(store, root, "a" * 40, now=t1 + timedelta(hours=2))
    assert same["action"] == "unchanged"
    assert same["run_id"] == first["run_id"]
    assert len(client.puts) == puts_after_first

    # Mutating a return file uploads a new immutable run and advances latest.json via CAS.
    (root / "muse_handoff/returns/received.csv").write_bytes(
        b"file,received_at\nresults_A.csv,2026-05-01\nresults_B.csv,2026-12-16\n"
    )
    second = pi.publish_inputs(store, root, "b" * 40, now=t1 + timedelta(hours=4))
    assert second["action"] == "uploaded"
    assert second["run_id"] != first["run_id"]

    # Clean checkout restores the newest snapshot via --latest and verifies every hash.
    monkeypatch.setattr(pi, "rebuild_seeds", fake_build)
    checkout, private = clean_checkout(tmp_path), tmp_path / "private"
    private.mkdir()
    result = pi.restore_latest_seeds(store, checkout, private)
    assert result == {"files": len(STATE), "matched": len(STATE), "seeds": len(pi.PRIVATE_SEEDS)}
    assert b"results_B.csv" in (checkout / "muse_handoff/returns/received.csv").read_bytes()
    inputs = json.loads((private / "inputs.json").read_text())
    assert inputs["state_run_id"] == second["run_id"]
    assert inputs["manifest_sha256"] == second["manifest_sha256"]


def test_publish_inputs_conflict_and_monotonic_timestamp_fail_closed(tmp_path):
    from datetime import datetime, timedelta, timezone
    client = MemoryS3()
    store = m.Store(client, "private")
    root = owner_tree(tmp_path)
    t1 = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)
    first = pi.publish_inputs(store, root, "a" * 40, now=t1)

    (root / "muse_handoff/returns/results_WP0001.csv").write_bytes(b"church_id\n2\n")
    with pytest.raises(ValueError, match="timestamp not increasing"):
        pi.publish_inputs(store, root, "a" * 40, now=t1)

    client.conflict_latest = True
    with pytest.raises(ClientError):
        pi.publish_inputs(store, root, "a" * 40, now=t1 + timedelta(hours=1))
    # Previous complete pointer stays intact on CAS conflict.
    latest, _ = pi.read_latest_inputs(store)
    assert latest["run_id"] == first["run_id"]


def test_publish_inputs_reads_registry_received_and_rejects_other_symlinks(tmp_path):
    from datetime import datetime, timezone
    root = owner_tree(tmp_path)
    (root / "muse_handoff/returns/received.csv").unlink()
    reg = tmp_path / "registries"
    reg.mkdir()
    (reg / "received.csv").write_bytes(b"file,received_at\nresults_WP0100.csv,2026-12-16\n")

    # Absent in returns/: pulled cleanly from registry_dir.
    client = MemoryS3()
    store = m.Store(client, "private")
    rec = pi.publish_inputs(store, root, "a" * 40, registry_dir=reg,
                            now=datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc))
    assert rec["files"] == len(STATE)

    # Direct symlink returns/received.csv -> registry_dir/received.csv is allowed.
    (root / "muse_handoff/returns/received.csv").symlink_to(reg / "received.csv")
    rec2 = pi.publish_inputs(store, root, "a" * 40, registry_dir=reg,
                             now=datetime(2026, 12, 16, 21, 0, tzinfo=timezone.utc))
    assert rec2["action"] == "unchanged"

    # Any other symlink is still rejected.
    secret = tmp_path / "secret.txt"
    secret.write_text("do-not-upload")
    (root / "muse_handoff/returns/leak.csv").symlink_to(secret)
    with pytest.raises(ValueError, match="state symlink"):
        pi.publish_inputs(store, root, "a" * 40, registry_dir=reg,
                          now=datetime(2026, 12, 16, 22, 0, tzinfo=timezone.utc))


def test_restore_latest_fails_closed_on_missing_or_tampered_pointer_or_manifest(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    client = MemoryS3()
    store = m.Store(client, "private")
    checkout, private = clean_checkout(tmp_path), tmp_path / "p0"
    private.mkdir()
    with pytest.raises(ValueError, match="no latest inputs"):
        pi.restore_latest_seeds(store, checkout, private)

    rec = pi.publish_inputs(store, owner_tree(tmp_path), "a" * 40,
                            now=datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc))
    # Tampered manifest hash in pointer fails before touching checkout.
    bad_pointer = json.loads(client.objects[pi.LATEST_INPUTS_KEY])
    bad_pointer["manifest_sha256"] = "0" * 64
    client.objects[pi.LATEST_INPUTS_KEY] = json.dumps(bad_pointer).encode()
    p1 = tmp_path / "p1"
    p1.mkdir()
    with pytest.raises(ValueError, match="manifest hash mismatch"):
        pi.restore_latest_seeds(store, checkout, p1)
    assert not (checkout / "muse_handoff").exists()

    # Restoring pointer, then tampering with a blob fails integrity check too.
    bad_pointer["manifest_sha256"] = rec["manifest_sha256"]
    client.objects[pi.LATEST_INPUTS_KEY] = json.dumps(bad_pointer).encode()
    manifest = json.loads(client.objects[m.manifest_key(rec["run_id"])])
    blob_key = f"{m.PREFIX}/blobs/{manifest['files'][0]['sha256']}"
    client.objects[blob_key] = b"x" * manifest["files"][0]["size"]
    p2 = tmp_path / "p2"
    p2.mkdir()
    with pytest.raises(ValueError, match="blob integrity"):
        pi.restore_latest_seeds(store, checkout, p2)
    assert not (checkout / "muse_handoff").exists()


def test_cli_publish_and_restore_latest_are_status_only_and_reject_mixed_args(tmp_path, monkeypatch, capsys):
    client = MemoryS3()

    class FakeR2:
        bucket = "private"
        def _ensure(self):
            return client

    monkeypatch.setenv("R2_PRIVATE_CONFIRMED", "true")
    import backend.scrapers_v2.r2 as r2_mod
    monkeypatch.setattr(r2_mod, "R2Client", FakeR2)
    monkeypatch.setattr(pi, "rebuild_seeds", fake_build)

    root = owner_tree(tmp_path)
    receipt = tmp_path / "upload.json"
    rc = pi.main(["publish-inputs", "--root", str(root), "--revision", "a" * 40,
                  "--receipt", str(receipt)])
    assert rc == 0
    pub_out = json.loads(capsys.readouterr().out)
    assert pub_out == {"step": "private_inputs_publish_inputs", "status": "ok",
                       "action": "uploaded", "files": len(STATE),
                       "bytes": sum(len(v) for v in STATE.values())}
    saved = json.loads(receipt.read_text())
    assert saved["manifest_sha256"] not in json.dumps(pub_out)

    checkout = clean_checkout(tmp_path)
    rc2 = pi.main(["restore-seeds", "--latest", "--checkout", str(checkout),
                   "--private-dir", str(tmp_path / "priv")])
    assert rc2 == 0
    rest_out = json.loads(capsys.readouterr().out)
    assert rest_out == {"step": "private_inputs_restore_seeds", "status": "ok",
                        "files": len(STATE), "matched": len(STATE),
                        "seeds": len(pi.PRIVATE_SEEDS)}

    # Mixing --latest and --run-id fails argument validation.
    with pytest.raises(SystemExit) as err:
        pi.main(["restore-seeds", "--latest", "--run-id", "x",
                 "--private-dir", str(tmp_path / "bad")])
    assert err.value.code == 2
    assert json.loads(capsys.readouterr().out) == {"step": "state_arguments", "status": "failed"}


def test_publish_inputs_skips_unchanged_blobs_and_commits_in_order(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    client = MemoryS3()
    store = m.Store(client, "private")
    root = owner_tree(tmp_path)
    t1 = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)

    first = pi.publish_inputs(store, root, "a" * 40, now=t1)
    assert first["action"] == "uploaded"
    first_blob_puts = [k for k in client.puts if "/blobs/" in k]
    assert len(first_blob_puts) == len(STATE)
    # Ordering: all blobs, then manifest, then latest.json last.
    first_manifest_key = m.manifest_key(first["run_id"])
    assert client.puts[-2] == first_manifest_key
    assert client.puts[-1] == pi.LATEST_INPUTS_KEY

    # Modify 1 file and add 1 file duplicating existing content: only 1 new blob is uploaded.
    new_received = b"file,received_at\nresults_A.csv,2026-05-01\nresults_C.csv,2026-12-16\n"
    (root / "muse_handoff/returns/received.csv").write_bytes(new_received)
    dup_path = root / "muse_handoff/returns/new_candidates_E.csv"
    dup_path.write_bytes(STATE["muse_handoff/returns/results_WP0001.csv"])
    client.puts.clear()

    second = pi.publish_inputs(store, root, "b" * 40, now=t1 + timedelta(hours=24))
    assert second["action"] == "uploaded"
    second_blob_puts = [k for k in client.puts if "/blobs/" in k]
    assert second_blob_puts == [f"{m.PREFIX}/blobs/{m.digest(new_received)}"]
    assert client.puts[-2] == m.manifest_key(second["run_id"])
    assert client.puts[-1] == pi.LATEST_INPUTS_KEY

    # Restoring the incremental snapshot recovers all unchanged and changed files cleanly.
    monkeypatch.setattr(pi, "rebuild_seeds", fake_build)
    checkout, private = clean_checkout(tmp_path), tmp_path / "priv-inc"
    private.mkdir()
    result = pi.restore_latest_seeds(store, checkout, private)
    assert result["files"] == len(STATE) + 1
    assert (checkout / "muse_handoff/returns/received.csv").read_bytes() == new_received
    assert (checkout / "muse_handoff/returns/new_candidates_E.csv").read_bytes() == STATE["muse_handoff/returns/results_WP0001.csv"]

    # If the current manifest is tampered with, publish_inputs fails closed and writes nothing.
    client.puts.clear()
    client.objects[m.manifest_key(second["run_id"])] = b'{"tampered":true}'
    (root / "muse_handoff/returns/received.csv").write_bytes(b"file,received_at\nchanged\n")
    with pytest.raises(ValueError, match="manifest hash mismatch"):
        pi.publish_inputs(store, root, "c" * 40, now=t1 + timedelta(hours=48))
    assert client.puts == []


def test_publish_inputs_min_age_hours_and_manual_override(tmp_path, monkeypatch, capsys):
    from datetime import datetime, timedelta, timezone
    client = MemoryS3()
    store = m.Store(client, "private")
    root = owner_tree(tmp_path)
    t1 = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)

    # First upload succeeds even with min_age_hours=20 because latest.json does not exist yet.
    first = pi.publish_inputs(store, root, "a" * 40, now=t1, min_age_hours=20)
    assert first["action"] == "uploaded"

    # Within 20 hours, publish_inputs with min_age_hours=20 skips without scanning disk or writing R2.
    (root / "muse_handoff/returns/received.csv").write_bytes(b"file,received_at\nnew_1.csv,2026-12-16\n")
    client.puts.clear()
    monkeypatch.setattr(pi, "collect_inputs_inventory",
                        lambda *a, **kw: pytest.fail("should not scan disk when skipped_recent"))
    skipped = pi.publish_inputs(store, root, "a" * 40, now=t1 + timedelta(hours=19, minutes=59),
                                min_age_hours=20)
    assert skipped["action"] == "skipped_recent"
    assert skipped["run_id"] == first["run_id"]
    assert client.puts == []
    monkeypatch.undo()

    # Manual command without min_age_hours uploads immediately even within 20 hours.
    manual = pi.publish_inputs(store, root, "b" * 40, now=t1 + timedelta(hours=1))
    assert manual["action"] == "uploaded"
    assert manual["run_id"] != first["run_id"]

    # At >= 20 hours after the latest upload, min_age_hours=20 uploads the new change.
    (root / "muse_handoff/returns/received.csv").write_bytes(b"file,received_at\nnew_2.csv,2026-12-17\n")
    client.puts.clear()
    after_20h = pi.publish_inputs(store, root, "c" * 40, now=t1 + timedelta(hours=21),
                                  min_age_hours=20)
    assert after_20h["action"] == "uploaded"
    assert len([k for k in client.puts if "/blobs/" in k]) == 1

    # Negative min_age_hours is rejected.
    with pytest.raises(ValueError, match="invalid min_age_hours"):
        pi.publish_inputs(store, root, "c" * 40, now=t1 + timedelta(hours=45), min_age_hours=-1)

    # CLI --min-age-hours prints status-only JSON when skipped_recent.
    cli_client = MemoryS3()
    cli_store = m.Store(cli_client, "private")
    now_utc = datetime.now(timezone.utc)
    pi.publish_inputs(cli_store, root, "d" * 40, now=now_utc - timedelta(hours=1))

    class FakeR2:
        bucket = "private"
        def _ensure(self):
            return cli_client

    monkeypatch.setenv("R2_PRIVATE_CONFIRMED", "true")
    import backend.scrapers_v2.r2 as r2_mod
    monkeypatch.setattr(r2_mod, "R2Client", FakeR2)
    receipt = tmp_path / "recent-receipt.json"
    rc = pi.main(["publish-inputs", "--root", str(root), "--revision", "d" * 40,
                  "--receipt", str(receipt), "--min-age-hours", "20"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok" and out["action"] == "skipped_recent"
    assert set(out) == {"step", "status", "action", "files", "bytes"}


def test_collect_inputs_inventory_limit_errors_name_limit_without_filenames(tmp_path, monkeypatch):
    root = owner_tree(tmp_path)
    monkeypatch.setattr(m, "MAX_FILES", 2)
    with pytest.raises(ValueError) as err:
        pi.collect_inputs_inventory(root)
    msg = str(err.value)
    assert "file count limit" in msg and "3 > 2" in msg
    assert "received.csv" not in msg and "manifest.csv" not in msg
    monkeypatch.undo()

    monkeypatch.setattr(m, "MAX_TOTAL", 10)
    with pytest.raises(ValueError) as err:
        pi.collect_inputs_inventory(root)
    msg = str(err.value)
    assert "total size limit" in msg and "> 10" in msg
    assert "received.csv" not in msg


def test_publish_inputs_failed_blob_never_writes_manifest_or_latest(tmp_path):
    from datetime import datetime, timezone

    class FailingBlobS3(MemoryS3):
        def put_object(self, *, Bucket, Key, Body, IfNoneMatch=None, IfMatch=None, **kw):
            if "/blobs/" in Key:
                time.sleep(0.01)
                if Key.endswith(m.digest(STATE["muse_handoff/returns/results_WP0001.csv"])):
                    raise RuntimeError("transient R2 error")
            return super().put_object(Bucket=Bucket, Key=Key, Body=Body,
                                      IfNoneMatch=IfNoneMatch, IfMatch=IfMatch, **kw)

    client = FailingBlobS3()
    store = m.Store(client, "private")
    with pytest.raises(RuntimeError, match="transient R2 error"):
        pi.publish_inputs(store, owner_tree(tmp_path), "a" * 40, run_id="run-fail",
                          now=datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc))
    assert m.manifest_key("run-fail") not in client.objects
    assert pi.LATEST_INPUTS_KEY not in client.objects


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
