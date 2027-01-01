"""Regression tests for the shared intake lock (issue #188).

Two writers that both see the lock free (or stale) must not both acquire it, a
stale owner must not release the lock after another writer reclaimed it, and a
rebuild reader must hold the same lock across staging and dbt so it consumes one
generation of the private store. Everything runs on isolated fixtures/tmp dirs;
no real Drive folder, database or production data is touched.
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

import pytest

_ROOT = Path(__file__).resolve().parents[1]
INTAKE_LOCK = _ROOT / "muse_handoff" / "intake_lock.sh"
REBUILD = _ROOT / "muse_handoff" / "mac" / "rebuild_sidecar.sh"
PRIVATE_SEEDS = (
    "muse_results.csv",
    "muse_candidates.csv",
    "source_checks.csv",
    "check_history.csv",
    "quality_reviews.csv",
    "geocodes.csv",
)

_ACQUIRE_SCRIPT = 'set -uo pipefail\n. "$1"\nintake_lock_acquire "$2"\n'


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _copy_lf(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(src.read_bytes().replace(b"\r\n", b"\n"))
    dst.chmod(0o755)


def _lock_env(tmp_path: Path, **overrides) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("CHURCHMAP_"):
            env.pop(key, None)
    env["HOME"] = str(home)
    env.update(overrides)
    return env


def _run_acquire(lock: Path, env: dict[str, str], timeout: int = 20):
    return subprocess.run(
        ["bash", "-c", _ACQUIRE_SCRIPT, "intake-lock", str(INTAKE_LOCK), str(lock)],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _marker_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line]


@pytest.mark.parametrize("initial", ["absent", "stale"])
def test_two_simultaneous_writers_only_one_acquires(tmp_path, initial):
    lock = tmp_path / "drive" / ".churchmap-intake.lock"
    lock.parent.mkdir(parents=True)
    if initial == "stale":
        lock.write_text(
            "version=1\nstate=held\nhost=old-host\nstarted_at=2026-01-01T00:00:00Z\n"
            f"epoch={int(time.time()) - 4 * 3600}\npid=1\n",
            encoding="utf-8",
        )
    mutex = Path(str(lock) + ".mutex")
    # Hold the mutex with a non-empty directory so both writers pass the
    # free/stale check and wait for each other before either can write the
    # lock. The sentinel keeps a writer from reclaiming this fixture mutex as
    # a stale one.
    mutex.mkdir()
    (mutex / "held").write_text("", encoding="utf-8")
    race_dir = tmp_path / "race"
    race_dir.mkdir()
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    real_mkdir = shutil.which("mkdir")
    real_mv = shutil.which("mv")
    assert real_mkdir and real_mv
    mutex_attempts = race_dir / "mutex-attempts"
    mv_arrivals = race_dir / "mv-arrivals"
    release = race_dir / "release"
    # Deterministic rendezvous: the old read-then-rename code ignores the
    # mutex and both writers reach mv, so we hold every mv caller until both
    # have arrived and both then succeed (failing the test). The mutex code
    # makes both writers attempt the fixture mutex first; only after we
    # release it does one writer reach mv and the other lose under the mutex.
    # No fixed timeout decides the outcome.
    _write_exec(
        stub_bin / "mkdir",
        f"""#!/bin/sh
for arg in "$@"; do
    if [ "$arg" = {shlex.quote(str(mutex))} ]; then
        printf '%s\\n' "$PPID" >> {shlex.quote(str(mutex_attempts))}
    fi
done
exec {shlex.quote(real_mkdir)} "$@"
""",
    )
    _write_exec(
        stub_bin / "mv",
        f"""#!/bin/sh
