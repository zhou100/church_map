"""Private-store layout for the Mac sidecar rebuild.

These tests stage a throwaway checkout and a throwaway private store; they never
touch the real Drive store, the real sidecar or the real checkout state. They
exercise the staging half of rebuild_sidecar.sh (seed links in place, snapshot
install, optional state copy, dry run, seed-rebuild branch) and the delegation
and empty-sidecar messages. The state-tree copy tests also cover the retry and
final-failure paths used for a Google Drive File Provider that intermittently
returns EINTR while it hydrates a placeholder.
"""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

_ROOT = Path(__file__).resolve().parents[1]
REBUILD = _ROOT / "muse_handoff" / "mac" / "rebuild_sidecar.sh"
RESTORE = _ROOT / "muse_handoff" / "restore_from_bundle.sh"
INTAKE_CYCLE = _ROOT / "muse_handoff" / "intake_cycle.sh"
PRIVATE_SEEDS = (
    "muse_results.csv",
    "muse_candidates.csv",
    "source_checks.csv",
    "check_history.csv",
    "quality_reviews.csv",
    "geocodes.csv",
)


def _copy_lf(src: Path, dst: Path) -> None:
    """Copy a shell script as LF even when the developer checkout is CRLF."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(src.read_bytes().replace(b"\r\n", b"\n"))
    dst.chmod(0o755)


def _write_exec(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def _repo(tmp_path: Path, python_stub: str | None = None) -> Path:
    repo = tmp_path / "repo"
    (repo / "muse_handoff" / "mac").mkdir(parents=True)
    (repo / "muse_handoff" / "returns").mkdir()
    (repo / "muse_handoff" / "outbox").mkdir()
    (repo / "analytics" / "dbt" / "seeds").mkdir(parents=True)
    (repo / "analytics" / "exports").mkdir(parents=True)
    _copy_lf(REBUILD, repo / "muse_handoff" / "mac" / "rebuild_sidecar.sh")
    _copy_lf(RESTORE, repo / "muse_handoff" / "restore_from_bundle.sh")
    for helper in ("private_env.sh", "intake_lock.sh"):
        _copy_lf(_ROOT / "muse_handoff" / helper, repo / "muse_handoff" / helper)
    _copy_lf(_ROOT / "muse_handoff" / "mac" / "pg_target.sh",
             repo / "muse_handoff" / "mac" / "pg_target.sh")
    _copy_lf(_ROOT / "muse_handoff" / "mac" / "pg_start.sh",
             repo / "muse_handoff" / "mac" / "pg_start.sh")
    venv = repo / "analytics" / ".venv" / "bin"
    venv.mkdir(parents=True)
    if python_stub is None:
        python_stub = f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n'
    _write_exec(venv / "python", python_stub)
    _write_exec(venv / "dbt", "#!/bin/sh\nexit 0\n")
    return repo


def _store(tmp_path: Path) -> Path:
    store = tmp_path / "private"
    seeds = store / "seeds"
    seeds.mkdir(parents=True)
    for name in PRIVATE_SEEDS:
        (seeds / name).write_text("church_id\n1\n", encoding="utf-8")
    (seeds / "dedup_auto.csv").write_text("candidate_id,church_id\n", encoding="utf-8")
    (seeds / "muse_manifest.csv").write_text(
        "church_id,name\n1,a\n2,b\n3,c\n", encoding="utf-8"
    )
    registries = store / "registries"
    (registries / "manifests").mkdir(parents=True)
    (registries / "status.csv").write_text("wp_id,state\n", encoding="utf-8")
    (registries / "received.csv").write_text("file,received_at\n", encoding="utf-8")

    analytics = store / "124-analytics"
    analytics.mkdir()
    db = analytics / "churches-snapshot.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE Churches (church_id integer, name text, address text, city text, "
                "state text, zip_code text, latitude real, longitude real, website text, "
                "phone text, source text, external_id text, denomination text, google_address text)")
    con.execute("INSERT INTO Churches VALUES (1,'Synthetic','1 Main St','San Mateo','CA','94401',"
                "37.5,-122.3,'','','osm','1','','')")
    con.commit()
    con.close()
    _write_snapshot_receipt(db)
    return store


def _write_snapshot_receipt(db: Path, sha: str | None = None) -> None:
    payload = {
        "file": db.name,
        "bytes": db.stat().st_size,
        "sha256": sha or hashlib.sha256(db.read_bytes()).hexdigest(),
        "rows": 1,
    }
    (db.parent / "churches-snapshot.json").write_text(json.dumps(payload), encoding="utf-8")


def _env(tmp_path: Path, **overrides):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    drive = tmp_path / "drive"
    drive.mkdir(exist_ok=True)
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(home),
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "CHURCHMAP_INTAKE_ENV": str(home / "absent.env"),
            "CHURCHMAP_PRIVATE_DIR": str(tmp_path / "private"),
            "CHURCHMAP_DRIVE": str(drive),
            "CHURCHMAP_PG_DIR": str(tmp_path / "pg"),
            "CHURCHMAP_PG_BIN": str(tmp_path / "pgbin"),
            "CHURCHMAP_PG_SOCKET": str(tmp_path / "pgsock"),
            "ANALYTICS_PGPORT": "55499",
        }
    )
    env.update(overrides)
    return env


def _run(repo: Path, *args: str, env=None, script: Path | None = None):
    return subprocess.run(
        ["bash", str(script or repo / "muse_handoff" / "mac" / "rebuild_sidecar.sh"), *args],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _failing_cp(tmp_path: Path, *, fail_first: int = 0, fail_all: bool = False) -> Path:
    """A `cp` stub that fails copies into a restored tree, like a Drive EINTR.

    rebuild_sidecar.sh must retry a transient File Provider error instead of
    aborting the whole restore. The stub fails only copies whose destination is
    inside returns/outbox/exports; seed and manifest staging still uses the real
    cp, so a failure here is attributable to the tree copy.
    """
    real_cp = shutil.which("cp")
    assert real_cp, "the test host has no cp"
    bindir = tmp_path / "stub-bin"
    bindir.mkdir()
    counter = tmp_path / "cp-calls"
    limit = "always" if fail_all else str(fail_first)
    _write_exec(
        bindir / "cp",
        f"""#!/bin/sh
