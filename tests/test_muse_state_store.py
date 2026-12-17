import io
import json
import logging
import threading
import time

import pytest
from botocore.exceptions import ClientError

from backend.scrapers_v2 import r2 as r2_mod
from scripts import muse_state_store as m


class MemoryS3:
    def __init__(self):
        self.objects = {}
        self.fail_blob = False
        self._lock = threading.Lock()

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch, **kw):
        assert IfNoneMatch == "*"
        assert Key.startswith(m.PREFIX + "/")
        if self.fail_blob and "/blobs/" in Key:
            raise RuntimeError("private phone 650-555-0100 and secret")
        with self._lock:
            if Key in self.objects:
                raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
            self.objects[Key] = Body

    def get_object(self, *, Bucket, Key):
        with self._lock:
            data = self.objects[Key]
        return {"Body": io.BytesIO(data)}


def source(tmp_path):
    root = tmp_path / "source"
    for name, data in {"muse_handoff/returns/received.csv": b"private\n",
                       "muse_handoff/returns/recheck/history/x.json": b'{"old":true}',
                       "muse_handoff/outbox/status.csv": b"state\n",
                       "analytics/exports/geocode_ledger.csv": b"ledger\n"}.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    (root / ".env").write_text("do not upload")
    return root


def test_roundtrip_preserves_bytes_and_excludes_unrelated_files(tmp_path):
    root, client = source(tmp_path), MemoryS3()
    store = m.Store(client, "private")
    receipt = m.save(store, root, "run-1", "a" * 40)
    assert receipt["files"] == 4
    target = tmp_path / "restored"
    assert m.restore(store, target, "run-1", receipt["manifest_sha256"])["files"] == 4
    assert sorted(p.relative_to(root) for p in root.rglob("*") if p.is_file() and p.name != ".env") == sorted(p.relative_to(target) for p in target.rglob("*") if p.is_file())
    for path in target.rglob("*"):
        if path.is_file():
            assert path.read_bytes() == (root / path.relative_to(target)).read_bytes()
            assert path.stat().st_mode & 0o777 == 0o600
    assert b"do not upload" not in client.objects.values()
    assert m.save(store, root, "run-1", "a" * 40) == receipt


def test_changed_state_cannot_replace_completed_run(tmp_path):
    root, client = source(tmp_path), MemoryS3()
    store = m.Store(client, "private")
    m.save(store, root, "run-1", "a" * 40)
    old = client.objects[m.manifest_key("run-1")]
    (root / "muse_handoff/outbox/status.csv").write_text("new")
    with pytest.raises(ValueError):
        m.save(store, root, "run-1", "a" * 40)
    assert client.objects[m.manifest_key("run-1")] == old


def test_failed_upload_never_commits_manifest(tmp_path):
    root, client = source(tmp_path), MemoryS3()
    client.fail_blob = True
    with pytest.raises(RuntimeError):
        m.save(m.Store(client, "private"), root, "run-1", "a" * 40)
    assert m.manifest_key("run-1") not in client.objects


@pytest.mark.parametrize("damage", ["manifest", "blob", "missing_blob"])
def test_corruption_or_incomplete_remote_data_never_installs_destination(tmp_path, damage):
    root, client = source(tmp_path), MemoryS3()
    store = m.Store(client, "private")
    receipt = m.save(store, root, "run-1", "a" * 40)
    key = m.manifest_key("run-1") if damage == "manifest" else next(k for k in client.objects if "/blobs/" in k)
    if damage == "missing_blob":
        del client.objects[key]
    else:
        client.objects[key] = b"corrupt"
    with pytest.raises((ValueError, KeyError)):
        m.restore(store, tmp_path / "restored", "run-1", receipt["manifest_sha256"])
    assert not (tmp_path / "restored").exists()
    assert not list(tmp_path.glob(".muse-restore-*"))


@pytest.mark.parametrize("bad", ["../../outside", "muse_handoff/returns/../../outside", "/etc/passwd", "raw_html/x", "muse_handoff/returns/./x", "muse_handoff/returns\\x"])
def test_manifest_paths_cannot_escape_state_trees(bad):
    with pytest.raises(ValueError):
        m.safe_path(bad)


def test_symlinks_and_existing_destination_are_rejected(tmp_path):
    root, client = source(tmp_path), MemoryS3()
    store = m.Store(client, "private")
    receipt = m.save(store, root, "run-1", "a" * 40)
    with pytest.raises(ValueError):
        m.restore(store, root, "run-1", receipt["manifest_sha256"])
    (root / "muse_handoff/returns/leak").symlink_to(root / ".env")
    with pytest.raises(ValueError):
        m.save(store, root, "run-2", "a" * 40)
    assert m.manifest_key("run-2") not in client.objects


