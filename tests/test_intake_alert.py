"""The Mac intake opens one owner issue after 3 consecutive pull-failed cycles."""

from tests.test_intake_cycle_no_commit import _run_cycle, _stage_repo


FAKE_GH = """#!/usr/bin/env bash
LOG="$GH_LOG"
STATE="$GH_STATE"
printf '%s\\n' "$*" | tr '\\n' ' ' >>"$LOG"
printf '\\n' >>"$LOG"
case "$1 $2" in
  "issue list")
    [[ -f $STATE ]] && printf '%s\\n' "$(cat "$STATE")"
    exit 0 ;;
  "issue create")
    printf '7\\n' >"$STATE"
    printf 'https://github.com/zhou100/church_map/issues/7\\n'
    exit 0 ;;
  "issue edit"|"issue comment"|"issue close")
    exit 0 ;;
esac
exit 1
"""


def _fake_gh(tmp_path):
    gh = tmp_path / "gh"
    gh.write_text(FAKE_GH, encoding="utf-8")
    gh.chmod(0o755)
    return gh


def _calls(log):
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def test_three_pull_failures_open_one_issue_update_then_close_on_ok(tmp_path):
    repo, pgbin, _ = _stage_repo(tmp_path, seeds=True)
    gh = _fake_gh(tmp_path)
    gh_log = tmp_path / "gh.log"
    gh_state = tmp_path / "gh_state"
    env = {"CHURCHMAP_GH": str(gh), "GH_LOG": str(gh_log), "GH_STATE": str(gh_state)}

    for attempt in (1, 2):
        proc = _run_cycle(
            tmp_path, repo, pgbin,
            env_extra={**env, "CHURCHMAP_INTAKE_CMD": "false"},
        )
        assert proc.returncode == 1
        assert _calls(gh_log) == [], "fewer than three failures must not open an issue"

    proc = _run_cycle(
        tmp_path, repo, pgbin,
        env_extra={**env, "CHURCHMAP_INTAKE_CMD": "false"},
    )
    assert proc.returncode == 1
    calls = _calls(gh_log)
    creates = [line for line in calls if line.startswith("issue create --repo zhou100/church_map")]
    assert len(creates) == 1
    assert len(calls) == 2 and calls[0].startswith("issue list --repo zhou100/church_map")
    marker = tmp_path / "private" / "pull_failure.issue"
    assert marker.read_text(encoding="utf-8").strip() == "7"
    log = (tmp_path / "private" / "intake.log").read_text(encoding="utf-8")
    assert "alert: pull failed 3 cycles in a row; opened https://github.com/zhou100/church_map/issues/7" in log

    # A fourth failure updates the same issue instead of filing another.
    proc = _run_cycle(
        tmp_path, repo, pgbin,
        env_extra={**env, "CHURCHMAP_INTAKE_CMD": "false"},
    )
    assert proc.returncode == 1
    calls = _calls(gh_log)
    assert sum("issue create" in line for line in calls) == 1
    edits = [line for line in calls if line.startswith("issue edit 7")]
    assert len(edits) == 1
    assert "4 consecutive pull-failed cycles" in edits[0]

    # The first ok cycle closes the issue and forgets the marker.
    proc = _run_cycle(tmp_path, repo, pgbin, env_extra=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    calls = _calls(gh_log)
    assert any(line.startswith("issue close 7 --repo zhou100/church_map") for line in calls)
    assert "Recovered:" in calls[-1]
    assert not marker.exists()
    log = (tmp_path / "private" / "intake.log").read_text(encoding="utf-8")
    assert "alert: scheduled intake recovered; closed zhou100/church_map#7" in log

    # No further GitHub calls after recovery.
    before = len(_calls(gh_log))
    proc = _run_cycle(tmp_path, repo, pgbin, env_extra=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len(_calls(gh_log)) == before


def test_missing_gh_does_not_mask_pull_failed_cycle(tmp_path):
    repo, pgbin, _ = _stage_repo(tmp_path, seeds=True)
    env = {"CHURCHMAP_GH": str(tmp_path / "no-such-gh"), "CHURCHMAP_INTAKE_CMD": "false"}
    for _ in range(3):
        proc = _run_cycle(tmp_path, repo, pgbin, env_extra=env)
        assert proc.returncode == 1
    log = (tmp_path / "private" / "intake.log").read_text(encoding="utf-8")
    assert "alert: pull failed 3 cycles in a row; gh is unavailable" in log
    summary = (tmp_path / "private" / "intake_log.csv").read_text(encoding="utf-8").splitlines()[-1]
    assert summary.split(",")[1] == "pull-failed"
