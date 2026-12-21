"""Headless rclone Drive transport: fake-rclone dry run, no network.

The stub on PATH records every invocation, so this proves the order the intake
actually uses (remote lock, pull, publish/top-up writes, push, release), that
the copy flags are --update --checksum, and that no rclone sync/delete/purge/
move ever runs against the remote.
"""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
RCLONE_DRIVE = _ROOT / "muse_handoff" / "mac" / "rclone_drive.sh"
PG_TARGET = _ROOT / "muse_handoff" / "mac" / "pg_target.sh"
INTAKE_CYCLE = _ROOT / "muse_handoff" / "intake_cycle.sh"
COUNTS = _ROOT / "muse_handoff" / "mac" / "intake_counts.py"
DESKTOP_PULL = _ROOT / "muse_handoff" / "drive_pull_hourly.sh"

DESTRUCTIVE = {
    "sync", "delete", "deletefile", "purge", "move", "moveto", "rmdir",
    "cleanup", "mount",
}


FAKE_RCLONE = r'''#!__PYTHON__
"""Minimal rclone stand-in: remote paths are folders under FAKE_RCLONE_ROOT."""
import json
import os
import shutil
import sys
from pathlib import Path

root = Path(os.environ["FAKE_RCLONE_ROOT"])
log = Path(os.environ["FAKE_RCLONE_LOG"])


def local(path):
    if ":" in path and not path.startswith("/"):
        _remote, sub = path.split(":", 1)
        return root / sub.lstrip("/")
    return Path(path)


def record(extra=None):
    entry = {"argv": sys.argv[1:]}
    if extra:
        entry.update(extra)
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


cmd = sys.argv[1] if len(sys.argv) > 1 else ""
args = [a for a in sys.argv[2:] if not a.startswith("--")]

if cmd == "copy":
    src, dst = local(args[0]), local(args[1])
    record()
    if not src.exists():
        sys.exit(4 if not src.is_dir() else 3)
    if src.is_dir():
        for item in src.rglob("*"):
            if item.is_file():
                out = dst / item.relative_to(src)
                out.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(item, out)
    else:
        dst.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst / src.name)
    sys.exit(0)

if cmd == "rcat":
    data = sys.stdin.read()
    record({"stdin": data})
    dest = local(args[0])
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(data, encoding="utf-8")
    sys.exit(0)

if cmd == "cat":
    record()
    source = local(args[0])
    if not source.exists():
        sys.exit(4)
    sys.stdout.write(source.read_text(encoding="utf-8"))
    sys.exit(0)

if cmd == "lsf":
    record()
    source = local(args[0])
    if not source.exists():
        sys.exit(3)
    for child in sorted(source.iterdir()):
        if child.is_file():
            print(child.name)
    sys.exit(0)

if cmd in {"sync", "delete", "deletefile", "purge", "move", "moveto", "rmdir"}:
    record({"destructive": True})
    sys.exit(0)

record()
sys.exit(0)
'''