def test_public_failure_log_does_not_echo_exception_or_sdk_logs(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("R2_PRIVATE_CONFIRMED", "true")
    def fail(self):
        print("private excerpt")
        logging.error("personal phone 6505550100")
        raise RuntimeError("token=SECRET")
    monkeypatch.setattr(m.R2Client, "_ensure", fail)
    assert m.main(["save", "--root", str(tmp_path), "--run-id", "r1", "--revision", "a" * 40, "--receipt", str(tmp_path / "receipt.json")]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"step": "state_save", "status": "failed"}
    assert captured.err == ""


def test_public_success_log_contains_only_status_and_counts(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("R2_PRIVATE_CONFIRMED", "true")
    client, root = MemoryS3(), source(tmp_path)
    monkeypatch.setattr(m.R2Client, "_ensure", lambda self: client)
    assert m.main(["save", "--root", str(root), "--run-id", "r1", "--revision", "a" * 40, "--receipt", str(tmp_path / "receipt.json")]) == 0
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert set(result) == {"step", "status", "files", "bytes"}
    assert result["files"] == 4 and result["status"] == "ok"
    assert captured.err == ""


def test_only_redownloadable_irs_source_is_excluded(tmp_path):
    root = source(tmp_path)
    raw = root / 'analytics/exports/irs/eo_ca.csv'
    raw.parent.mkdir()
    with raw.open('wb') as out:
        out.truncate(m.MAX_FILE + 1)
    derived = raw.with_name('leads_ca.csv')
    derived.write_bytes(b'lead_id\nfixture\n')
    client = MemoryS3()
    store = m.Store(client, 'private')
    receipt = m.save(store, root, 'excluding-public-source', 'a' * 40)
    manifest = json.loads(client.objects[m.manifest_key('excluding-public-source')])
    names = {e['path'] for e in manifest['files']}
    assert 'analytics/exports/irs/eo_ca.csv' not in names
    assert 'analytics/exports/irs/leads_ca.csv' in names
    assert manifest['exclusion_policy'] == m.EXCLUSIONS
    target = tmp_path / 'restored'
    m.restore(store, target, 'excluding-public-source', receipt['manifest_sha256'])
    assert not (target / raw.relative_to(root)).exists()
    assert (target / derived.relative_to(root)).read_bytes() == derived.read_bytes()
    assert raw.stat().st_size == m.MAX_FILE + 1  # never deletes the owner's source
    # A different IRS file still must obey the original per-file bound.
    with derived.open('wb') as out:
        out.truncate(m.MAX_FILE + 1)
    with pytest.raises(ValueError, match='invalid state file'):
        m.save(store, root, 'other-large-file', 'a' * 40)
    derived.unlink()
    raw.unlink()
    raw.symlink_to(root / '.env')
    with pytest.raises(ValueError, match='state symlink'):
        m.inventory(root)


def test_legacy_manifest_without_exclusion_policy_still_restores(tmp_path):
    root, client = source(tmp_path), MemoryS3()
    store = m.Store(client, 'private')
    m.save(store, root, 'legacy', 'a' * 40)
    key = m.manifest_key('legacy')
    manifest = json.loads(client.objects[key])
    manifest.pop('exclusion_policy')
    data = json.dumps(manifest).encode()
    client.objects[key] = data
    m.restore(store, tmp_path / 'restored', 'legacy', m.digest(data))


def test_shared_limits_fit_150k_files_and_5gib_with_matching_manifest():
    assert m.MAX_FILE == 32 * 1024 * 1024
    assert m.MAX_FILES == 150000
    assert m.MAX_TOTAL == 5 * 1024 * 1024 * 1024
    assert m.DEFAULT_WORKERS == 16
    assert r2_mod.MAX_POOL_CONNECTIONS >= m.DEFAULT_WORKERS
    # A 150,000-entry manifest with realistic paths fits inside MAX_MANIFEST.
    sample_entry = json.dumps({
        "path": "muse_handoff/returns/recheck/history/results_WP-09999_second_pass.json",
        "sha256": "a" * 64,
        "size": 20480,
    }, sort_keys=True, separators=(",", ":")).encode()
    assert (len(sample_entry) + 1) * m.MAX_FILES < m.MAX_MANIFEST


def test_limit_errors_name_exact_limit_with_numbers_and_no_filenames(tmp_path, monkeypatch):
    root = tmp_path / "source"
    secret_names = [
        "muse_handoff/returns/secret_church_alpha.csv",
        "muse_handoff/returns/secret_church_beta.csv",
        "muse_handoff/outbox/secret_church_gamma.csv",
    ]
    for idx, rel in enumerate(secret_names):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(f"payload-{idx}-0123456789".encode())

    # File count limit
    monkeypatch.setattr(m, "MAX_FILES", 2)
    with pytest.raises(ValueError) as err:
        m.inventory(root)
    msg = str(err.value)
    assert "file count limit" in msg and "3 > 2" in msg
    assert not any(name.split("/")[-1] in msg for name in secret_names)
    monkeypatch.undo()

    # Total size limit
    monkeypatch.setattr(m, "MAX_TOTAL", 25)
    with pytest.raises(ValueError) as err:
        m.inventory(root)
    msg = str(err.value)
    assert "total size limit" in msg and "> 25" in msg
    assert not any(name.split("/")[-1] in msg for name in secret_names)
    monkeypatch.undo()

    # Per-file size limit
    monkeypatch.setattr(m, "MAX_FILE", 5)
    with pytest.raises(ValueError) as err:
        m.inventory(root)
    msg = str(err.value)
    assert "file size limit" in msg and "> 5" in msg
    assert not any(name.split("/")[-1] in msg for name in secret_names)
    monkeypatch.undo()

    # Manifest size limit
    monkeypatch.setattr(m, "MAX_MANIFEST", 50)
    with pytest.raises(ValueError) as err:
        m.save(m.Store(MemoryS3(), "private"), root, "tiny-manifest", "a" * 40)
    msg = str(err.value)
    assert "manifest size limit" in msg and "> 50" in msg
    assert not any(name.split("/")[-1] in msg for name in secret_names)


def test_parallel_save_and_restore_verify_hashes_and_commit_manifest_last(tmp_path):
    root = tmp_path / "source"
    expected = {}
    for i in range(24):
        rel = f"muse_handoff/returns/pkg_{i:02d}/file.csv"
        data = f"row,{i},content\n".encode()
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        expected[rel] = data

    class ConcurrentS3(MemoryS3):
        def __init__(self):
            super().__init__()
            self.active_puts = 0
            self.max_concurrent_puts = 0
            self.active_gets = 0
            self.max_concurrent_gets = 0
            self.events = []
            self.fail_on_put = None

        def put_object(self, *, Bucket, Key, Body, IfNoneMatch, **kw):
            with self._lock:
                self.active_puts += 1
                self.max_concurrent_puts = max(self.max_concurrent_puts, self.active_puts)
                self.events.append(("put_start", Key))
            try:
                if "/blobs/" in Key:
                    time.sleep(0.01)
                if self.fail_on_put and Key == self.fail_on_put:
                    raise RuntimeError("simulated blob upload error")
                super().put_object(Bucket=Bucket, Key=Key, Body=Body, IfNoneMatch=IfNoneMatch, **kw)
            finally:
                with self._lock:
                    self.active_puts -= 1
                    self.events.append(("put_done", Key))

        def get_object(self, *, Bucket, Key):
            with self._lock:
                self.active_gets += 1
                self.max_concurrent_gets = max(self.max_concurrent_gets, self.active_gets)
            try:
                if "/blobs/" in Key:
                    time.sleep(0.01)
                return super().get_object(Bucket=Bucket, Key=Key)
            finally:
                with self._lock:
                    self.active_gets -= 1

    client = ConcurrentS3()
    store = m.Store(client, "private")
    receipt = m.save(store, root, "parallel-run", "a" * 40)
    assert receipt["files"] == 24
    assert client.max_concurrent_puts >= 2

    # Every blob finished before the manifest started.
    mkey = m.manifest_key("parallel-run")
    manifest_start = client.events.index(("put_start", mkey))
    blob_dones = [i for i, (ev, k) in enumerate(client.events) if ev == "put_done" and "/blobs/" in k]
    assert len(blob_dones) == 24
    assert max(blob_dones) < manifest_start

    # Parallel restore verifies every byte and uses multiple workers.
    target = tmp_path / "restored"
    restored = m.restore(store, target, "parallel-run", receipt["manifest_sha256"])
    assert restored["files"] == 24
    assert client.max_concurrent_gets >= 2
    for rel, data in expected.items():
        assert (target / rel).read_bytes() == data
        assert (target / rel).stat().st_mode & 0o777 == 0o600

    # A single failing blob during parallel save prevents committing the manifest.
    client2 = ConcurrentS3()
    some_blob_key = f"{m.PREFIX}/blobs/{m.digest(expected['muse_handoff/returns/pkg_07/file.csv'])}"
    client2.fail_on_put = some_blob_key
    with pytest.raises(RuntimeError, match="simulated blob upload error"):
        m.save(m.Store(client2, "private"), root, "failed-parallel", "a" * 40)
    assert m.manifest_key("failed-parallel") not in client2.objects

    # A single corrupted blob during parallel restore leaves no destination or staging dir.
    client.objects[some_blob_key] = b"x" * len(expected["muse_handoff/returns/pkg_07/file.csv"])
    with pytest.raises(ValueError, match="blob integrity failure"):
        m.restore(store, tmp_path / "bad-restore", "parallel-run", receipt["manifest_sha256"])
    assert not (tmp_path / "bad-restore").exists()
    assert not list(tmp_path.glob(".muse-restore-*"))
