#!/usr/bin/env python3
"""Set the macOS dataless-file I/O policy, then exec a command.

Used by the intake shell entry points (and the launchd job's process tree) so
every reader, including bash ``sed``/``grep`` on Drive files and dbt's child
processes, inherits the materialization policy.  On other platforms the helper
is a no-op and still execs the command.

    apply_io_policy.py --exec /bin/bash /path/to/script.sh [args...]
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from muse_handoff.dataless_io import POLICY_ENV, allow_dataless_materialization  # noqa: E402


def main(argv: list[str]) -> int:
    args = argv[1:]
    if len(args) < 2 or args[0] != "--exec":
        print("usage: apply_io_policy.py --exec COMMAND [ARG...]", file=sys.stderr)
        return 2
    allow_dataless_materialization()
    env = dict(os.environ)
    env[POLICY_ENV] = "1"
    os.execvpe(args[1], args[1:], env)
    return 127


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
