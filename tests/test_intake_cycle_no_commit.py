"""The Mac intake cycle stores counts privately and never commits tracked seeds."""
import os
import re
import shutil
import subprocess
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
INTAKE_CYCLE = _ROOT / "muse_handoff" / "intake_cycle.sh"
HELPERS = ("private_env.sh", "intake_lock.sh")
COUNTS = _ROOT / "muse_handoff" / "mac" / "intake_counts.py"
PG_TARGET = _ROOT / "muse_handoff" / "mac" / "pg_target.sh"


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _stage_repo(tmp_path: Path, *, seeds: bool, check_seeds: bool = False):
    repo = tmp_path / "repo"
    mac = repo / "muse_handoff" / "mac"
    mac.mkdir(parents=True)
    shutil.copy2(INTAKE_CYCLE, repo / "muse_handoff" / "intake_cycle.sh")
    for helper in HELPERS:
        shutil.copy2(_ROOT / "muse_handoff" / helper, repo / "muse_handoff" / helper)
    shutil.copy2(COUNTS, mac / "intake_counts.py")
    shutil.copy2(PG_TARGET, mac / "pg_target.sh")
    (repo / "muse_handoff" / "intake_cycle.sh").chmod(0o755)

    seeds_dir = repo / "analytics" / "dbt" / "seeds"
    seeds_dir.mkdir(parents=True)
    if seeds:
        (seeds_dir / "muse_manifest.csv").write_text("church_id\n1\n", encoding="utf-8")
        (seeds_dir / "dedup_candidates.csv").write_text("keep_id\n2\n", encoding="utf-8")

    order_log = tmp_path / "order.log"
    venv = repo / "analytics" / ".venv" / "bin"
    venv.mkdir(parents=True)
    _write_exec(
        venv / "python",
        "#!/usr/bin/env bash\n"
        f'ORDER_LOG="{order_log}"\n'
        'if [[ ${1:-} == "-" ]]; then cat >/dev/null; exit 0; fi\n'
        'case "$*" in\n'
        "  *intake_counts.py*web-queue*)\n"
        '    printf "web_packages=%s\\nweb_queued=0\\nweb_started=0\\n" "${WEB_QUEUE_COUNT:-0}"\n'
        "    exit 0 ;;\n"
        "  *intake_counts.py*status*)\n"
        "    printf 'packages=0\\ningested=0\\nopen=0\\n'\n"
        "    exit 0 ;;\n"
        "  *intake_counts.py*readiness-lists*)\n"
        '    if [[ -n ${READINESS_LISTS_COUNTS:-} ]]; then printf "%b" "$READINESS_LISTS_COUNTS"; fi\n'
        "    exit 0 ;;\n"
        "  *build_seeds.py*--check-seed-columns*)\n"
        '    if [[ ${STALE_SEED_COLUMNS:-0} == 1 ]]; then exit 1; fi\n'
        "    exit 0 ;;\n"
        "  *build_seeds.py*)\n"
        '    if [[ " $* " == *" --check-inputs "* ]]; then\n'
        '        echo "BUILD_SEEDS --check-inputs" >> "$ORDER_LOG"\n'
        "    else\n"
        '        echo "BUILD_SEEDS" >> "$ORDER_LOG"\n'
        "    fi\n"
        '    if [[ ${GUARD_FAIL:-0} == 1 ]]; then\n'
        '        echo "intake seed guard: 2 received package(s) have no return file: WP-0516, WP-0967" >&2\n'
        '        exit 1\n'
        "    fi\n"
        '    REPO="$(cd "$(dirname "$0")/../../.." && pwd)"\n'
        '    printf "church_id\\n1\\n" > "$REPO/analytics/dbt/seeds/muse_manifest.csv"\n'
        '    printf "keep_id\\n2\\n" > "$REPO/analytics/dbt/seeds/dedup_candidates.csv"\n'
        "    exit 0 ;;\n"
        "  *publish_gate*|*publish_approved*)\n"
        '    echo "PUBLISH $*" >> "$ORDER_LOG"\n'
        "    exit 0 ;;\n"
        "  *private_inputs*publish-inputs*)\n"
        '    echo "PUBLISH_INPUTS $*" >> "$ORDER_LOG"\n'
        '    if [[ -n ${R2_UPLOAD_SLEEP:-} ]]; then\n'
        '        sleep "$R2_UPLOAD_SLEEP"\n'
        "    fi\n"
        '    if [[ ${R2_UPLOAD_FAIL:-0} == 1 ]]; then\n'
        "        echo '{\"step\": \"private_inputs_publish_inputs\", \"status\": \"failed\"}'\n"
        "        exit 1\n"
        "    fi\n"
        "    if [[ ${R2_UPLOAD_OMIT_BYTES:-0} == 1 ]]; then\n"
        "        printf '{\"step\": \"private_inputs_publish_inputs\", \"status\": \"ok\", \"action\": \"skipped_recent\", \"files\": 4316}\\n'\n"
        "        exit 0\n"
        "    fi\n"
        "    printf '{\"step\": \"private_inputs_publish_inputs\", \"status\": \"ok\", \"action\": \"uploaded\", \"files\": 5, \"bytes\": %s}\\n' \"${R2_UPLOAD_BYTES:-100}\"\n"
        "    exit 0 ;;\n"
        "esac\n"
        "exit 0\n",
    )
    if check_seeds:
        dbt_body = (
            "#!/usr/bin/env bash\n"
            f'ORDER_LOG="{order_log}"\n'
            'REPO="$(cd "$(dirname "$0")/../../.." && pwd)"\n'
            'for f in muse_manifest.csv dedup_candidates.csv; do\n'
            '  [[ -f "$REPO/analytics/dbt/seeds/$f" ]] || { echo "missing $f" >&2; exit 1; }\n'
            "done\n"
            'echo "DBT_BUILD" >> "$ORDER_LOG"\n'
            "exit 0\n"
        )
    else:
        dbt_body = "#!/usr/bin/env bash\nexit 0\n"
    _write_exec(venv / "dbt", dbt_body)

    pgbin = tmp_path / "pgbin"
    pgbin.mkdir()
    _write_exec(pgbin / "pg_isready", "#!/usr/bin/env bash\nexit 0\n")
    return repo, pgbin, order_log