last=""
for arg in "$@"; do last="$arg"; done
case "$last" in
  */returns/*|*/outbox/*|*/exports/*) ;;
  *) exec {shlex.quote(real_cp)} "$@" ;;
esac
n=0
[ -f {shlex.quote(str(counter))} ] && n=$(cat {shlex.quote(str(counter))})
n=$((n + 1))
printf '%s\\n' "$n" > {shlex.quote(str(counter))}
if [ "{limit}" = always ] || [ "$n" -le "{limit}" ]; then
  echo "cp: Interrupted system call" >&2
  exit 1
fi
exec {shlex.quote(real_cp)} "$@"
""",
    )
    return bindir


def _copy_env(tmp_path: Path, bindir: Path, attempts: str = "4"):
    return _env(
        tmp_path,
        PATH=f"{bindir}:/usr/bin:/bin:/usr/sbin:/sbin",
        CHURCHMAP_COPY_ATTEMPTS=attempts,
        CHURCHMAP_COPY_RETRY_DELAY="0",
    )


def _corrupting_cp(tmp_path: Path, case_pattern: str) -> Path:
    """A `cp` stub that exits 0 but writes bad content for matching sources."""
    real_cp = shutil.which("cp")
    assert real_cp, "the test host has no cp"
    bindir = tmp_path / "corrupt-bin"
    bindir.mkdir()
    _write_exec(
        bindir / "cp",
        f"""#!/bin/sh
src=""
dst=""
for arg in "$@"; do
  case "$arg" in
    -*) ;;
    *) if [ -z "$src" ]; then src="$arg"; else dst="$arg"; fi ;;
  esac
done
case "$src" in
  {case_pattern})
    printf 'corrupt copy\\n' > "$dst"
    exit 0
    ;;
esac
exec {shlex.quote(real_cp)} "$@"
""",
    )
    return bindir


def test_stages_store_in_place_and_installs_snapshot(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    proc = _run(repo, "--from", str(store), "--no-build", env=_env(tmp_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert f"private seeds are used in place from {store / 'seeds'}" in proc.stdout
    for name in PRIVATE_SEEDS:
        dst = repo / "analytics" / "dbt" / "seeds" / name
        assert dst.is_symlink(), name
        assert dst.resolve() == (store / "seeds" / name).resolve()
        assert (store / "seeds" / name).read_text(encoding="utf-8") == "church_id\n1\n"
    assert (repo / "analytics" / "dbt" / "seeds" / "dedup_auto.csv").is_symlink()
    manifest = repo / "analytics" / "dbt" / "seeds" / "muse_manifest.csv"
    assert not manifest.is_symlink()
    assert manifest.read_bytes() == (store / "seeds" / "muse_manifest.csv").read_bytes()
    assert (repo / "holyhub.db").read_bytes() == (store / "124-analytics" / "churches-snapshot.db").read_bytes()


def test_second_run_is_idempotent(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    env = _env(tmp_path)
    first = _run(repo, "--from", str(store), "--no-build", env=env)
    assert first.returncode == 0, first.stdout + first.stderr
    before = {p.name: p.read_bytes() for p in (repo / "analytics" / "dbt" / "seeds").iterdir()}
    second = _run(repo, "--from", str(store), "--no-build", env=env)
    assert second.returncode == 0, second.stdout + second.stderr
    assert "kept the existing holyhub.db (same snapshot)" in second.stdout
    assert "analytics/dbt/seeds/muse_results.csv already linked" in second.stdout
    assert "kept the existing muse_manifest.csv" in second.stdout
    for path in (repo / "analytics" / "dbt" / "seeds").iterdir():
        assert path.read_bytes() == before[path.name]


def test_manifest_follows_the_store_seeds_even_when_the_local_copy_is_not_smaller(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    dst = repo / "analytics" / "dbt" / "seeds" / "muse_manifest.csv"
    # Same line count as the store's manifest (4), but a different generation.
    dst.write_text("church_id,name\n" + "".join(f"{i},x\n" for i in range(1, 10)), encoding="utf-8")
    more = _run(repo, "--from", str(store), "--no-build", env=_env(tmp_path))
    assert more.returncode == 0, more.stdout + more.stderr
    assert "adopted the store's muse_manifest.csv" in more.stdout
    assert dst.read_bytes() == (store / "seeds" / "muse_manifest.csv").read_bytes()

    # Equal row count, different IDs: the linked store seeds need the store manifest.
    dst.write_text("church_id,name\n9,x\n8,y\n7,z\n", encoding="utf-8")
    equal = _run(repo, "--from", str(store), "--no-build", env=_env(tmp_path))
    assert equal.returncode == 0, equal.stdout + equal.stderr
    assert "adopted the store's muse_manifest.csv" in equal.stdout
    assert dst.read_bytes() == (store / "seeds" / "muse_manifest.csv").read_bytes()

    again = _run(repo, "--from", str(store), "--no-build", env=_env(tmp_path))
    assert again.returncode == 0, again.stdout + again.stderr
    assert "kept the existing muse_manifest.csv" in again.stdout


def test_a_store_manifest_that_does_not_pair_with_its_seeds_is_refused(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    (store / "seeds" / "muse_results.csv").write_text("church_id\n999\n", encoding="utf-8")
    proc = _run(repo, "--from", str(store), "--no-build", env=_env(tmp_path))
    assert proc.returncode == 1
    assert "muse_manifest.csv" in proc.stderr
    assert "refusing" in proc.stderr
    assert not (repo / "holyhub.db").exists()
    assert not (repo / "analytics" / "dbt" / "seeds" / "muse_results.csv").exists()


def test_store_generation_pointer_pins_its_seeds_and_manifest(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    seeds = store / "seeds"
    gen = seeds / ".generations" / "gen-1"
    gen.mkdir(parents=True)
    for name in PRIVATE_SEEDS:
        (gen / name).write_text("church_id\n1\n", encoding="utf-8")
    (gen / "dedup_auto.csv").write_text("candidate_id,church_id\n", encoding="utf-8")
    (gen / "muse_manifest.csv").write_text(
        "church_id,name\n1,generation\n2,b\n3,c\n", encoding="utf-8"
    )
    # Flat files from an older generation are still present; the pointer wins.
    (seeds / ".current").write_text("gen-1\n", encoding="utf-8")
    assert not (seeds / ".current").is_symlink()

    proc = _run(repo, "--from", str(store), "--no-build", env=_env(tmp_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    for name in PRIVATE_SEEDS:
        link = repo / "analytics" / "dbt" / "seeds" / name
        assert link.is_symlink(), name
        assert link.resolve() == (gen / name).resolve()
    manifest = repo / "analytics" / "dbt" / "seeds" / "muse_manifest.csv"
    assert manifest.read_bytes() == (gen / "muse_manifest.csv").read_bytes()


def test_flat_store_without_pointer_still_works_before_migration(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    seeds = store / "seeds"
    assert not (seeds / ".current").exists()
    assert not [p for p in seeds.rglob("*") if p.is_symlink()]

    proc = _run(repo, "--from", str(store), "--no-build", env=_env(tmp_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    for name in PRIVATE_SEEDS:
        link = repo / "analytics" / "dbt" / "seeds" / name
        assert link.is_symlink(), name
        assert link.resolve() == (seeds / name).resolve()
        assert link.read_text(encoding="utf-8") == "church_id\n1\n"
    manifest = repo / "analytics" / "dbt" / "seeds" / "muse_manifest.csv"
    assert manifest.read_bytes() == (seeds / "muse_manifest.csv").read_bytes()


def test_corrupt_generation_pointer_is_refused_not_flat_fallback(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    pointer = store / "seeds" / ".current"
    pointer.write_text("missing-generation\n", encoding="utf-8")
    proc = _run(repo, "--from", str(store), "--no-build", env=_env(tmp_path))
    assert proc.returncode == 1
    assert "generation" in proc.stderr
    assert "refusing" in proc.stderr
    assert "private seeds are missing" not in proc.stderr
    assert not (repo / "holyhub.db").exists()
    assert not (repo / "analytics" / "dbt" / "seeds" / "muse_results.csv").exists()


def test_dry_run_writes_nothing(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    proc = _run(repo, "--from", str(store), "--dry-run", env=_env(tmp_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "would link analytics/dbt/seeds/muse_results.csv" in proc.stdout
    assert "would adopt the store's muse_manifest.csv" in proc.stdout
    assert "would install" in proc.stdout
    assert "dry run complete; nothing was written" in proc.stdout
    assert not (repo / "holyhub.db").exists()
    assert list((repo / "analytics" / "dbt" / "seeds").iterdir()) == []


def test_missing_store_names_the_setting(tmp_path):
    repo = _repo(tmp_path)
    proc = _run(repo, "--from", str(tmp_path / "nope"), env=_env(tmp_path))
    assert proc.returncode == 1
    assert "private store not found" in proc.stderr
    assert "CHURCHMAP_PRIVATE_DIR" in proc.stderr


def test_missing_from_value_exits_promptly(tmp_path):
    repo = _repo(tmp_path)
    started = time.monotonic()
    proc = subprocess.run(
        ["bash", str(repo / "muse_handoff" / "mac" / "rebuild_sidecar.sh"), "--from"],
        cwd=str(repo), env=_env(tmp_path), capture_output=True, text=True, timeout=5,
    )
    elapsed = time.monotonic() - started
    assert proc.returncode != 0
    assert elapsed < 3, "a trailing --from must not stall argument parsing"
    assert "--from" in proc.stderr
    assert "path" in proc.stderr
    assert not (repo / "holyhub.db").exists()
    assert not list((repo / "analytics" / "dbt" / "seeds").iterdir())

    # The value-bearing form still works.
    store = _store(tmp_path)
    control = _run(repo, "--from", str(store), "--no-build", env=_env(tmp_path))
    assert control.returncode == 0, control.stdout + control.stderr


def test_missing_private_seed_stops_before_writing(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    (store / "seeds" / "geocodes.csv").unlink()
    proc = _run(repo, "--from", str(store), "--no-build", env=_env(tmp_path))
    assert proc.returncode == 1
    assert "private seeds are missing" in proc.stderr
    assert "geocodes.csv" in proc.stderr
    assert not (repo / "holyhub.db").exists()


def test_relative_from_path_installs_readable_seed_links(tmp_path):
    repo = _repo(tmp_path)
    store = _store(tmp_path)
    fixture = repo / "fixture-store"
    shutil.move(str(store), str(fixture))

    proc = _run(repo, "--from", "./fixture-store", "--no-db", env=_env(tmp_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert f"rebuild: private store is {fixture}" in proc.stdout
    for name in PRIVATE_SEEDS:
        link = repo / "analytics" / "dbt" / "seeds" / name
        assert link.is_symlink(), name
        assert link.exists(), name
        assert link.resolve() == (fixture / "seeds" / name).resolve()
        assert link.read_text(encoding="utf-8") == "church_id\n1\n"


def test_unresolvable_seed_link_is_an_error(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    seeds = repo / "analytics" / "dbt" / "seeds"
    seeds.mkdir(parents=True, exist_ok=True)
    (seeds / "muse_results.csv").symlink_to("missing.csv")

    proc = _run(repo, "--from", str(store), "--no-build", env=_env(tmp_path))
    assert proc.returncode == 1
    assert "required seed link does not resolve" in proc.stderr
    assert "muse_results.csv" in proc.stderr


def test_snapshot_receipt_mismatch_is_refused(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    _write_snapshot_receipt(store / "124-analytics" / "churches-snapshot.db", sha="0" * 64)
    proc = _run(repo, "--from", str(store), "--no-build", env=_env(tmp_path))
    assert proc.returncode == 1
    assert "snapshot sha256 does not match" in proc.stderr
    assert not (repo / "holyhub.db").exists()


def test_valid_snapshot_receipt_is_verified(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    proc = _run(repo, "--from", str(store), "--no-build", env=_env(tmp_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "snapshot receipt verified" in proc.stdout
    assert (repo / "holyhub.db").is_file()


@pytest.mark.parametrize(
    "damage", ["malformed", "missing-bytes", "missing-sha", "bytes", "sha"]
)
def test_snapshot_receipt_must_match_bytes_and_sha_before_install(tmp_path, damage):
    repo, store = _repo(tmp_path), _store(tmp_path)
    existing = repo / "holyhub.db"
    existing.write_bytes(b"existing sidecar state")
    db = store / "124-analytics" / "churches-snapshot.db"
    receipt = db.parent / "churches-snapshot.json"
    if damage == "malformed":
        receipt.write_text("{not json", encoding="utf-8")
    else:
        payload = json.loads(receipt.read_text(encoding="utf-8"))
        if damage == "missing-bytes":
            payload.pop("bytes")
        elif damage == "missing-sha":
            payload.pop("sha256")
        elif damage == "bytes":
            payload["bytes"] += 1
        elif damage == "sha":
            payload["sha256"] = "0" * 64
        receipt.write_text(json.dumps(payload), encoding="utf-8")

    proc = _run(repo, "--from", str(store), "--no-build", env=_env(tmp_path))
    assert proc.returncode == 1
    assert "snapshot receipt verified" not in proc.stdout
    assert existing.read_bytes() == b"existing sidecar state"
    if damage in ("malformed", "missing-bytes", "missing-sha"):
        assert "snapshot receipt is malformed" in proc.stderr
    elif damage == "bytes":
        assert "snapshot size" in proc.stderr
    else:
        assert "snapshot sha256 does not match" in proc.stderr


def test_optional_state_trees_are_copied(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    (store / "124-analytics" / "returns" / "recheck").mkdir(parents=True)
    (store / "124-analytics" / "returns" / "received.csv").write_text("file\n", encoding="utf-8")
    (store / "124-analytics" / "returns" / "recheck" / "history.csv").write_text("row\n", encoding="utf-8")
    proc = _run(repo, "--from", str(store), "--no-build", env=_env(tmp_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (repo / "muse_handoff" / "returns" / "received.csv").is_file()
    assert (repo / "muse_handoff" / "returns" / "recheck" / "history.csv").is_file()


def test_transient_tree_copy_error_is_retried_and_logged(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    returns = store / "124-analytics" / "returns"
    returns.mkdir()
    (returns / "results_A.csv").write_text("church_id\n1\n", encoding="utf-8")
    bindir = _failing_cp(tmp_path, fail_first=2)

    proc = _run(repo, "--from", str(store), "--no-build",
                env=_copy_env(tmp_path, bindir))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    restored = repo / "muse_handoff" / "returns" / "results_A.csv"
    assert restored.read_text(encoding="utf-8") == "church_id\n1\n"
    assert "retrying in 0s" in proc.stderr
    assert not list(restored.parent.glob(".churchmap-copy*"))

    log = (store / "rebuild_sidecar.log").read_text(encoding="utf-8")
    assert "=== rebuild started: target=" in log
    assert "copy muse_handoff/returns: 1 files from " in log
    assert "copying muse_handoff/returns/results_A.csv failed (attempt 1/4)" in log
    assert "copied muse_handoff/returns: 1 copied, 0 kept, 1 listed" in log
    assert "result: ok (state staged; --no-build)" in log


def test_tree_copy_failure_names_the_tree_and_is_logged(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    returns = store / "124-analytics" / "returns"
    returns.mkdir()
    (returns / "results_A.csv").write_text("church_id\n1\n", encoding="utf-8")
    bindir = _failing_cp(tmp_path, fail_all=True)

    proc = _run(repo, "--from", str(store), "--no-build",
                env=_copy_env(tmp_path, bindir, attempts="2"))
    assert proc.returncode == 1
    assert proc.stderr.count("could not copy the muse_handoff/returns tree") == 1
    assert "results_A.csv" in proc.stderr
    assert "rebuild_sidecar.log" in proc.stderr
    # No partial tree file, no half-installed snapshot.
    assert not (repo / "muse_handoff" / "returns" / "results_A.csv").exists()
    assert not list((repo / "muse_handoff" / "returns").glob(".churchmap-copy*"))
    assert not (repo / "holyhub.db").exists()

    log = (store / "rebuild_sidecar.log").read_text(encoding="utf-8")
    assert "Interrupted system call" in log
    assert "result: failed: could not copy the muse_handoff/returns tree" in log


def test_truncated_existing_tree_file_is_replaced(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    returns = store / "124-analytics" / "returns"
    returns.mkdir()
    (returns / "results_A.csv").write_text("church_id\n1\n2\n", encoding="utf-8")
    dst = repo / "muse_handoff" / "returns" / "results_A.csv"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text("church_id\n", encoding="utf-8")  # cut short by an earlier kill

    proc = _run(repo, "--from", str(store), "--no-build", env=_env(tmp_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert dst.read_text(encoding="utf-8") == "church_id\n1\n2\n"
    assert "does not match the store copy" in proc.stderr

    again = _run(repo, "--from", str(store), "--no-build", env=_env(tmp_path))
    assert again.returncode == 0, again.stdout + again.stderr
    assert "copied muse_handoff/returns (0 of 1 files; 1 already present)" in again.stdout


def test_failed_staged_snapshot_copy_preserves_previous_good_db(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    db = store / "124-analytics" / "churches-snapshot.db"
    first = _run(repo, "--from", str(store), "--no-build", env=_env(tmp_path))
    assert first.returncode == 0, first.stdout + first.stderr
    good = (repo / "holyhub.db").read_bytes()

    con = sqlite3.connect(db)
    con.execute("UPDATE Churches SET name = 'Updated synthetic snapshot'")
    con.commit()
    con.close()
    _write_snapshot_receipt(db)
    assert db.read_bytes() != good

    bindir = _corrupting_cp(tmp_path, "*/churches-snapshot.db")
    env = _env(
        tmp_path,
        PATH=f"{bindir}:/usr/bin:/bin:/usr/sbin:/sbin",
        CHURCHMAP_COPY_ATTEMPTS="2",
        CHURCHMAP_COPY_RETRY_DELAY="0",
    )
    proc = _run(repo, "--from", str(store), "--force", "--no-build", env=env)
    assert proc.returncode == 1
    assert (repo / "holyhub.db").read_bytes() == good
    assert "staged holyhub.db does not match the store receipt" in proc.stderr
    leftovers = [
        p.name for p in repo.iterdir()
        if p.name.startswith((".holyhub.db.stage", ".churchmap-copy"))
    ]
    assert leftovers == []

    # The default rerun verifies the new store receipt but keeps the previous
    # good local snapshot instead of adopting the rejected copy.
    rerun = _run(repo, "--from", str(store), "--no-build", env=_env(tmp_path))
    assert rerun.returncode == 0, rerun.stdout + rerun.stderr
    assert "snapshot receipt verified" in rerun.stdout
    assert "kept the existing holyhub.db" in rerun.stdout
    assert (repo / "holyhub.db").read_bytes() == good