def _write_exec(path, body):
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _stub_bin(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_exec(bin_dir / "rclone", FAKE_RCLONE.replace("__PYTHON__", sys.executable, 1))
    return bin_dir


def _stage_repo(tmp_path):
    """A throwaway checkout with stub Python/dbt/pg_isready, so the real cycle
    runs its ordering code without Postgres, dbt, or a real Drive."""
    repo = tmp_path / "repo"
    (repo / "muse_handoff" / "mac").mkdir(parents=True)
    shutil.copy2(INTAKE_CYCLE, repo / "muse_handoff" / "intake_cycle.sh")
    for helper in ("private_env.sh", "intake_lock.sh"):
        shutil.copy2(_ROOT / "muse_handoff" / helper, repo / "muse_handoff" / helper)
    shutil.copy2(RCLONE_DRIVE, repo / "muse_handoff" / "mac" / "rclone_drive.sh")
    shutil.copy2(PG_TARGET, repo / "muse_handoff" / "mac" / "pg_target.sh")
    shutil.copy2(COUNTS, repo / "muse_handoff" / "mac" / "intake_counts.py")
    (repo / "muse_handoff" / "intake_cycle.sh").chmod(0o755)
    (repo / "muse_handoff" / "mac" / "rclone_drive.sh").chmod(0o755)

    venv = repo / "analytics" / ".venv" / "bin"
    venv.mkdir(parents=True)
    _write_exec(
        venv / "python",
        "#!/usr/bin/env bash\n"
        'case "$*" in\n'
        "  *intake_counts.py*status*)\n"
        "    printf 'packages=0\\ningested=0\\nopen=0\\n'\n"
        "    ;;\n"
        "esac\n"
        "exit 0\n",
    )
    _write_exec(venv / "dbt", "#!/usr/bin/env bash\nexit 0\n")

    pgbin = tmp_path / "pgbin"
    pgbin.mkdir()
    _write_exec(pgbin / "pg_isready", "#!/usr/bin/env bash\nexit 0\n")
    return repo, pgbin


def _env(tmp_path, bin_dir, pgbin, **overrides):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(home),
            "PATH": f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
            "CHURCHMAP_INTAKE_ENV": str(tmp_path / "absent.env"),
            "CHURCHMAP_PRIVATE_DIR": str(tmp_path / "private"),
            "CHURCHMAP_DRIVE_MIRROR": str(tmp_path / "mirror"),
            "CHURCHMAP_RCLONE_REMOTE": "gdrive:churchmap-handoff",
            # Absolute, because intake_cycle prepends Homebrew's bin to PATH and
            # a real rclone must never take the test's place.
            "CHURCHMAP_RCLONE_BIN": str(bin_dir / "rclone"),
            "CHURCHMAP_PG_BIN": str(pgbin),
            "CHURCHMAP_INTAKE_CMD": "true",
            "CHURCHMAP_GIT_PUSH": "0",
            "FAKE_RCLONE_ROOT": str(tmp_path / "remote-root"),
            "FAKE_RCLONE_LOG": str(tmp_path / "rclone.log"),
        }
    )
    env.update(overrides)
    return env


def _seed_remote(tmp_path, lock=None):
    remote = tmp_path / "remote-root" / "churchmap-handoff"
    (remote / "returns" / "WP-0001").mkdir(parents=True)
    (remote / "status.csv").write_text(
        "wp_id,title,state,published_at,started_at,delivered_at,ingested_at,done_sha256,note,build_error\n"
        "WP-0001,Marin,queued,x,,,,,,,\n",
        encoding="utf-8",
    )
    (remote / "returns" / "WP-0001" / "DONE.md").write_text("DONE\n", encoding="utf-8")
    (remote / "returns" / "WP-0001" / "results.csv").write_text("church_id\n1\n", encoding="utf-8")
    if lock is not None:
        (remote / ".churchmap-intake.lock").write_text(lock, encoding="utf-8")
    return remote


def _seed_mirror(tmp_path):
    """Files a publish/top-up step writes to CHURCHMAP_DRIVE before push."""
    mirror = tmp_path / "mirror"
    (mirror / "outbox" / "WP-0002").mkdir(parents=True)
    (mirror / "outbox" / "WP-0002" / "TASK.md").write_text("# WP-0002\n", encoding="utf-8")
    (mirror / "reference").mkdir()
    (mirror / "reference" / "BRIEF_v3.md").write_text("brief\n", encoding="utf-8")
    (mirror / "feedback").mkdir()
    (mirror / "feedback" / "WP-0001.md").write_text("fix\n", encoding="utf-8")
    (mirror / "README_FOR_MUSE.md").write_text("queue\n", encoding="utf-8")
    return mirror


def _remote_files(remote):
    return {str(p.relative_to(remote)) for p in remote.rglob("*") if p.is_file()}


def _calls(tmp_path):
    log = tmp_path / "rclone.log"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line]