def _run_cycle(tmp_path: Path, repo: Path, pgbin: Path, *, git_log=None, env_extra=None):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    drive = tmp_path / "drive"
    drive.mkdir(exist_ok=True)
    private = tmp_path / "private"
    private.mkdir(exist_ok=True)
    registry = tmp_path / "registry"
    registry.mkdir(exist_ok=True)
    sock = tmp_path / "pgsock"
    sock.mkdir(exist_ok=True)
    env = dict(os.environ)
    for key in ("PUBLISH_DATABASE_URL", "BACKEND_URL", "CHURCHMAP_RCLONE_REMOTE",
                "R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY",
                "R2_BUCKET", "R2_PRIVATE_CONFIRMED"):
        env.pop(key, None)
    env.update(
        {
            "HOME": str(home),
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "CHURCHMAP_INTAKE_ENV": str(tmp_path / "absent.env"),
            "CHURCHMAP_PRIVATE_DIR": str(private),
            "CHURCHMAP_DRIVE": str(drive),
            "CHURCHMAP_REGISTRY_DIR": str(registry),
            "CHURCHMAP_PG_DIR": str(tmp_path / "pgdata"),
            "CHURCHMAP_PG_BIN": str(pgbin),
            "CHURCHMAP_PG_SOCKET": str(sock),
            "ANALYTICS_PGPORT": "55499",
            "CHURCHMAP_INTAKE_CMD": "true",
        }
    )
    if env_extra:
        env.update(env_extra)
    if git_log is not None:
        fake_git = tmp_path / "fake-git"
        _write_exec(
            fake_git,
            "#!/usr/bin/env bash\n"
            f'printf "%s\\n" "$*" >> "{git_log}"\n'
            'if [[ ${1:-} == "-C" && ${3:-} == "rev-parse" && ${4:-} == "--short" ]]; then echo abc1234; exit 0; fi\n'
            'if [[ ${1:-} == "-C" && ${3:-} == "rev-parse" && ${4:-} == "HEAD" ]]; then echo 0123456789abcdef0123456789abcdef01234567; exit 0; fi\n'
            "exit 1\n",
        )
        env["CHURCHMAP_GIT"] = str(fake_git)
    return subprocess.run(
        ["bash", str(repo / "muse_handoff" / "intake_cycle.sh")],
        cwd=str(repo), env=env, capture_output=True, text=True, timeout=120,
    )