printf '%s\\n' "$PPID" >> {shlex.quote(str(mv_arrivals))}
while [ ! -e {shlex.quote(str(release))} ]; do sleep 0.01; done
exec {shlex.quote(real_mv)} "$@"
""",
    )
    env = _lock_env(tmp_path, CHURCHMAP_INTAKE_LOCK_WAIT_STEPS="1200")
    env["PATH"] = f"{stub_bin}:{env['PATH']}"
    procs = [
        subprocess.Popen(
            ["bash", "-c", _ACQUIRE_SCRIPT, "intake-lock", str(INTAKE_LOCK), str(lock)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    deadline = time.monotonic() + 30
    try:
        while True:
            waiters = set(_marker_lines(mutex_attempts))
            arrivals = _marker_lines(mv_arrivals)
            if len(waiters) >= 2 or len(arrivals) >= 2:
                break
            if all(proc.poll() is not None for proc in procs):
                break
            assert time.monotonic() < deadline, (
                "writers did not reach the rendezvous: "
                f"waiters={sorted(waiters)} arrivals={len(arrivals)}"
            )
            time.sleep(0.01)
        release.write_text("", encoding="utf-8")
        (mutex / "held").unlink()
        mutex.rmdir()
        outputs = [proc.communicate(timeout=30) for proc in procs]
    finally:
        release.touch(exist_ok=True)
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
    codes = sorted(proc.returncode for proc in procs)
    assert codes == [0, 1], (codes, outputs)
    content = lock.read_text(encoding="utf-8")
    assert "state=held" in content
    token = next(
        (line.split("=", 1)[1] for line in content.splitlines() if line.startswith("token=")),
        "",
    )
    assert token, "the held lock must carry an owner token"


def test_non_exclusive_mkdir_command_cannot_let_two_writers_in(tmp_path):
    """uutils mkdir can exit 0 for the loser of a concurrent create race.

    The lock must not treat mkdir(1)'s exit status alone as its mutex: on a
    runner where both mkdir calls report success, both writers reached mv and
    both exited 0 before the owner file made the mutex exclusive.
    """
    lock = tmp_path / "drive" / ".churchmap-intake.lock"
    lock.parent.mkdir(parents=True)
    mutex = Path(str(lock) + ".mutex")
    race_dir = tmp_path / "race"
    race_dir.mkdir()
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    real_mkdir = shutil.which("mkdir")
    real_mv = shutil.which("mv")
    real_sleep = shutil.which("sleep")
    assert real_mkdir and real_mv and real_sleep
    attempts = race_dir / "mkdir-attempts"
    sleeps = race_dir / "sleeps"
    arrivals = race_dir / "mv-arrivals"
    go = race_dir / "go"
    release = race_dir / "release"
    _write_exec(
        stub_bin / "mkdir",
        f"""#!/bin/sh
for arg in "$@"; do
    if [ "$arg" = {shlex.quote(str(mutex))} ]; then
        printf '%s\\n' "$PPID" >> {shlex.quote(str(attempts))}
        while [ ! -e {shlex.quote(str(go))} ]; do {shlex.quote(real_sleep)} 0.005; done
        {shlex.quote(real_mkdir)} "$@" 2>/dev/null
        # The CI failure: report success even when mkdir got EEXIST.
        exit 0
    fi
done
exec {shlex.quote(real_mkdir)} "$@"
""",
    )
    _write_exec(
        stub_bin / "sleep",
        f"""#!/bin/sh
printf '%s\\n' "$PPID" >> {shlex.quote(str(sleeps))}
exec {shlex.quote(real_sleep)} "$@"
""",
    )
    _write_exec(
        stub_bin / "mv",
        f"""#!/bin/sh