def _run_cycle(tmp_path, repo, env):
    return subprocess.run(
        ["bash", str(repo / "muse_handoff" / "intake_cycle.sh")],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _lock(host="desktop-box", age=0, state="held"):
    return (
        "version=1\n"
        f"state={state}\n"
        f"host={host}\n"
        "started_at=2026-01-01T00:00:00Z\n"
        f"epoch={int(time.time()) - age}\n"
        "pid=1\n"
    )


def test_cycle_locks_pulls_pushes_and_never_deletes_on_the_remote(tmp_path):
    bin_dir = _stub_bin(tmp_path)
    repo, pgbin = _stage_repo(tmp_path)
    remote = _seed_remote(tmp_path)
    mirror = _seed_mirror(tmp_path)
    before = _remote_files(remote)
    env = _env(tmp_path, bin_dir, pgbin)

    proc = _run_cycle(tmp_path, repo, env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "done:" in proc.stderr or "done:" in proc.stdout

    calls = _calls(tmp_path)
    assert calls, "the fake rclone was never called"
    # No destructive verb, ever: pull/push only add or update files.
    assert not [c for c in calls if c["argv"][0] in DESTRUCTIVE or c.get("destructive")]

    held = [
        i for i, c in enumerate(calls)
        if c["argv"][0] == "rcat" and "state=held" in c.get("stdin", "")
    ]
    released = [
        i for i, c in enumerate(calls)
        if c["argv"][0] == "rcat" and "state=released" in c.get("stdin", "")
    ]
    copies = [i for i, c in enumerate(calls) if c["argv"][0] == "copy"]
    assert len(held) == 1 and len(released) == 1
    assert copies and held[0] < copies[0], "the remote lock must be taken before pull"
    assert released[0] > copies[-1], "the push must finish before the lock is released"

    mirror_path = str(tmp_path / "mirror")
    pull_copies = [i for i in copies if "/returns" in calls[i]["argv"][1]]
    push_copies = [
        i for i in copies
        if calls[i]["argv"][1].startswith(mirror_path)
        and any(
            name in calls[i]["argv"][1] or name in calls[i]["argv"][2]
            for name in ("/outbox", "/reference", "/feedback", "status.csv", "README_FOR_MUSE.md")
        )
    ]
    assert pull_copies and push_copies
    assert max(pull_copies) < min(push_copies), "pull must finish before push"
    outbox_push = next(
        i for i in push_copies
        if "/outbox" in calls[i]["argv"][2]
    )
    status_push = next(
        i for i in push_copies
        if calls[i]["argv"][1].endswith("status.csv")
    )
    assert outbox_push < status_push, "status.csv must be published after the package files"
    for i in copies:
        assert "--update" in calls[i]["argv"] and "--checksum" in calls[i]["argv"]

    # The mirror now has the remote returns/status, and the remote has the new work.
    assert (mirror / "returns" / "WP-0001" / "DONE.md").is_file()
    assert (mirror / "status.csv").is_file()
    assert (remote / "outbox" / "WP-0002" / "TASK.md").is_file()
    assert (remote / "reference" / "BRIEF_v3.md").is_file()
    assert (remote / "feedback" / "WP-0001.md").is_file()
    assert (remote / "README_FOR_MUSE.md").is_file()

    # Nothing that was on the remote was removed or changed.
    assert before <= _remote_files(remote)
    assert (remote / "returns" / "WP-0001" / "results.csv").read_text() == "church_id\n1\n"

    # The lock is released by overwrite, not deletion, and the desktop sees this name.
    lock_text = (remote / ".churchmap-intake.lock").read_text(encoding="utf-8")
    assert "state=released" in lock_text and "host=" in lock_text
    assert "state=released" in (mirror / ".churchmap-intake.lock").read_text(encoding="utf-8")

    summary = (tmp_path / "private" / "intake_log.csv").read_text().splitlines()[-1]
    assert ",ok," in summary


def test_a_fresh_lock_from_another_host_skips_without_touching_it(tmp_path):
    bin_dir = _stub_bin(tmp_path)
    repo, pgbin = _stage_repo(tmp_path)
    original = _lock(host="desktop-box", age=60)
    remote = _seed_remote(tmp_path, lock=original)
    env = _env(tmp_path, bin_dir, pgbin)

    proc = _run_cycle(tmp_path, repo, env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    calls = _calls(tmp_path)
    assert not [c for c in calls if c["argv"][0] == "copy"], "a held lock must stop the pull"
    assert not [c for c in calls if c["argv"][0] == "rcat"], "another host's lock is never overwritten"
    assert (remote / ".churchmap-intake.lock").read_text(encoding="utf-8") == original

    summary = (tmp_path / "private" / "intake_log.csv").read_text().splitlines()[-1]
    assert "remote-lock-held" in summary


def test_a_stale_lock_is_reclaimed_pull_push_then_released(tmp_path):
    bin_dir = _stub_bin(tmp_path)
    repo, pgbin = _stage_repo(tmp_path)
    remote = _seed_remote(tmp_path, lock=_lock(host="desktop-box", age=4 * 3600))
    _seed_mirror(tmp_path)
    env = _env(tmp_path, bin_dir, pgbin)

    proc = _run_cycle(tmp_path, repo, env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    calls = _calls(tmp_path)
    assert [c for c in calls if c["argv"][0] == "rcat"]
    assert not [c for c in calls if c["argv"][0] in DESTRUCTIVE]
    assert "state=released" in (remote / ".churchmap-intake.lock").read_text(encoding="utf-8")
    assert (remote / "outbox" / "WP-0002" / "TASK.md").is_file()


def test_helper_pull_tolerates_an_empty_remote_and_copy_flags_are_explicit(tmp_path):
    bin_dir = _stub_bin(tmp_path)
    remote = tmp_path / "remote-root" / "churchmap-handoff"
    remote.mkdir(parents=True)
    env = _env(tmp_path, bin_dir, tmp_path / "pgbin")

    pull = subprocess.run(
        ["bash", str(RCLONE_DRIVE), "pull"], env=env, capture_output=True, text=True
    )
    assert pull.returncode == 0, pull.stderr
    calls = _calls(tmp_path)
    assert calls and all(c["argv"][0] == "copy" for c in calls)
    for call in calls:
        assert "--update" in call["argv"] and "--checksum" in call["argv"]

    mirror = tmp_path / "mirror"
    (mirror / "outbox" / "WP-0007").mkdir(parents=True)
    (mirror / "outbox" / "WP-0007" / "TASK.md").write_text("# 7\n", encoding="utf-8")
    push = subprocess.run(
        ["bash", str(RCLONE_DRIVE), "push"], env=env, capture_output=True, text=True
    )
    assert push.returncode == 0, push.stderr
    assert (remote / "outbox" / "WP-0007" / "TASK.md").is_file()
    assert not [c for c in _calls(tmp_path) if c["argv"][0] in DESTRUCTIVE]


def test_lock_fails_closed_when_the_remote_cannot_be_listed(tmp_path):
    bin_dir = _stub_bin(tmp_path)
    env = _env(tmp_path, bin_dir, tmp_path / "pgbin")
    # FAKE_RCLONE_ROOT is never created, so lsf exits with "directory not found".
    status = subprocess.run(
        ["bash", str(RCLONE_DRIVE), "lock-status"], env=env, capture_output=True, text=True
    )
    assert status.returncode == 2
    assert status.stdout.strip() == "unknown"

    acquire = subprocess.run(
        ["bash", str(RCLONE_DRIVE), "lock-acquire"], env=env, capture_output=True, text=True
    )
    assert acquire.returncode == 2
    assert not [c for c in _calls(tmp_path) if c["argv"][0] == "rcat"]


def test_desktop_g_flow_checks_the_same_lock_file_and_never_deletes_it():
    helper = _ROOT / "muse_handoff" / "intake_lock.sh"
    text = DESKTOP_PULL.read_text(encoding="utf-8") + helper.read_text(encoding="utf-8")
    assert '.churchmap-intake.lock' in text
    assert "intake_lock.sh" in DESKTOP_PULL.read_text(encoding="utf-8")
    for field in ("state=held", "state=released", "host=", "epoch="):
        assert field in text
    assert ".churchmap-intake.lock" in RCLONE_DRIVE.read_text(encoding="utf-8")


def test_remote_lock_status_uses_heartbeat_and_matches_local_lock(tmp_path):
    """Issue #245 repro: old epoch + fresh heartbeat must be held on both local and remote."""
    bin_dir = _stub_bin(tmp_path)
    now = int(time.time())
    lock_body = (
        "version=1\n"
        "state=held\n"
        "host=desktop-box\n"
        "started_at=1970-01-01T00:00:01Z\n"
        "epoch=1\n"
        f"heartbeat={now}\n"
        "pid=1\n"
        "token=desktop-box-1-1-tok\n"
    )
    remote = _seed_remote(tmp_path, lock=lock_body)
    env = _env(tmp_path, bin_dir, tmp_path / "pgbin", CHURCHMAP_INTAKE_HOST="mac-mini")

    # Local helper agrees it is held.
    local_file = remote / ".churchmap-intake.lock"
    local_check = subprocess.run(
        [
            "bash", "-c",
            f'. "{_ROOT / "muse_handoff" / "intake_lock.sh"}" && '
            f'_intake_lock_fresh_held "{local_file}" "{now}"',
        ],
        capture_output=True, text=True,
    )
    assert local_check.returncode == 0

    # Remote lock-status must also report held (exit 1), not stale (exit 0).
    remote_check = subprocess.run(
        ["bash", str(RCLONE_DRIVE), "lock-status"],
        env=env, capture_output=True, text=True,
    )
    assert remote_check.returncode == 1
    assert remote_check.stdout.strip() == "held"

    # Legacy format (no heartbeat line) still falls back to epoch.
    local_file.write_text(_lock(host="desktop-box", age=60), encoding="utf-8")
    legacy_held = subprocess.run(
        ["bash", str(RCLONE_DRIVE), "lock-status"],
        env=env, capture_output=True, text=True,
    )
    assert legacy_held.returncode == 1 and legacy_held.stdout.strip() == "held"

    local_file.write_text(_lock(host="desktop-box", age=4 * 3600), encoding="utf-8")
    legacy_stale = subprocess.run(
        ["bash", str(RCLONE_DRIVE), "lock-status"],
        env=env, capture_output=True, text=True,
    )
    assert legacy_stale.returncode == 0 and legacy_stale.stdout.strip() == "stale"


def test_remote_lock_renews_across_ttl_and_blocks_second_mirror(tmp_path):
    """Issue #245: normal progress across TTL renews the remote lock and blocks another mirror."""
    bin_dir = _stub_bin(tmp_path)
    repo, pgbin = _stage_repo(tmp_path)
    remote = _seed_remote(tmp_path)

    # Two independent mirrors (host-a and host-b) sharing one remote.
    mirror_a = tmp_path / "mirror-a"
    (mirror_a / "outbox" / "WP-A001").mkdir(parents=True)
    (mirror_a / "outbox" / "WP-A001" / "TASK.md").write_text("# A001\n", encoding="utf-8")

    mirror_b = tmp_path / "mirror-b"
    (mirror_b / "outbox" / "WP-B001").mkdir(parents=True)
    (mirror_b / "outbox" / "WP-B001" / "TASK.md").write_text("# B001\n", encoding="utf-8")

    # Slow dbt stub ONLY for host-a so step 2 -> step 3 spans > TTL=2s while logging progress.
    dbt_started = tmp_path / "dbt-started"
    dbt_release = tmp_path / "dbt-release"
    _write_exec(
        repo / "analytics" / ".venv" / "bin" / "dbt",
        "#!/usr/bin/env bash\n"
        'if [[ ${CHURCHMAP_INTAKE_HOST:-} == host-a ]]; then\n'
        f'  touch "{dbt_started}"\n'
        f'  while [[ ! -f "{dbt_release}" ]]; do sleep 0.05; done\n'
        "fi\n"
        "exit 0\n",
    )

    env_a = _env(
        tmp_path, bin_dir, pgbin,
        CHURCHMAP_DRIVE_MIRROR=str(mirror_a),
        CHURCHMAP_PRIVATE_DIR=str(tmp_path / "private-a"),
        CHURCHMAP_INTAKE_HOST="host-a",
        CHURCHMAP_INTAKE_LOCK_TTL="4",
        CHURCHMAP_REMOTE_LOCK_RENEW_INTERVAL="1",
        CHURCHMAP_INTAKE_CMD="sleep 2.5",
        FAKE_RCLONE_LOG=str(tmp_path / "rclone-a.log"),
    )
    env_b = _env(
        tmp_path, bin_dir, pgbin,
        CHURCHMAP_DRIVE_MIRROR=str(mirror_b),
        CHURCHMAP_PRIVATE_DIR=str(tmp_path / "private-b"),
        CHURCHMAP_INTAKE_HOST="host-b",
        CHURCHMAP_INTAKE_LOCK_TTL="4",
        CHURCHMAP_REMOTE_LOCK_RENEW_INTERVAL="1",
        FAKE_RCLONE_LOG=str(tmp_path / "rclone-b.log"),
    )

    proc_a = subprocess.Popen(
        ["bash", str(repo / "muse_handoff" / "intake_cycle.sh")],
        cwd=str(repo), env=env_a, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        deadline = time.time() + 15
        while not dbt_started.exists():
            assert time.time() < deadline, "host-a never reached dbt step"
            assert proc_a.poll() is None, f"host-a exited early: {proc_a.stderr.read()}"
            time.sleep(0.05)

        # Wait until epoch + TTL has elapsed; host-a already renewed its heartbeat
        # right before dbt started (~2.5s in), so epoch is now >= TTL old while
        # heartbeat is still fresh (< TTL=4s).
        lock_fields = dict(
            line.split("=", 1)
            for line in (remote / ".churchmap-intake.lock").read_text(encoding="utf-8").splitlines()
            if "=" in line
        )
        epoch = int(lock_fields["epoch"])
        heartbeat = int(lock_fields["heartbeat"])
        assert heartbeat > epoch, f"expected remote heartbeat renewal before dbt: {lock_fields}"
        while int(time.time()) < epoch + 4:
            time.sleep(0.05)

        proc_b = _run_cycle(tmp_path, repo, env_b)
        assert proc_b.returncode == 0, proc_b.stdout + proc_b.stderr
        summary_b = (tmp_path / "private-b" / "intake_log.csv").read_text(encoding="utf-8")
        assert "remote-lock-held" in summary_b
        assert not (remote / "outbox" / "WP-B001" / "TASK.md").exists()
    finally:
        dbt_release.write_text("go\n", encoding="utf-8")
        out_a, err_a = proc_a.communicate(timeout=30)

    assert proc_a.returncode == 0, out_a + err_a
    assert (remote / "outbox" / "WP-A001" / "TASK.md").is_file()
    calls_a = [
        json.loads(line)
        for line in (tmp_path / "rclone-a.log").read_text(encoding="utf-8").splitlines()
        if line
    ]
    held_writes = [
        c["stdin"] for c in calls_a
        if c["argv"][0] == "rcat" and "state=held" in c.get("stdin", "")
    ]
    assert len(held_writes) >= 2, f"expected initial acquire + heartbeat renewal, got {len(held_writes)}"
    assert all("heartbeat=" in body and "token=" in body for body in held_writes)


def test_stalled_holder_is_taken_over_and_cannot_advance_shared_state(tmp_path):
    """Issue #245: after host-a stalls past TTL, host-b takes over and resumed host-a cannot push."""
    bin_dir = _stub_bin(tmp_path)
    repo, pgbin = _stage_repo(tmp_path)
    remote = _seed_remote(tmp_path)

    mirror_a = tmp_path / "mirror-a"
    (mirror_a / "outbox" / "WP-A999").mkdir(parents=True)
    (mirror_a / "outbox" / "WP-A999" / "TASK.md").write_text("# stale from A\n", encoding="utf-8")

    mirror_b = tmp_path / "mirror-b"
    (mirror_b / "outbox" / "WP-B002").mkdir(parents=True)
    (mirror_b / "outbox" / "WP-B002" / "TASK.md").write_text("# fresh from B\n", encoding="utf-8")

    stall_started = tmp_path / "stall-started"
    stall_release = tmp_path / "stall-release"
    env_a = _env(
        tmp_path, bin_dir, pgbin,
        CHURCHMAP_DRIVE_MIRROR=str(mirror_a),
        CHURCHMAP_PRIVATE_DIR=str(tmp_path / "private-a"),
        CHURCHMAP_INTAKE_HOST="host-a",
        CHURCHMAP_INTAKE_LOCK_TTL="2",
        CHURCHMAP_REMOTE_LOCK_RENEW_INTERVAL="1",
        CHURCHMAP_INTAKE_CMD=(
            f'touch "{stall_started}"; '
            f'while [[ ! -f "{stall_release}" ]]; do sleep 0.05; done; '
            f'printf "wp_id,title,state\\nWP-A999,StaleA,queued\\n" > "{mirror_a / "status.csv"}"'
        ),
        FAKE_RCLONE_LOG=str(tmp_path / "rclone-a.log"),
    )
    env_b = _env(
        tmp_path, bin_dir, pgbin,
        CHURCHMAP_DRIVE_MIRROR=str(mirror_b),
        CHURCHMAP_PRIVATE_DIR=str(tmp_path / "private-b"),
        CHURCHMAP_INTAKE_HOST="host-b",
        CHURCHMAP_INTAKE_LOCK_TTL="2",
        CHURCHMAP_REMOTE_LOCK_RENEW_INTERVAL="1",
        CHURCHMAP_INTAKE_CMD=(
            f'printf "wp_id,title,state\\nWP-B002,FreshB,queued\\n" > "{mirror_b / "status.csv"}"'
        ),
        FAKE_RCLONE_LOG=str(tmp_path / "rclone-b.log"),
    )

    proc_a = subprocess.Popen(
        ["bash", str(repo / "muse_handoff" / "intake_cycle.sh")],
        cwd=str(repo), env=env_a, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        deadline = time.time() + 15
        while not stall_started.exists():
            assert time.time() < deadline, "host-a never reached stall point"
            assert proc_a.poll() is None, f"host-a exited early: {proc_a.stderr.read()}"
            time.sleep(0.05)

        # Wait past TTL while host-a makes no progress.
        time.sleep(2.4)

        # host-b takes over the stale remote lock and publishes its state.
        proc_b = _run_cycle(tmp_path, repo, env_b)
        assert proc_b.returncode == 0, proc_b.stdout + proc_b.stderr
        assert (remote / "outbox" / "WP-B002" / "TASK.md").is_file()
        status_after_b = (remote / "status.csv").read_text(encoding="utf-8")
        assert "WP-B002" in status_after_b
    finally:
        stall_release.write_text("resume\n", encoding="utf-8")
        out_a, err_a = proc_a.communicate(timeout=30)

    # Resumed host-a must abort before pushing or altering the shared remote state.
    assert proc_a.returncode != 0, out_a + err_a
    assert not (remote / "outbox" / "WP-A999" / "TASK.md").exists()
    assert (remote / "status.csv").read_text(encoding="utf-8") == status_after_b
    summary_a = (tmp_path / "private-a" / "intake_log.csv").read_text(encoding="utf-8")
    assert "remote-lock-lost" in summary_a