def test_cycle_never_commits_or_pushes_generated_seeds(tmp_path):
    repo, pgbin, _ = _stage_repo(tmp_path, seeds=True)
    git_log = tmp_path / "git.log"
    seed = repo / "analytics" / "dbt" / "seeds" / "muse_manifest.csv"
    before = seed.read_bytes()

    proc = _run_cycle(tmp_path, repo, pgbin, git_log=git_log)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    log = (tmp_path / "private" / "intake.log").read_text(encoding="utf-8")
    assert "done: pulled=0 ingested=0 open=0 approved=0 written=0" in log
    calls = git_log.read_text(encoding="utf-8").splitlines()
    assert calls == [f"-C {repo} rev-parse --short HEAD"]
    assert not any(word in line for line in calls for word in (" add ", " commit ", " push "))
    assert seed.read_bytes() == before
    summary = (tmp_path / "private" / "intake_log.csv").read_text(encoding="utf-8").splitlines()[-1]
    assert summary.split(",")[1] == "ok"


def test_cycle_generates_missing_gitignored_seeds_before_dbt(tmp_path):
    repo, pgbin, order_log = _stage_repo(tmp_path, seeds=False, check_seeds=True)

    proc = _run_cycle(tmp_path, repo, pgbin)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    order = order_log.read_text(encoding="utf-8").splitlines()
    assert order == ["BUILD_SEEDS", "DBT_BUILD"]
    assert (repo / "analytics" / "dbt" / "seeds" / "muse_manifest.csv").is_file()
    assert (repo / "analytics" / "dbt" / "seeds" / "dedup_candidates.csv").is_file()


def test_cycle_builds_after_refresh_failure_and_says_so_in_status(tmp_path):
    repo, pgbin, order_log = _stage_repo(tmp_path, seeds=True, check_seeds=True)
    fake_py = repo / "analytics" / ".venv" / "bin" / "python"
    body = fake_py.read_text(encoding="utf-8")
    hook = (
        "  *refresh_published.py*)\n"
        '    echo "REFRESH_PUBLISHED" >> "$ORDER_LOG"\n'
        "    export REFRESH_FAILED=1\n"
        "    exit 1 ;;\n"
    )
    fake_py.write_text(body.replace("  *build_seeds.py*)\n", hook + "  *build_seeds.py*)\n"), encoding="utf-8")
    proc = _run_cycle(tmp_path, repo, pgbin)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    order = order_log.read_text(encoding="utf-8").splitlines()
    assert order == ["BUILD_SEEDS --check-inputs", "REFRESH_PUBLISHED", "DBT_BUILD"]
    log = (tmp_path / "private" / "intake.log").read_text(encoding="utf-8")
    assert "production published refresh failed; building without readiness changes" in log
    summary = (tmp_path / "private" / "intake_log.csv").read_text(encoding="utf-8").splitlines()[-1]
    assert summary.split(",")[1] == "ok"
    assert "readiness-refresh-failed" in summary


def test_cycle_rebuilds_seeds_when_seed_columns_are_stale_before_dbt(tmp_path):
    repo, pgbin, order_log = _stage_repo(tmp_path, seeds=True, check_seeds=True)
    old_seed = repo / "analytics" / "dbt" / "seeds" / "muse_results.csv"
    old_seed.write_text("church_id\n1\n", encoding="utf-8")

    proc = _run_cycle(tmp_path, repo, pgbin, env_extra={"STALE_SEED_COLUMNS": "1"})

    assert proc.returncode == 0, proc.stdout + proc.stderr
    order = order_log.read_text(encoding="utf-8").splitlines()
    assert order == ["BUILD_SEEDS", "DBT_BUILD"]
    log = (tmp_path / "private" / "intake.log").read_text(encoding="utf-8")
    assert "seed columns do not match" in log
    summary = (tmp_path / "private" / "intake_log.csv").read_text(encoding="utf-8").splitlines()[-1]
    assert summary.split(",")[1] == "ok"


def test_a_seed_guard_stop_stops_dbt_and_publishing(tmp_path):
    repo, pgbin, order_log = _stage_repo(tmp_path, seeds=True, check_seeds=True)

    proc = _run_cycle(
        tmp_path, repo, pgbin,
        env_extra={
            "GUARD_FAIL": "1",
            "PUBLISH_DATABASE_URL": "postgresql://example.invalid/db",
            "BACKEND_URL": "http://127.0.0.1:1",
        },
    )

    assert proc.returncode == 1
    order = order_log.read_text(encoding="utf-8").splitlines()
    assert len(order) == 1 and order[0].startswith("BUILD_SEEDS ")
    assert "--check-inputs" in order[0]
    assert not any("DBT_BUILD" in line or line.startswith("PUBLISH") for line in order)
    log = (tmp_path / "private" / "intake.log").read_text(encoding="utf-8")
    assert "seed input guard failed" in log
    summary = (tmp_path / "private" / "intake_log.csv").read_text(encoding="utf-8").splitlines()[-1]
    assert summary.split(",")[1] == "dbt-failed"
    assert summary.split(",")[-1] == "seeds-failed"


