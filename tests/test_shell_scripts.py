"""Every tracked shell script is linted, and a resolvable source is not suppressed.

The intake is shell, and its scripts source shared helpers through
`# shellcheck source=SCRIPTDIR/...`. ShellCheck only follows those with `-x`;
adding `disable=SC1091` instead hides the sourced file from the linter.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
IGNORED = {".git", ".venv", "venv", "node_modules", "__pycache__"}


def shell_scripts():
    if (ROOT / ".git").exists():
        out = subprocess.run(
            ["git", "ls-files", "-z", "--", "*.sh"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        return sorted(ROOT / name for name in out.stdout.split("\0") if name)
    return sorted(p for p in ROOT.rglob("*.sh") if not IGNORED.intersection(p.parts))


def test_shellcheck_source_suppression_is_not_used():
    for path in shell_scripts():
        text = path.read_text(encoding="utf-8")
        assert "disable=SC1091" not in text, (
            f"{path.relative_to(ROOT)}: run `shellcheck -x` and point "
            "`# shellcheck source=SCRIPTDIR/<path>` at the sourced file; "
            "disable=SC1091 hides that file from the linter"
        )


def test_every_shell_script_passes_shellcheck():
    if shutil.which("shellcheck") is None:
        pytest.skip("shellcheck is not installed")
    proc = subprocess.run(
        ["shellcheck", "-x", *map(str, shell_scripts())],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