def test_same_size_different_content_returns_file_is_replaced_and_verified(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    returns = store / "124-analytics" / "returns"
    returns.mkdir()
    store_file = returns / "results_A.csv"
    store_file.write_text("church_id\n1\n", encoding="utf-8")
    existing = repo / "muse_handoff" / "returns" / "results_A.csv"
    existing.write_text("church_id\n2\n", encoding="utf-8")
    assert store_file.stat().st_size == existing.stat().st_size

    proc = _run(repo, "--from", str(store), "--no-build", env=_env(tmp_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert existing.read_text(encoding="utf-8") == "church_id\n1\n"
    assert "does not match the store copy" in proc.stderr
    assert "sha256" in proc.stderr
    assert "copied muse_handoff/returns (1 of 1 files; 0 already present)" in proc.stdout

    again = _run(repo, "--from", str(store), "--no-build", env=_env(tmp_path))
    assert again.returncode == 0, again.stdout + again.stderr
    assert "copied muse_handoff/returns (0 of 1 files; 1 already present)" in again.stdout
    assert existing.read_text(encoding="utf-8") == "church_id\n1\n"


def test_corrupt_staged_tree_copy_is_rejected_and_keeps_existing_file(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    returns = store / "124-analytics" / "returns"
    returns.mkdir()
    (returns / "results_A.csv").write_text("church_id\n1\n2\n", encoding="utf-8")
    existing = repo / "muse_handoff" / "returns" / "results_A.csv"
    existing.write_text("previous local returns\n", encoding="utf-8")

    bindir = _corrupting_cp(tmp_path, "*/returns/*")
    env = _env(
        tmp_path,
        PATH=f"{bindir}:/usr/bin:/bin:/usr/sbin:/sbin",
        CHURCHMAP_COPY_ATTEMPTS="2",
        CHURCHMAP_COPY_RETRY_DELAY="0",
    )
    proc = _run(repo, "--from", str(store), "--no-build", env=env)
    assert proc.returncode == 1
    assert existing.read_text(encoding="utf-8") == "previous local returns\n"
    assert "staged copy of muse_handoff/returns/results_A.csv does not match" in proc.stderr
    assert not list(existing.parent.glob(".churchmap-copy*"))


def test_build_seeds_runs_when_returns_exist(tmp_path):
    marker = tmp_path / "seeds-called.txt"
    stub = f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n'
    repo, store = _repo(tmp_path, python_stub=stub), _store(tmp_path)
    (repo / "muse_handoff" / "returns" / "results_A.csv").write_text("church_id\n1\n", encoding="utf-8")
    (repo / "analytics" / "scripts").mkdir(parents=True)
    (repo / "analytics" / "scripts" / "build_seeds.py").write_text(
        "import os, pathlib\n"
        "pathlib.Path(os.environ['MARKER']).write_text(\n"
        "    os.environ['CHURCHMAP_SEEDS_DIR'] + '|' + os.environ['CHURCHMAP_REGISTRY_DIR'],\n"
        "    encoding='utf-8')\n",
        encoding="utf-8",
    )
    proc = _run(repo, "--from", str(store), "--rebuild-seeds", "--no-db",
                env=_env(tmp_path, MARKER=str(marker)))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "rebuilding the private seeds from the local returns" in proc.stdout
    assert marker.read_text(encoding="utf-8") == (
        f"{repo / 'analytics' / 'dbt' / 'seeds'}|{store / 'registries'}"
    )


def test_build_seeds_is_skipped_without_inputs(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    (repo / "analytics" / "scripts").mkdir(parents=True)
    (repo / "analytics" / "scripts" / "build_seeds.py").write_text(
        "raise SystemExit('build_seeds must not run')\n", encoding="utf-8"
    )
    proc = _run(repo, "--from", str(store), "--rebuild-seeds", "--no-db", env=_env(tmp_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "no local returns/outbox yet" in proc.stdout


def test_default_uses_the_store_seeds_and_does_not_run_build_seeds(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    (repo / "muse_handoff" / "returns" / "results_A.csv").write_text("church_id\n1\n", encoding="utf-8")
    (repo / "analytics" / "scripts").mkdir(parents=True)
    (repo / "analytics" / "scripts" / "build_seeds.py").write_text(
        "raise SystemExit('build_seeds must not run by default')\n", encoding="utf-8"
    )
    proc = _run(repo, "--from", str(store), "--no-db", env=_env(tmp_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "using the store's built private seeds" in proc.stdout


def test_held_shared_lock_keeps_store_seeds(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    (repo / "muse_handoff" / "returns" / "results_A.csv").write_text("church_id\n1\n", encoding="utf-8")
    (repo / "analytics" / "scripts").mkdir(parents=True)
    (repo / "analytics" / "scripts" / "build_seeds.py").write_text(
        "raise SystemExit('build_seeds must not run under a held lock')\n", encoding="utf-8"
    )
    env = _env(tmp_path)
    assert (repo / "analytics" / ".venv" / "bin" / "python").exists()
    lock = Path(env["CHURCHMAP_DRIVE"]) / ".churchmap-intake.lock"
    lock.write_text(
        "version=1\nstate=held\nhost=another-host\nstarted_at=2026-01-01T00:00:00Z\n"
        f"epoch={int(__import__('time').time())}\npid=1\n",
        encoding="utf-8",
    )
    proc = _run(repo, "--from", str(store), "--rebuild-seeds", "--no-db", env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "shared intake lock is held; keeping the store's seeds" in proc.stdout


def test_restore_from_bundle_delegates_the_private_store(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    proc = _run(repo, "--from", str(store), "--dry-run", env=_env(tmp_path),
                script=repo / "muse_handoff" / "restore_from_bundle.sh")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "is the Drive private store; using muse_handoff/mac/rebuild_sidecar.sh" in proc.stdout
    assert "dry run complete" in proc.stdout


def test_intake_cycle_names_the_one_line_rebuild_command(tmp_path):
    repo = _repo(tmp_path)
    _copy_lf(INTAKE_CYCLE, repo / "muse_handoff" / "intake_cycle.sh")
    _copy_lf(_ROOT / "muse_handoff" / "mac" / "intake_counts.py",
             repo / "muse_handoff" / "mac" / "intake_counts.py")
    # The Python stub makes the raw.churches probe fail, which is the empty-sidecar path.
    venv = repo / "analytics" / ".venv" / "bin"
    _write_exec(
        venv / "python",
        "#!/bin/sh\n"
        "case \" $* \" in\n"
        "  *' - '*) exit 2 ;;\n"
        "esac\n"
        "printf 'packages=0\\ningested=0\\nopen=0\\n'\n",
    )
    pgbin = tmp_path / "pgbin"
    pgbin.mkdir()
    _write_exec(pgbin / "pg_isready", "#!/bin/sh\nexit 0\n")
    home = tmp_path / "home"
    home.mkdir()
    private = tmp_path / "private"
    private.mkdir()
    drive = tmp_path / "drive"
    drive.mkdir()
    env = {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "CHURCHMAP_INTAKE_ENV": str(home / "absent.env"),
        "CHURCHMAP_PRIVATE_DIR": str(private),
        "CHURCHMAP_DRIVE": str(drive),
        "CHURCHMAP_PG_DIR": str(tmp_path / "pg"),
        "CHURCHMAP_PG_BIN": str(pgbin),
        "CHURCHMAP_PG_SOCKET": str(tmp_path / "pgsock"),
        "ANALYTICS_PGPORT": "55499",
        "CHURCHMAP_GIT_PUSH": "0",
    }
    proc = subprocess.run(
        ["bash", str(repo / "muse_handoff" / "intake_cycle.sh")],
        cwd=str(repo), env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    log = (private / "intake.log").read_text(encoding="utf-8")
    assert f"run: {repo}/muse_handoff/mac/rebuild_sidecar.sh" in log


def _db_harness(tmp_path: Path, repo: Path) -> Path:
    """Record what the probe, the snapshot loader and dbt connect to."""
    log = tmp_path / "db-calls.log"
    _write_exec(repo / "muse_handoff" / "mac" / "pg_start.sh", "#!/bin/sh\nexit 0\n")
    pgbin = tmp_path / "pgbin"
    pgbin.mkdir(exist_ok=True)
    _write_exec(
        pgbin / "pg_isready",
        f"""#!/bin/sh
host= port= database=
while [ $# -gt 0 ]; do
  case "$1" in
    -h) host=$2; shift 2 ;;
    -p) port=$2; shift 2 ;;
    -d) database=$2; shift 2 ;;
    *) shift ;;
  esac
done
printf 'probe\\t%s\\t%s\\t%s\\n' "$host" "$port" "$database" >> {shlex.quote(str(log))}
""",
    )
    _write_exec(
        repo / "analytics" / ".venv" / "bin" / "dbt",
        f"""#!/bin/sh
printf 'dbt\\t%s\\t%s\\t%s\\t%s\\n' "${{ANALYTICS_PGHOST:-}}" "${{ANALYTICS_PGPORT:-}}" \
    "${{ANALYTICS_PGUSER:-}}" "${{ANALYTICS_PGDATABASE:-}}" >> {shlex.quote(str(log))}
""",
    )
    scripts = repo / "analytics" / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "load_snapshot.py").write_text(
        "import os, pathlib\n"
        "with pathlib.Path(os.environ['DB_CALL_LOG']).open('a', encoding='utf-8') as fh:\n"
        "    fh.write('loader\\t' + os.environ['ANALYTICS_DATABASE_URL'] + '\\n')\n",
        encoding="utf-8",
    )
    return log


def _db_env(tmp_path: Path, log: Path, **overrides):
    env = _env(
        tmp_path,
        DB_CALL_LOG=str(log),
        CHURCHMAP_PG_SOCKET="",
        ANALYTICS_PGHOST="127.0.0.1",
        ANALYTICS_PGPORT="55499",
        ANALYTICS_PGUSER="analytics",
        ANALYTICS_PGDATABASE="sidecar_db",
    )
    env.pop("ANALYTICS_DATABASE_URL", None)
    env.update(overrides)
    return env


def _db_calls(log: Path) -> dict[str, list[str]]:
    calls: dict[str, list[str]] = {"probe": [], "loader": [], "dbt": []}
    for line in log.read_text(encoding="utf-8").splitlines():
        fields = line.split("\t")
        calls[fields[0]] = fields[1:]
    return calls


def test_db_target_is_consistent_over_tcp(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    log = _db_harness(tmp_path, repo)
    proc = _run(repo, "--from", str(store), env=_db_env(tmp_path, log))
    assert proc.returncode == 0, proc.stdout + proc.stderr

    calls = _db_calls(log)
    assert calls["probe"] == ["127.0.0.1", "55499", "sidecar_db"]
    url = urlsplit(calls["loader"][0])
    assert (url.hostname, url.port, url.path) == ("127.0.0.1", 55499, "/sidecar_db")
    assert calls["dbt"] == ["127.0.0.1", "55499", "analytics", "sidecar_db"]


def test_db_target_is_consistent_over_the_unix_socket(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    log = _db_harness(tmp_path, repo)
    sock = str(tmp_path / "pg-sock")
    proc = _run(
        repo, "--from", str(store),
        env=_db_env(
            tmp_path, log,
            CHURCHMAP_PG_SOCKET=sock,
            # The socket path keeps winning over a stale TCP URL, as before.
            ANALYTICS_DATABASE_URL="postgresql://analytics@other-host:5555/other_db",
        ),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    calls = _db_calls(log)
    assert calls["probe"] == [sock, "55499", "sidecar_db"]
    url = urlsplit(calls["loader"][0])
    query = parse_qs(url.query)
    assert query["host"] == [sock]
    assert query["port"] == ["55499"]
    assert url.path == "/sidecar_db"
    assert calls["dbt"] == [sock, "55499", "analytics", "sidecar_db"]


def test_conflicting_database_url_stops_before_the_load(tmp_path):
    repo, store = _repo(tmp_path), _store(tmp_path)
    log = _db_harness(tmp_path, repo)
    env = _db_env(
        tmp_path, log,
        ANALYTICS_DATABASE_URL="postgresql://analytics@other-host:5555/other_db",
    )
    proc = _run(repo, "--from", str(store), env=env)
    assert proc.returncode == 1
    assert "refusing to write to an inconsistent target" in proc.stderr
    assert "other-host:5555/other_db" in proc.stderr
    calls = _db_calls(log)
    assert calls["loader"] == []
    assert calls["dbt"] == []
