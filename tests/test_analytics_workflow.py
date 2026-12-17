"""Shape of the weekly analytics workflow (#124): the guarantees it must keep."""
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/analytics.yml"


def load():
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    # PyYAML reads the bare key `on` as boolean True.
    return data, data.get("on", data.get(True))


def test_weekly_schedule_and_manual_dispatch():
    _, on = load()
    assert len(on["schedule"]) == 1
    minute, hour, dom, month, dow = on["schedule"][0]["cron"].split()
    assert dom == "*" and month == "*" and dow not in {"*", ""}
    assert "baseline_rows" in on["workflow_dispatch"]["inputs"]


def test_serialized_without_cancelling_a_running_job():
    data, _ = load()
    assert data["concurrency"]["cancel-in-progress"] is False
    assert data["permissions"] == {"contents": "read"}


def test_disposable_database_and_postgres_service():
    data, _ = load()
    job = data["jobs"]["run"]
    assert "postgres" in job["services"]
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "churchmap_run_$(python -c 'import secrets; print(secrets.token_hex(16))')" in text


def test_missing_configuration_fails_first_and_by_name():
    data, _ = load()
    first = data["jobs"]["run"]["steps"][0]
    assert first["name"] == "Require secrets and variables"
    for name in ("PROD_READONLY_DATABASE_URL", "R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID",
                 "R2_SECRET_ACCESS_KEY", "R2_BUCKET", "R2_PRIVATE_CONFIRMED"):
        assert name in first["run"]
    assert "ANALYTICS_INPUTS_RUN_ID" not in first["run"]
    assert "ANALYTICS_INPUTS_MANIFEST_SHA256" not in first["run"]
    assert "exit 1" in first["run"]


def test_restore_uses_latest_verified_inputs_and_national_default():
    data, _ = load()
    env = data["jobs"]["run"]["env"]
    assert "national" in env["VISIT_READY_COVERAGE"]
    assert "california_only" not in env["VISIT_READY_COVERAGE"]
    restore_step = next(s for s in data["jobs"]["run"]["steps"]
                        if s.get("name") == "Restore private inputs from R2 and rebuild seeds")
    assert "--latest" in restore_step["run"]
    assert "--run-id" not in restore_step["run"]


def test_production_url_only_reaches_capture_steps():
    data, _ = load()
    for step in data["jobs"]["run"]["steps"]:
        env = step.get("env", {})
        if "PROD_READONLY_DATABASE_URL" in env:
            assert step["name"] in {"Require secrets and variables",
                                    "First run only — write the private baseline",
                                    "Capture, build and accept (cloud_dbt)"}
    assert "PROD_READONLY_DATABASE_URL" not in data["jobs"]["run"].get("env", {})


def test_no_artifacts_and_failure_opens_an_issue():
    data, _ = load()
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "upload-artifact" not in text
    alert = data["jobs"]["alert"]
    assert alert["needs"] == ["run"]
    assert "failure()" in alert["if"] and "cancelled" in alert["if"]
    assert alert["permissions"] == {"issues": "write"}
    assert "gh issue create" in alert["steps"][0]["run"]


def test_timeout_and_parallel_restore_fit_large_inputs():
    from backend.scrapers_v2 import r2 as r2_mod
    from scripts import muse_state_store as m

    data, _ = load()
    assert data["jobs"]["run"]["timeout-minutes"] >= 60
    assert m.DEFAULT_WORKERS >= 16
    assert r2_mod.MAX_POOL_CONNECTIONS >= m.DEFAULT_WORKERS
    assert m.MAX_FILES >= 150000
    assert m.MAX_TOTAL >= 5 * 1024 * 1024 * 1024
