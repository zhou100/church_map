"""Every tracked shell script is linted, and a resolvable source is not suppressed.

The intake is shell, and its scripts source shared helpers through
`# shellcheck source=SCRIPTDIR/...`. ShellCheck only follows those with `-x`;
adding `disable=SC1091` instead hides the sourced file from the linter.

`disable=` takes a comma-separated list of codes, so the guard parses the
directive instead of matching the literal string `disable=SC1091`: otherwise
`disable=SC1090,SC1091` and `disable=SC1090, SC1091` slip through, in either
order. `disable=SC1090` on its own stays legitimate for a source whose path is
only known at runtime.
"""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
IGNORED = {".git", ".venv", "venv", "node_modules", "__pycache__"}
PROHIBITED_CODE = "SC1091"

# A ShellCheck directive is a comment line. The code list runs to the next `#`
# (an inline reason) or the end of the line. Scan every SC code in it instead
# of trusting the literal spelling: the guard rejects the prohibited code in
# any list position, order or spacing.
DISABLE_DIRECTIVE = re.compile(
    r"^\s*#\s*shellcheck\s+disable\s*=\s*(?P<codes>[^#\n]*)",
    re.IGNORECASE,
)
SHELLCHECK_CODE = re.compile(r"\bSC\d+\b", re.IGNORECASE)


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


def prohibited_suppressions(text):
    """Return (line number, line) for every disable directive naming SC1091."""
    found = []
    for number, line in enumerate(text.splitlines(), start=1):
        match = DISABLE_DIRECTIVE.match(line)
        if match is None:
            continue
        codes = {
            code.upper() for code in SHELLCHECK_CODE.findall(match.group("codes"))
        }
        if PROHIBITED_CODE in codes:
            found.append((number, line))
    return found


def test_shellcheck_source_suppression_is_not_used():
    offenders = []
    for path in shell_scripts():
        text = path.read_text(encoding="utf-8")
        for number, line in prohibited_suppressions(text):
            offenders.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()}")
    assert not offenders, (
        "SC1091 hides the sourced file from `shellcheck -x`:\n"
        + "\n".join(offenders)
        + "\nrun `shellcheck -x` and point `# shellcheck source=SCRIPTDIR/<path>` "
        "at the resolved helper instead; only runtime-resolved sources may keep "
        "`disable=SC1090` on its own"
    )


@pytest.mark.parametrize(
    "directive",
    [
        "# shellcheck disable=SC1091",
        "# shellcheck disable=SC1090,SC1091",
        "# shellcheck disable=SC1091,SC1090",
        "# shellcheck disable=SC1090, SC1091",
        "# shellcheck disable=SC1091, SC1090",
        "# shellcheck disable = SC1090, SC1091",
        "    #shellcheck disable=SC1090,SC1091  # combined directive",
    ],
)
def test_disabled_sc1091_is_rejected_individually_and_in_lists(directive):
    text = "#!/usr/bin/env bash\n" + directive + '\n. "$SCRIPT_DIR/helper.sh"\n'
    assert [(2, directive)] == prohibited_suppressions(text)


@pytest.mark.parametrize(
    "directive",
    [
        "# shellcheck disable=SC1090",
        "# shellcheck disable=SC1090,SC2317",
        "    # shellcheck disable=SC1090  # owner-supplied config",
        "# do not add disable=SC1091 for a helper on disk",  # prose, not a directive
        "# shellcheck source=SCRIPTDIR/helper.sh",
    ],
)
def test_sc1090_only_and_unrelated_text_are_allowed(directive):
    assert prohibited_suppressions(directive) == []


def test_every_shell_script_passes_shellcheck():
    if shutil.which("shellcheck") is None:
        pytest.skip("shellcheck is not installed")
    proc = subprocess.run(
        ["shellcheck", "-x", *map(str, shell_scripts())],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
