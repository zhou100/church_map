"""Re-enable auto-disabled scheduled workflows, except deliberately paused ones.

``PAUSED_WORKFLOWS`` is the short named list of workflows the owner intentionally
left off, with the reason and how to resume each. A listed workflow is skipped
only while GitHub reports its state as ``disabled_manually``; an
``disabled_inactivity`` workflow and every unlisted workflow keep the old
behaviour of being re-enabled.
"""
from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys


PAUSED_WORKFLOWS = {
    "analytics.yml": (
        "Owner paused the weekly analytics job on 2026-12-15 (#212) so the "
        "public visit-ready count stays as it is. Resume: remove analytics.yml "
        "from PAUSED_WORKFLOWS in .github/scripts/keepalive_workflows.py and "
        "run `gh workflow enable analytics.yml`."
    ),
}


def select_workflows(workflows, paused=None):
    """Split disabled workflows into (to_enable, paused_skipped)."""
    paused = PAUSED_WORKFLOWS if paused is None else paused
    enable, skipped = [], []
    for workflow in workflows:
        path, state = workflow.get("path"), workflow.get("state")
        if not isinstance(path, str) or not isinstance(state, str):
            continue
        if not state.startswith("disabled_"):
            continue
        name = PurePosixPath(path).name
        if state == "disabled_manually" and name in paused:
            skipped.append({"path": path, "state": state, "reason": paused[name]})
        else:
            enable.append({"path": path, "state": state})
    return enable, skipped


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    source = Path(argv[0]) if argv else None
    raw = source.read_text(encoding="utf-8") if source else sys.stdin.read()
    try:
        data = json.loads(raw) if raw.strip() else {"workflows": []}
    except json.JSONDecodeError:
        data = {"workflows": []}
    workflows = data.get("workflows", []) if isinstance(data, dict) else data
    enable, skipped = select_workflows(workflows)
    for item in skipped:
        print(f"paused workflow {item['path']} is {item['state']} — skipped. {item['reason']}")
    if not enable:
        if not skipped:
            print("all workflows active")
        return 0
    repo = os.environ["GITHUB_REPOSITORY"]
    for item in enable:
        print(f"::warning::{item['path']} was {item['state']} — re-enabling")
        name = PurePosixPath(item["path"]).name
        subprocess.run(
            ["gh", "api", "-X", "PUT",
             f"repos/{repo}/actions/workflows/{name}/enable"],
            check=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
