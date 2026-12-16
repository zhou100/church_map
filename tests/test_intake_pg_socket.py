"""Unix-socket Postgres for the launchd-driven Mac intake.

The reported failure: from SSH `pg_isready -h 127.0.0.1 -p 5433` answers at once,
but the same probe from a launchd job stalls for minutes on macOS Local Network
privacy. These tests pin the replacement: a socket target resolved from
CHURCHMAP_PG_DIR, hard timeouts around every probe, and one log line per step.
No Postgres, dbt, launchd or Drive is involved.
"""
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
INTAKE_CYCLE = _ROOT / "muse_handoff" / "intake_cycle.sh"
PG_TARGET = _ROOT / "muse_handoff" / "mac" / "pg_target.sh"
PG_START = _ROOT / "muse_handoff" / "mac" / "pg_start.sh"
SETUP = _ROOT / "muse_handoff" / "mac" / "setup_mac_intake.sh"
RCLONE_DRIVE = _ROOT / "muse_handoff" / "mac" / "rclone_drive.sh"
COUNTS = _ROOT / "muse_handoff" / "mac" / "intake_counts.py"
OWNER_TODO = _ROOT / "OWNER_TODO.md"


def _run_lib(body, *args, env=None):
    """Source pg_target.sh, then run a short body with $2.. as arguments."""
    script = 'set -uo pipefail\n. "$1"\n' + body
    base = dict(os.environ)
    base.pop("CHURCHMAP_PG_SOCKET", None)
    if env:
        base.update(env)
    return subprocess.run(
        ["bash", "-c", script, "pg-target", str(PG_TARGET), *map(str, args)],
        capture_output=True,
        text=True,
        env=base,
        timeout=60,
    )


def _unix_socket_file(path):
    """Create a real AF_UNIX socket file; `test -S` must see it."""
    # Bind through a relative name: the CI tmp path can exceed the short
    # sun_path limit (about 104 bytes on macOS) even when the directory itself
    # is usable by Postgres.
    cwd = os.getcwd()
    os.chdir(path.parent)
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(path.name)
        finally:
            sock.close()
    finally:
        os.chdir(cwd)