def test_cycle_uploads_r2_inputs_when_configured_and_continues_on_upload_failure(tmp_path):
    repo, pgbin, order_log = _stage_repo(tmp_path, seeds=True, check_seeds=True)
    git_log = tmp_path / "git.log"
    r2_env = {
        "R2_ACCOUNT_ID": "acct",
        "R2_ACCESS_KEY_ID": "key",
        "R2_SECRET_ACCESS_KEY": "sec",
        "R2_BUCKET": "bkt",
        "R2_PRIVATE_CONFIRMED": "true",
    }

    proc = _run_cycle(tmp_path, repo, pgbin, git_log=git_log, env_extra=r2_env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    order = order_log.read_text(encoding="utf-8").splitlines()
    assert any(line.startswith("PUBLISH_INPUTS ") and "--registry-dir" in line
               and "--min-age-hours 20" in line for line in order)
    log = (tmp_path / "private" / "intake.log").read_text(encoding="utf-8")
    assert '"action": "uploaded"' in log

    # A transient R2 upload failure logs and does not abort the intake cycle.
    proc2 = _run_cycle(tmp_path, repo, pgbin, git_log=git_log,
                       env_extra={**r2_env, "R2_UPLOAD_FAIL": "1"})
    assert proc2.returncode == 0, proc2.stdout + proc2.stderr
    log2 = (tmp_path / "private" / "intake.log").read_text(encoding="utf-8")
    assert "r2_inputs: upload failed" in log2

    # A slow upload is cut off at the timeout so it cannot hold the intake lock.
    proc3 = _run_cycle(tmp_path, repo, pgbin, git_log=git_log,
                       env_extra={**r2_env, "R2_UPLOAD_SLEEP": "15",
                                  "CHURCHMAP_R2_INPUTS_TIMEOUT": "1"})
    assert proc3.returncode == 0, proc3.stdout + proc3.stderr
    log3 = (tmp_path / "private" / "intake.log").read_text(encoding="utf-8")
    assert "r2_inputs: upload timed out after 1s; continuing intake" in log3
    assert "done: pulled=0 ingested=0 open=0 approved=0 written=0" in log3


def test_r2_upload_logs_normal_size_without_warning(tmp_path):
    repo, pgbin, _ = _stage_repo(tmp_path, seeds=True, check_seeds=True)
    r2_env = {
        "R2_ACCOUNT_ID": "acct",
        "R2_ACCESS_KEY_ID": "key",
        "R2_SECRET_ACCESS_KEY": "sec",
        "R2_BUCKET": "bkt",
        "R2_PRIVATE_CONFIRMED": "true",
        "R2_UPLOAD_BYTES": str(70 * 5368709120 // 100 - 1),
    }
    proc = _run_cycle(tmp_path, repo, pgbin, git_log=tmp_path / "git.log", env_extra=r2_env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    log = (tmp_path / "private" / "intake.log").read_text(encoding="utf-8")
    assert "r2_inputs: upload size 3758096383 bytes (5 files, 69% of 5368709120 byte limit)" in log
    assert "WARNING: upload size" not in log


def test_r2_upload_logs_size_and_warns_at_70_percent(tmp_path):
    from scripts import muse_state_store as m

    script = INTAKE_CYCLE.read_text(encoding="utf-8")
    assert f"r2_upload_limit={m.MAX_TOTAL}" in script
    assert re.search(r"^r2_warn_percent=(\d+)$", script, re.M).group(1) == "70"

    repo, pgbin, _ = _stage_repo(tmp_path, seeds=True, check_seeds=True)
    r2_env = {
        "R2_ACCOUNT_ID": "acct",
        "R2_ACCESS_KEY_ID": "key",
        "R2_SECRET_ACCESS_KEY": "sec",
        "R2_BUCKET": "bkt",
        "R2_PRIVATE_CONFIRMED": "true",
        "R2_UPLOAD_BYTES": str(70 * m.MAX_TOTAL // 100),
    }
    proc = _run_cycle(tmp_path, repo, pgbin, git_log=tmp_path / "git.log", env_extra=r2_env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    log = (tmp_path / "private" / "intake.log").read_text(encoding="utf-8")
    assert "upload size 3758096384 bytes (5 files, 70% of 5368709120 byte limit)" in log
    assert "WARNING: upload size" in log
    assert "70%" in log
    assert "at or above 70% of the limit" in log


def test_r2_upload_warns_when_result_omits_bytes(tmp_path):
    repo, pgbin, _ = _stage_repo(tmp_path, seeds=True, check_seeds=True)
    r2_env = {
        "R2_ACCOUNT_ID": "acct",
        "R2_ACCESS_KEY_ID": "key",
        "R2_SECRET_ACCESS_KEY": "sec",
        "R2_BUCKET": "bkt",
        "R2_PRIVATE_CONFIRMED": "true",
        "R2_UPLOAD_OMIT_BYTES": "1",
    }
    proc = _run_cycle(tmp_path, repo, pgbin, git_log=tmp_path / "git.log", env_extra=r2_env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    log = (tmp_path / "private" / "intake.log").read_text(encoding="utf-8")
    assert "r2_inputs: WARNING: upload size unavailable (result did not report bytes)" in log
    assert not re.search(r"r2_inputs: upload size [0-9]+ bytes", log)


def test_cycle_logs_low_web_queue_in_summary_and_intake_log(tmp_path):
    repo, pgbin, _ = _stage_repo(tmp_path, seeds=True)
    proc = _run_cycle(tmp_path, repo, pgbin, env_extra={"WEB_QUEUE_COUNT": "0"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    log = (tmp_path / "private" / "intake.log").read_text(encoding="utf-8")
    assert "topup: WARNING: web queue 0 package(s) < 40" in log
    assert "done: pulled=0 ingested=0 open=0 approved=0 written=0 publish-secret-missing;web-queue-0-low" in log
    summary = (tmp_path / "private" / "intake_log.csv").read_text(encoding="utf-8").splitlines()[-1]
    assert summary.split(",")[-1] == "publish-secret-missing;web-queue-0-low"

    repo2, pgbin2, _ = _stage_repo(tmp_path / "ok", seeds=True)
    proc2 = _run_cycle(tmp_path / "ok", repo2, pgbin2, env_extra={"WEB_QUEUE_COUNT": "40"})
    assert proc2.returncode == 0, proc2.stdout + proc2.stderr
    log2 = (tmp_path / "ok" / "private" / "intake.log").read_text(encoding="utf-8")
    assert "topup: web queue 40 package(s) >= 40" in log2
    assert "web-queue-" not in (tmp_path / "ok" / "private" / "intake_log.csv").read_text(encoding="utf-8")


def test_intake_counts_web_queue_counts_only_open_web_packages(tmp_path):
    status = tmp_path / "status.csv"
    write = status.write_text
    write(
        "wp_id,title,state\n"
        "WP-1,web open,queued\n"
        "WP-2,web started,started\n"
        "WP-3,Facebook second pass: open,queued\n"
        "WP-4,web done,ingested\n"
        "WP-5,Facebook second pass: done,ingested\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [str(_ROOT / "muse_handoff" / "mac" / "intake_counts.py"), "web-queue", str(status)],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "web_packages=2" in proc.stdout
    assert "web_queued=1" in proc.stdout and "web_started=1" in proc.stdout


def test_cycle_logs_readiness_list_and_warning_counts_in_status(tmp_path):
    repo, pgbin, _ = _stage_repo(tmp_path, seeds=True)
    proc = _run_cycle(tmp_path, repo, pgbin, env_extra={
        "READINESS_LISTS_COUNTS": "recheck=7\nexpired=3\nmart_pin_check_needed=66\nwarn_readiness_label_drift=123\n",
    })
    assert proc.returncode == 0, proc.stdout + proc.stderr
    log = (tmp_path / "private" / "intake.log").read_text(encoding="utf-8")
    assert "readiness: expired=3 recheck=7 mart_pin_check_needed=66 warn_readiness_label_drift=123" in log
    assert "done: pulled=0 ingested=0 open=0 approved=0 written=0 publish-secret-missing;web-queue-0-low;expired=3;recheck=7;mart_pin_check_needed=66;warn_readiness_label_drift=123" in log
    summary = (tmp_path / "private" / "intake_log.csv").read_text(encoding="utf-8").splitlines()[-1]
    assert summary.split(",")[-1] == "publish-secret-missing;web-queue-0-low;expired=3;recheck=7;mart_pin_check_needed=66;warn_readiness_label_drift=123"