printf '%s\\n' "$PPID" >> {shlex.quote(str(arrivals))}
while [ ! -e {shlex.quote(str(release))} ]; do {shlex.quote(real_sleep)} 0.01; done
exec {shlex.quote(real_mv)} "$@"
""",
    )
    env = _lock_env(tmp_path, CHURCHMAP_INTAKE_LOCK_WAIT_STEPS="1200")
    env["PATH"] = f"{stub_bin}:{env['PATH']}"
    procs = [
        subprocess.Popen(
            ["bash", "-c", _ACQUIRE_SCRIPT, "intake-lock", str(INTAKE_LOCK), str(lock)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for _ in range(2)
    ]
    deadline = time.monotonic() + 30
    try:
        while True:
            waiters = set(_marker_lines(attempts))
            arrived = _marker_lines(arrivals)
            slept = _marker_lines(sleeps)
            if len(waiters) >= 2 and not go.exists():
                go.write_text("", encoding="utf-8")
            # Old code: both reach mv. Fixed code: the loser cannot get the
            # owner file and waits, while the winner waits at mv.
            if len(arrived) >= 2 or (arrived and slept):
                break
            if all(proc.poll() is not None for proc in procs):
                break
            assert time.monotonic() < deadline, "writers did not reach the rendezvous"
            time.sleep(0.01)
        assert len(arrived) == 1, "two writers reached the critical section"
        release.write_text("", encoding="utf-8")
        outputs = [proc.communicate(timeout=30) for proc in procs]
    finally:
        go.touch(exist_ok=True)
        release.touch(exist_ok=True)
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
    codes = sorted(proc.returncode for proc in procs)
    assert codes == [0, 1], (codes, outputs)
    assert "state=held" in lock.read_text(encoding="utf-8")


def test_old_owner_cannot_release_a_new_generation(tmp_path):
    lock = tmp_path / "drive" / ".churchmap-intake.lock"
    lock.parent.mkdir(parents=True)
    env = _lock_env(tmp_path)
    acquired = tmp_path / "acquired"
    allow_release = tmp_path / "allow-release"
    holder_script = """set -uo pipefail
. "$1"
intake_lock_acquire "$2" || exit 1
: >"$3"
while [[ ! -f $4 ]]; do sleep 0.02; done
intake_lock_release
"""
    holder = subprocess.Popen(
        [
            "bash", "-c", holder_script, "holder-a",
            str(INTAKE_LOCK), str(lock), str(acquired), str(allow_release),
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 10
    while not acquired.exists():
        assert holder.poll() is None, holder.communicate()
        assert time.monotonic() < deadline, "holder did not acquire the lock"
        time.sleep(0.02)

    # Simulate the holder's lock going stale, then let a second owner reclaim it.
    stale = int(time.time()) - 4 * 3600
    lines = lock.read_text(encoding="utf-8").splitlines()
    lock.write_text(
        "\n".join(
            f"heartbeat={stale}" if line.startswith("heartbeat=")
            else f"epoch={stale}" if line.startswith("epoch=") else line
            for line in lines
        )
        + "\n",
        encoding="utf-8",
    )
    second = _run_acquire(lock, env)
    assert second.returncode == 0, second.stdout + second.stderr
    reclaimed = lock.read_text(encoding="utf-8")
    assert "state=held" in reclaimed

    allow_release.write_text("", encoding="utf-8")
    out, err = holder.communicate(timeout=20)
    assert holder.returncode == 0, out + err
    after = lock.read_text(encoding="utf-8")
    assert after == reclaimed, "the stale owner overwrote the new owner's lock"
    assert "state=held" in after
    assert "token=" in after


def test_heartbeat_keeps_a_progressing_owner_and_stuck_owner_goes_stale(tmp_path):
    lock = tmp_path / "drive" / ".churchmap-intake.lock"
    lock.parent.mkdir(parents=True)
    env = _lock_env(
        tmp_path,
        CHURCHMAP_INTAKE_LOCK_TTL="2",
        CHURCHMAP_INTAKE_LOCK_WAIT_STEPS="10",
    )
    acquired = tmp_path / "acquired"
    stop_beat = tmp_path / "stop-beat"
    beat_stopped = tmp_path / "beat-stopped"
    release = tmp_path / "release"
    holder_script = """set -uo pipefail
. "$1"
intake_lock_acquire "$2" || exit 1
: >"$3"
while [[ ! -f $4 ]]; do
    intake_lock_heartbeat
    sleep 0.2
