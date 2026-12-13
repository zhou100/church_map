"""Regression coverage for the SC1091 guard from PR #159 (GitHub issue #167).

The guard in `tests/test_shell_scripts.py` used to test for the literal text
`disable=SC1091`, so a combined directive such as
`# shellcheck disable=SC1090,SC1091` was not rejected. This file keeps a
regression test that calls the guard against a temporary tracked fixture, plus
ShellCheck integration checks for the missing-helper and valid-helper cases.

It is a separate module on purpose: copied onto the pre-fix revision, it calls
that revision's guard, so the combined-directive cases fail there and pass at
the fix.
"""
import shutil
import subprocess

import pytest

from tests import test_shell_scripts as guard

COMBINED_DIRECTIVES = [
    "# shellcheck disable=SC1090,SC1091",
    "# shellcheck disable=SC1091,SC1090",
    "# shellcheck disable=SC1090, SC1091",
    "# shellcheck disable=SC1091, SC1090",
]


def sourced_script(directive="", helper="missing_helper.sh"):
    lines = [
        "#!/usr/bin/env bash",
        'SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"',
    ]
    if directive:
        lines.append(directive)
    lines += [
        f"# shellcheck source=SCRIPTDIR/{helper}",
        f'. "$SCRIPT_DIR/{helper}"',
    ]
    return "\n".join(lines) + "\n"


def tracked_script(tmp_path, text):
    """Write a fixture and stage it, so `git ls-files -- '*.sh'` finds it."""
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    path = tmp_path / "fixture.sh"
    path.write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", "fixture.sh"], cwd=tmp_path, check=True)
    return path


def run_shellcheck(path):
    if shutil.which("shellcheck") is None:
        pytest.skip("shellcheck is not installed")
    return subprocess.run(
        ["shellcheck", "-x", str(path)],
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("directive", COMBINED_DIRECTIVES)
def test_guard_rejects_combined_suppression_in_a_tracked_script(
    tmp_path, monkeypatch, directive
):
    tracked_script(tmp_path, sourced_script(directive))
    monkeypatch.setattr(guard, "ROOT", tmp_path)

    with pytest.raises(AssertionError):
        guard.test_shellcheck_source_suppression_is_not_used()


def test_shellcheck_reports_a_missing_helper_without_suppression(tmp_path):
    script = tmp_path / "fixture.sh"
    script.write_text(sourced_script(), encoding="utf-8")

    proc = run_shellcheck(script)

    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "SC1091" in proc.stdout, proc.stdout + proc.stderr


def test_shellcheck_follows_a_valid_sourced_helper_as_a_control(tmp_path):
    helper = tmp_path / "helper.sh"
    helper.write_text("HELPER_VALUE=ok\n", encoding="utf-8")
    script = tmp_path / "fixture.sh"
    script.write_text(
        sourced_script(helper="helper.sh") + 'printf "%s\\n" "$HELPER_VALUE"\n',
        encoding="utf-8",
    )

    proc = run_shellcheck(script)

    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.parametrize(
    "directive",
    ["# shellcheck disable=SC1090,SC1091", "# shellcheck disable=SC1091,SC1090"],
)
def test_combined_suppression_hides_the_missing_helper_from_shellcheck(
    tmp_path, directive
):
    script = tmp_path / "fixture.sh"
    script.write_text(sourced_script(directive), encoding="utf-8")

    proc = run_shellcheck(script)

    assert proc.returncode == 0, proc.stdout + proc.stderr