def test_macos_defaults_to_pgdata_when_the_socket_file_exists(tmp_path):
    pgdata = tmp_path / "pg"
    pgdata.mkdir()
    _unix_socket_file(pgdata / ".s.PGSQL.5433")

    result = _run_lib(
        'uname() { printf "Darwin\\n"; }\nchurchmap_pg_socket "$2" "$3"\n',
        pgdata,
        "5433",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(pgdata)


def test_macos_without_a_socket_file_keeps_tcp(tmp_path):
    pgdata = tmp_path / "pg"
    pgdata.mkdir()
    # Wrong port: the default must look for .s.PGSQL.<configured port>.
    _unix_socket_file(pgdata / ".s.PGSQL.5432")

    result = _run_lib(
        'uname() { printf "Darwin\\n"; }\nchurchmap_pg_socket "$2" "$3"\n',
        pgdata,
        "5433",
    )
    assert result.returncode != 0
    assert result.stdout.strip() == ""


def test_linux_never_switches_to_the_socket(tmp_path):
    pgdata = tmp_path / "pg"
    pgdata.mkdir()
    _unix_socket_file(pgdata / ".s.PGSQL.5433")

    result = _run_lib(
        'uname() { printf "Linux\\n"; }\nchurchmap_pg_socket "$2" "$3"\n',
        pgdata,
        "5433",
    )
    assert result.returncode != 0
    assert result.stdout.strip() == ""


def test_explicit_churchmap_pg_socket_wins_everywhere(tmp_path):
    explicit = tmp_path / "explicit-socket-dir"
    result = _run_lib(
        'uname() { printf "Linux\\n"; }\nchurchmap_pg_socket "$2" "$3"\n',
        tmp_path / "no-such-pgdata",
        "5433",
        env={"CHURCHMAP_PG_SOCKET": str(explicit)},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(explicit)


def test_psycopg_url_carries_the_socket_as_a_host_parameter():
    result = _run_lib(
        'churchmap_pg_url "$2" analytics churchmap_analytics "$3"\n',
        "/Volumes/data/code/church map-pg",
        "5433",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == (
        "postgresql://analytics@/churchmap_analytics"
        "?host=/Volumes/data/code/church%20map-pg&port=5433"
    )

    # A URL without a port would make libpq look for .s.PGSQL.5432.
    psycopg_conninfo = pytest.importorskip("psycopg.conninfo")
    parsed = psycopg_conninfo.conninfo_to_dict(result.stdout.strip())
    assert parsed["host"] == "/Volumes/data/code/church map-pg"
    assert parsed["port"] == "5433"


def test_hard_timeout_turns_a_hang_into_an_immediate_failure():
    started = time.monotonic()
    result = _run_lib('churchmap_run_timeout "$2" sleep 30; printf "rc=%s\\n" "$?"\n', 1)
    elapsed = time.monotonic() - started
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "rc=124"
    assert elapsed < 10, f"watchdog did not fire: {elapsed:.1f}s"


def _write_exec(path, body):
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _stage_repo(tmp_path, *, with_pg_ctl=False):
    repo = tmp_path / "repo"
    mac = repo / "muse_handoff" / "mac"
    mac.mkdir(parents=True)
    shutil.copy2(INTAKE_CYCLE, repo / "muse_handoff" / "intake_cycle.sh")
    for helper in ("private_env.sh", "intake_lock.sh"):
        shutil.copy2(_ROOT / "muse_handoff" / helper, repo / "muse_handoff" / helper)
    shutil.copy2(RCLONE_DRIVE, mac / "rclone_drive.sh")
    shutil.copy2(COUNTS, mac / "intake_counts.py")
    shutil.copy2(PG_TARGET, mac / "pg_target.sh")
    (repo / "muse_handoff" / "intake_cycle.sh").chmod(0o755)
    (mac / "rclone_drive.sh").chmod(0o755)

    venv = repo / "analytics" / ".venv" / "bin"
    venv.mkdir(parents=True)
    _write_exec(
        venv / "python",
        "#!/usr/bin/env bash\n"
        'printf "PY %s\\n" "$*" >>"$PY_LOG"\n'
        'if [[ ${1:-} == "-" ]]; then cat >/dev/null; exit 0; fi\n'
        'case "$*" in *status*) printf "packages=0\\ningested=0\\nopen=0\\n";; esac\n'
        "exit 0\n",
    )
    _write_exec(
        venv / "dbt",
        "#!/usr/bin/env bash\n"
        'printf "DBT_PGHOST=%s\\n" "${ANALYTICS_PGHOST:-}" >>"$DBT_LOG"\n'
        "exit 0\n",
    )

    pgbin = tmp_path / "pgbin"
    pgbin.mkdir()
    _write_exec(
        pgbin / "pg_isready",
        "#!/usr/bin/env bash\n"
        'printf "PG %s\\n" "$*" >>"$PG_LOG"\n'
        'if [[ ${PG_HANG:-0} == 1 ]]; then exec sleep 30; fi\n'
        'if [[ -n ${PG_READY_MARKER:-} && ! -f $PG_READY_MARKER ]]; then exit 1; fi\n'
        "exit 0\n",
    )
    if with_pg_ctl:
        _write_exec(
            pgbin / "pg_ctl",
            "#!/usr/bin/env bash\n"
            'printf "PGCTL %s\\n" "$*" >>"$PGCTL_LOG"\n'
            ': >"$PG_READY_MARKER"\n'
            "exit 0\n",
        )
    return repo, pgbin


def _env(tmp_path, pgbin, *, pg_dir=None, **overrides):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    drive = tmp_path / "drive"
    drive.mkdir(exist_ok=True)
    pg_dir = pg_dir or (tmp_path / "pgdata")
    pg_dir.mkdir(exist_ok=True)
    env = dict(os.environ)
    for key in (
        "CHURCHMAP_RCLONE_REMOTE",
        "CHURCHMAP_RCLONE_BIN",
        "CHURCHMAP_PG_SOCKET",
        "CHURCHMAP_INTAKE_CMD",
        "ANALYTICS_DATABASE_URL",
        "ANALYTICS_PGHOST",
        "PUBLISH_DATABASE_URL",
        "BACKEND_URL",
        "PG_READY_MARKER",
        "PG_HANG",
    ):
        env.pop(key, None)
    env.update(
        {
            "HOME": str(home),
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "CHURCHMAP_INTAKE_ENV": str(tmp_path / "absent.env"),
            "CHURCHMAP_PRIVATE_DIR": str(tmp_path / "private"),
            "CHURCHMAP_DRIVE": str(drive),
            "CHURCHMAP_PG_DIR": str(pg_dir),
            "CHURCHMAP_PG_BIN": str(pgbin),
            "CHURCHMAP_INTAKE_CMD": "true",
            "CHURCHMAP_GIT_PUSH": "0",
            "PY_LOG": str(tmp_path / "py.log"),
            "DBT_LOG": str(tmp_path / "dbt.log"),
            "PG_LOG": str(tmp_path / "pg.log"),
            "PGCTL_LOG": str(tmp_path / "pgctl.log"),
        }
    )
    env.update(overrides)
    return env


def _run_cycle(repo, env, timeout=120):
    return subprocess.run(
        ["bash", str(repo / "muse_handoff" / "intake_cycle.sh")],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _lines(path):
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def test_cycle_uses_the_socket_for_every_client_and_logs_each_step(tmp_path):
    repo, pgbin = _stage_repo(tmp_path)
    sock = tmp_path / "pgsock"
    sock.mkdir()
    env = _env(tmp_path, pgbin, CHURCHMAP_PG_SOCKET=str(sock))

    proc = _run_cycle(repo, env)
    assert proc.returncode == 0, proc.stdout + proc.stderr

    probe_lines = [line for line in _lines(tmp_path / "pg.log") if line.startswith("PG ")]
    assert probe_lines, "pg_isready was never called"
    assert all("-t 3" in line and "-q" in line for line in probe_lines)
    assert all(f"-h {sock}" in line for line in probe_lines), probe_lines

    py_lines = _lines(tmp_path / "py.log")
    db_probe = next(line for line in py_lines if line.startswith("PY - "))
    assert db_probe.startswith("PY - postgresql://")
    assert f"?host={sock}" in db_probe
    assert "&port=5433" in db_probe
    assert "127.0.0.1:5433" not in db_probe

    dbt_lines = _lines(tmp_path / "dbt.log")
    assert dbt_lines == [f"DBT_PGHOST={sock}"]

    log_text = "\n".join(_lines(tmp_path / "private" / "intake.log"))
    assert f"pg: using Unix socket {sock}" in log_text
    for name in ("pull", "preflight", "pg", "ingest", "dbt", "publish", "topup"):
        assert f"step {name}:" in log_text, f"missing step line for {name}"


def test_start_command_keeps_loopback_listen_and_uses_socket_only_for_k(tmp_path):
    pgdata = tmp_path / "pgdata"
    pgdata.mkdir()
    repo, pgbin = _stage_repo(tmp_path, with_pg_ctl=True)
    sock = tmp_path / "pgsock"
    sock.mkdir()
    env = _env(
        tmp_path,
        pgbin,
        pg_dir=pgdata,
        CHURCHMAP_PG_SOCKET=str(sock),
        PG_READY_MARKER=str(tmp_path / "ready.marker"),
    )

    proc = _run_cycle(repo, env)
    assert proc.returncode == 0, proc.stdout + proc.stderr

    pgctl = _lines(tmp_path / "pgctl.log")
    assert len(pgctl) == 1, pgctl
    start = pgctl[0]
    assert f"-D {pgdata}" in start
    assert f"-k {pgdata}" in start
    assert "-c listen_addresses=127.0.0.1" in start
    assert f"listen_addresses={sock}" not in start


def test_hanging_pg_isready_becomes_a_logged_skip_not_a_stall(tmp_path):
    repo, pgbin = _stage_repo(tmp_path)  # no pg_ctl, so no start retry loop
    env = _env(tmp_path, pgbin, PG_HANG="1")

    started = time.monotonic()
    proc = _run_cycle(repo, env, timeout=90)
    elapsed = time.monotonic() - started
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert elapsed < 20, f"the cycle stalled for {elapsed:.1f}s"

    log_text = "\n".join(_lines(tmp_path / "private" / "intake.log"))
    assert "timed out after 3s" in log_text
    assert "skip: local Postgres is not ready" in log_text
    summary = _lines(tmp_path / "private" / "intake_log.csv")[-1]
    assert "postgres-missing" in summary


def test_hanging_pg_ctl_start_times_out_releases_lock_and_skips(tmp_path):
    pgdata = tmp_path / "pgdata"
    pgdata.mkdir()
    repo, pgbin = _stage_repo(tmp_path, with_pg_ctl=True)
    _write_exec(
        pgbin / "pg_ctl",
        "#!/usr/bin/env bash\n"
        'printf "PGCTL %s\\n" "$*" >>"$PGCTL_LOG"\n'
        "exec sleep 30\n",
    )
    sock = tmp_path / "pgsock"
    sock.mkdir()
    env = _env(
        tmp_path,
        pgbin,
        pg_dir=pgdata,
        CHURCHMAP_PG_SOCKET=str(sock),
        PG_READY_MARKER=str(tmp_path / "ready.marker"),
        CHURCHMAP_PG_START_TIMEOUT="1",
    )

    started = time.monotonic()
    proc = _run_cycle(repo, env, timeout=30)
    elapsed = time.monotonic() - started
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert elapsed < 15, f"the hung pg_ctl start stalled the cycle for {elapsed:.1f}s"

    log_text = "\n".join(_lines(tmp_path / "private" / "intake.log"))
    assert "pg: pg_ctl start timed out after 1s" in log_text
    assert "skip: local Postgres is not ready" in log_text
    summary = _lines(tmp_path / "private" / "intake_log.csv")[-1]
    assert "postgres-missing" in summary
    lock = _lines(tmp_path / "drive" / ".churchmap-intake.lock")
    assert any(line == "state=released" for line in lock), lock


def test_pg_start_times_out_a_hung_pg_ctl(tmp_path):
    pgdata = tmp_path / "pgdata"
    pgdata.mkdir()
    sock = tmp_path / "pgsock"
    sock.mkdir()
    pgbin = tmp_path / "pgbin"
    pgbin.mkdir()
    _write_exec(pgbin / "pg_isready", "#!/usr/bin/env bash\nexit 1\n")
    _write_exec(
        pgbin / "pg_ctl",
        "#!/usr/bin/env bash\n"
        'printf "PGCTL %s\\n" "$*" >>"$PGCTL_LOG"\n'
        "exec sleep 30\n",
    )
    env = _env(
        tmp_path,
        pgbin,
        pg_dir=pgdata,
        CHURCHMAP_PG_SOCKET=str(sock),
        CHURCHMAP_PG_START_TIMEOUT="1",
        CHURCHMAP_PG_BIN=str(pgbin),
    )

    started = time.monotonic()
    proc = subprocess.run(
        ["bash", str(PG_START)], env=env, capture_output=True, text=True, timeout=30
    )
    elapsed = time.monotonic() - started
    assert proc.returncode == 124, proc.stdout + proc.stderr
    assert elapsed < 15, f"the hung pg_ctl start stalled for {elapsed:.1f}s"
    assert "pg_start: pg_ctl start timed out after 1s" in proc.stderr
    assert len(_lines(tmp_path / "pgctl.log")) == 1


def test_pg_start_probes_the_socket_and_keeps_the_server_on_loopback(tmp_path):
    pgdata = tmp_path / "pgdata"
    pgdata.mkdir()
    sock = tmp_path / "pgsock"
    sock.mkdir()
    pgbin = tmp_path / "pgbin"
    pgbin.mkdir()
    _write_exec(
        pgbin / "pg_isready",
        "#!/usr/bin/env bash\n"
        'printf "PG %s\\n" "$*" >>"$PG_LOG"\n'
        "exit 1\n",
    )
    _write_exec(
        pgbin / "pg_ctl",
        "#!/usr/bin/env bash\n"
        'printf "PGCTL %s\\n" "$*" >>"$PGCTL_LOG"\n'
        "exit 0\n",
    )
    env = _env(
        tmp_path,
        pgbin,
        pg_dir=pgdata,
        CHURCHMAP_PG_SOCKET=str(sock),
        PG_LOG=str(tmp_path / "pgstart.log"),
        PGCTL_LOG=str(tmp_path / "pgctl.log"),
    )
    env["CHURCHMAP_PG_BIN"] = str(pgbin)

    proc = subprocess.run(
        ["bash", str(PG_START)], env=env, capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    probe = _lines(tmp_path / "pgstart.log")[0]
    assert f"-h {sock}" in probe and "-t 3" in probe and "-q" in probe
    start = _lines(tmp_path / "pgctl.log")[0]
    assert f"-k {pgdata}" in start
    assert "-c listen_addresses=127.0.0.1" in start
    assert f"listen_addresses={sock}" not in start


def test_setup_writes_the_socket_and_leaves_tcp_client_settings_commented():
    active = [
        line.strip()
        for line in SETUP.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert 'CHURCHMAP_PG_SOCKET="$PG_DIR"' in active
    assert not [line for line in active if line.startswith("ANALYTICS_PGHOST=")]
    assert not [line for line in active if line.startswith("ANALYTICS_DATABASE_URL=")]


def test_owner_todo_documents_the_one_line_sed_and_the_verification():
    text = OWNER_TODO.read_text(encoding="utf-8")
    assert (
        "sed -i '' -E 's/^(ANALYTICS_DATABASE_URL|ANALYTICS_PGHOST)=/#\\1=/' "
        "~/.config/churchmap/intake.env"
    ) in text
    assert "CHURCHMAP_PG_SOCKET=" in text
    assert "launchctl kickstart" in text
    assert "show listen_addresses" in text