done
: >"$5"
while [[ ! -f $6 ]]; do sleep 0.05; done
intake_lock_release
"""
    holder = subprocess.Popen(
        [
            "bash", "-c", holder_script, "holder-heartbeat",
            str(INTAKE_LOCK), str(lock), str(acquired), str(stop_beat),
            str(beat_stopped), str(release),
        ],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not acquired.exists():
            assert holder.poll() is None, holder.communicate()
            assert time.monotonic() < deadline, "holder did not acquire the lock"
            time.sleep(0.02)
        old = lock.read_text(encoding="utf-8")
        old_token = next(line.split("=", 1)[1] for line in old.splitlines()
                         if line.startswith("token="))
        # The cycle has now run past the 2s stale limit, but its heartbeat keeps it fresh.
        time.sleep(2.6)
        busy = _run_acquire(lock, env)
        assert busy.returncode == 1, busy.stdout + busy.stderr
        assert old_token in lock.read_text(encoding="utf-8")

        # Stop its progress: after one stale interval the lock can be reclaimed.
        stop_beat.write_text("", encoding="utf-8")
        deadline = time.monotonic() + 10
        while not beat_stopped.exists():
            assert holder.poll() is None, holder.communicate()
            assert time.monotonic() < deadline, "holder did not stop heartbeating"
            time.sleep(0.02)
        time.sleep(2.6)
        second = _run_acquire(lock, env)
        assert second.returncode == 0, second.stdout + second.stderr
        reclaimed = lock.read_text(encoding="utf-8")
        new_token = next(line.split("=", 1)[1] for line in reclaimed.splitlines()
                         if line.startswith("token="))
        assert "state=held" in reclaimed and new_token != old_token
    finally:
        stop_beat.touch(exist_ok=True)
        release.touch(exist_ok=True)
        out, err = holder.communicate(timeout=20)
    assert holder.returncode == 0, out + err
    assert lock.read_text(encoding="utf-8") == reclaimed, "stale owner overwrote the new lock"
    assert "state=held" in lock.read_text(encoding="utf-8")


# --- rebuild_sidecar.sh reader scope ---------------------------------------

def _stage_rebuild(tmp_path: Path):
    repo = tmp_path / "repo"
    (repo / "muse_handoff" / "mac").mkdir(parents=True)
    (repo / "muse_handoff" / "returns").mkdir()
    (repo / "muse_handoff" / "outbox").mkdir()
    (repo / "analytics" / "dbt" / "seeds").mkdir(parents=True)
    (repo / "analytics" / "exports").mkdir(parents=True)
    (repo / "analytics" / "scripts").mkdir(parents=True)
    _copy_lf(REBUILD, repo / "muse_handoff" / "mac" / "rebuild_sidecar.sh")
    for helper in ("private_env.sh", "intake_lock.sh"):
        _copy_lf(_ROOT / "muse_handoff" / helper, repo / "muse_handoff" / helper)
    _copy_lf(
        _ROOT / "muse_handoff" / "mac" / "pg_target.sh",
        repo / "muse_handoff" / "mac" / "pg_target.sh",
    )
    _write_exec(repo / "muse_handoff" / "mac" / "pg_start.sh", "#!/bin/sh\nexit 0\n")
    (repo / "analytics" / "scripts" / "load_snapshot.py").write_text(
        "raise SystemExit(0)\n", encoding="utf-8"
    )
    venv = repo / "analytics" / ".venv" / "bin"
    venv.mkdir(parents=True)
    _write_exec(
        venv / "python",
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n",
    )
    _write_exec(venv / "dbt", "#!/bin/sh\nexit 0\n")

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
    con.execute(
        "CREATE TABLE Churches (church_id integer, name text, address text, city text, "
        "state text, zip_code text, latitude real, longitude real, website text, "
        "phone text, source text, external_id text, denomination text, google_address text)"
    )
    con.execute(
        "INSERT INTO Churches VALUES (1,'Synthetic','1 Main St','San Mateo','CA','94401',"
        "37.5,-122.3,'','','osm','1','','')"
    )
    con.commit()
    con.close()
    receipt = {
        "file": db.name,
        "bytes": db.stat().st_size,
        "sha256": hashlib.sha256(db.read_bytes()).hexdigest(),
        "rows": 1,
    }
    (analytics / "churches-snapshot.json").write_text(json.dumps(receipt), encoding="utf-8")

    pgbin = tmp_path / "pgbin"
    pgbin.mkdir()
    _write_exec(pgbin / "pg_isready", "#!/bin/sh\nexit 0\n")

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    drive = tmp_path / "drive"
    drive.mkdir(exist_ok=True)
    env = dict(os.environ)
    for key in list(env):
        if key.startswith(("CHURCHMAP_", "ANALYTICS_", "DBT_")):
            env.pop(key, None)
    env.update(
        {
            "HOME": str(home),
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "CHURCHMAP_INTAKE_ENV": str(home / "absent.env"),
            "CHURCHMAP_PRIVATE_DIR": str(store),
            "CHURCHMAP_DRIVE": str(drive),
            "CHURCHMAP_PG_DIR": str(tmp_path / "pg"),
            "CHURCHMAP_PG_BIN": str(pgbin),
            "CHURCHMAP_PG_SOCKET": "",
            "ANALYTICS_PGHOST": "127.0.0.1",
            "ANALYTICS_PGPORT": "55499",
            "ANALYTICS_PGUSER": "analytics",
            "ANALYTICS_PGDATABASE": "sidecar_db",
        }
    )
    return repo, store, env


def _run_rebuild(repo: Path, store: Path, env: dict[str, str], *args: str):
    return subprocess.run(
        [
            "bash",
            str(repo / "muse_handoff" / "mac" / "rebuild_sidecar.sh"),
            "--from", str(store), *args,
        ],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_rebuild_skips_before_reading_when_another_writer_holds_the_lock(tmp_path):
    repo, store, env = _stage_rebuild(tmp_path)
    lock = Path(env["CHURCHMAP_DRIVE"]) / ".churchmap-intake.lock"
    lock.write_text(
        "version=1\nstate=held\nhost=other-host\nstarted_at=2026-01-01T00:00:00Z\n"
        f"epoch={int(time.time())}\npid=1\n",
        encoding="utf-8",
    )
    proc = _run_rebuild(repo, store, env, "--no-db")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "shared intake lock is held" in proc.stdout
    assert list((repo / "analytics" / "dbt" / "seeds").iterdir()) == []
    assert not (repo / "holyhub.db").exists()
    assert lock.read_text(encoding="utf-8").count("state=held") == 1


def test_rebuild_holds_one_lock_generation_through_dbt(tmp_path):
    repo, store, env = _stage_rebuild(tmp_path)
    snapshot = tmp_path / "dbt-lock.txt"
    acquire_log = tmp_path / "dbt-acquire.txt"
    dbt = repo / "analytics" / ".venv" / "bin" / "dbt"
    _write_exec(
        dbt,
        f"""#!/usr/bin/env bash
set -uo pipefail
cp "$CHURCHMAP_DRIVE/.churchmap-intake.lock" {shlex.quote(str(snapshot))} 2>/dev/null || true
. {shlex.quote(str(INTAKE_LOCK))}
if intake_lock_acquire "$CHURCHMAP_DRIVE/.churchmap-intake.lock" 2>/dev/null; then
    printf 'acquired\\n' > {shlex.quote(str(acquire_log))}
else
    printf 'held\\n' > {shlex.quote(str(acquire_log))}
fi
exit 0
""",
    )
    proc = _run_rebuild(repo, store, env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert snapshot.exists(), "no shared lock was held while dbt consumed the sidecar"
    held = snapshot.read_text(encoding="utf-8")
    assert "state=held" in held
    assert acquire_log.read_text(encoding="utf-8").strip() == "held"
    lock = Path(env["CHURCHMAP_DRIVE"]) / ".churchmap-intake.lock"
    released = lock.read_text(encoding="utf-8")
    assert "state=released" in released

    def token(text: str) -> str:
        return next(
            (line.split("=", 1)[1] for line in text.splitlines() if line.startswith("token=")),
            "",
        )

    assert token(held)
    assert token(held) == token(released), "the reader crossed a lock generation"
