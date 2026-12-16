"""keepalive leaves deliberately paused workflows off only while hand-disabled."""
import importlib.util
import json
from pathlib import Path
import sys

import yaml

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "keepalive_workflows", ROOT / ".github" / "scripts" / "keepalive_workflows.py")
kw = importlib.util.module_from_spec(_spec)
sys.modules["keepalive_workflows"] = kw
_spec.loader.exec_module(kw)


def wf(name, state):
    return {"path": f".github/workflows/{name}", "state": state}


def test_analytics_is_no_longer_paused_and_is_re_enabled():
    assert "analytics.yml" not in kw.PAUSED_WORKFLOWS
    for state in ("disabled_manually", "disabled_inactivity"):
        enable, skipped = kw.select_workflows([wf("analytics.yml", state)])
        assert enable == [{"path": ".github/workflows/analytics.yml", "state": state}]
        assert skipped == []


def test_explicit_paused_workflow_disabled_manually_is_skipped():
    paused = {"example.yml": "Paused intentionally. Resume: gh workflow enable example.yml."}
    enable, skipped = kw.select_workflows([wf("example.yml", "disabled_manually")], paused=paused)
    assert enable == []
    assert [item["path"] for item in skipped] == [".github/workflows/example.yml"]
    assert skipped[0]["state"] == "disabled_manually"
    assert "gh workflow enable example.yml" in skipped[0]["reason"]


def test_inactivity_disabled_paused_workflow_is_re_enabled():
    paused = {"example.yml": "Paused intentionally."}
    enable, skipped = kw.select_workflows([wf("example.yml", "disabled_inactivity")], paused=paused)
    assert enable == [{"path": ".github/workflows/example.yml",
                       "state": "disabled_inactivity"}]
    assert skipped == []


def test_hand_disabled_crawl_is_re_enabled():
    enable, skipped = kw.select_workflows([wf("crawl.yml", "disabled_manually")])
    assert enable == [{"path": ".github/workflows/crawl.yml",
                       "state": "disabled_manually"}]
    assert skipped == []


def test_all_active_does_nothing():
    workflows = [wf("keepalive.yml", "active"),
                 wf("analytics.yml", "active"),
                 wf("crawl.yml", "active")]
    assert kw.select_workflows(workflows) == ([], [])


def test_several_at_once(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(kw, "PAUSED_WORKFLOWS", {
        "paused.yml": "Paused for test. Resume: gh workflow enable paused.yml.",
    })
    workflows = [
        wf("keepalive.yml", "active"),
        wf("paused.yml", "disabled_manually"),
        wf("analytics.yml", "disabled_manually"),
        wf("crawl.yml", "disabled_manually"),
        wf("tests.yml", "disabled_inactivity"),
    ]
    source = tmp_path / "workflows.json"
    source.write_text(json.dumps({"workflows": workflows}), encoding="utf-8")
    calls = []
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setattr(kw.subprocess, "run",
                        lambda *args, **kwargs: calls.append((args, kwargs)))

    assert kw.main([str(source)]) == 0

    out = capsys.readouterr().out
    assert "paused workflow .github/workflows/paused.yml is disabled_manually — skipped." in out
    assert "paused.yml" in out and "gh workflow enable paused.yml" in out
    assert "::warning::.github/workflows/paused.yml" not in out
    assert "::warning::.github/workflows/analytics.yml was disabled_manually — re-enabling" in out
    assert "::warning::.github/workflows/crawl.yml was disabled_manually — re-enabling" in out
    assert "::warning::.github/workflows/tests.yml was disabled_inactivity — re-enabling" in out
    assert calls == [
        ((["gh", "api", "-X", "PUT",
           "repos/owner/repo/actions/workflows/analytics.yml/enable"],), {"check": True}),
        ((["gh", "api", "-X", "PUT",
           "repos/owner/repo/actions/workflows/crawl.yml/enable"],), {"check": True}),
        ((["gh", "api", "-X", "PUT",
           "repos/owner/repo/actions/workflows/tests.yml/enable"],), {"check": True}),
    ]


def test_paused_only_logs_plain_notice_without_calling_gh(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(kw, "PAUSED_WORKFLOWS", {
        "paused.yml": "Paused for test. Resume: gh workflow enable paused.yml.",
    })
    source = tmp_path / "workflows.json"
    source.write_text(json.dumps({"workflows": [wf("paused.yml", "disabled_manually")]}),
                      encoding="utf-8")
    monkeypatch.setattr(kw.subprocess, "run", lambda *args, **kwargs: (_ for _ in ()).throw(
        AssertionError("must not call gh")))

    assert kw.main([str(source)]) == 0

    out = capsys.readouterr().out
    assert out.startswith("paused workflow .github/workflows/paused.yml is disabled_manually")
    assert "gh workflow enable paused.yml" in out
    assert "::warning::" not in out


def test_keepalive_workflow_runs_the_selector():
    data = yaml.safe_load((ROOT / ".github/workflows/keepalive.yml").read_text(encoding="utf-8"))
    step = next(step for step in data["jobs"]["keepalive"]["steps"]
                if step.get("name") == "Re-enable any auto-disabled scheduled workflow")
    assert "python3 .github/scripts/keepalive_workflows.py" in step["run"]
    assert "GH_TOKEN" in step["env"]
