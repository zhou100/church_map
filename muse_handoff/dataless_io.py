"""Allow the current process tree to materialize macOS dataless files.

Google Drive for desktop stores unopened files as File Provider placeholders
(``dataless``).  A process started by launchd gets the default I/O policy
(``IOPOL_MATERIALIZE_DATALESS_FILES_DEFAULT``), which follows the system
default OFF; reading a placeholder then fails with ``EDEADLK`` (errno 11)
instead of downloading it.  Interactive Terminal processes usually inherit an
ON policy, which is why the same read succeeds from a shell.

The policy is inherited across fork and exec, so setting it once at the start
of a launcher or entry point also covers its children (shell readers, Python
subprocesses, dbt).  Outside macOS this is a no-op.
"""
from __future__ import annotations

import ctypes
import sys

POLICY_ENV = "CHURCHMAP_DATALESS_IO_POLICY"
IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES = 3
IOPOL_SCOPE_PROCESS = 0
IOPOL_MATERIALIZE_DATALESS_FILES_ON = 2


def allow_dataless_materialization(platform=None, loader=None) -> bool:
    """Enable dataless-file materialization for this process and its children.

    Returns True when the macOS policy was set, False elsewhere or on failure.
    The optional arguments let tests replace the platform and ctypes loader
    without touching a real process I/O policy.
    """
    if platform is None:
        platform = sys.platform
    if platform != "darwin":
        return False
    if loader is None:
        loader = ctypes.CDLL
    try:
        libc = loader(None, use_errno=True)
        setiopolicy = libc.setiopolicy_np
        setiopolicy.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
        setiopolicy.restype = ctypes.c_int
        ctypes.set_errno(0)
        rc = setiopolicy(
            IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES,
            IOPOL_SCOPE_PROCESS,
            IOPOL_MATERIALIZE_DATALESS_FILES_ON,
        )
    except (OSError, AttributeError) as exc:
        print(
            f"warning: could not set dataless-file I/O policy ({exc})",
            file=sys.stderr,
        )
        return False
    if rc != 0:
        err = ctypes.get_errno()
        print(
            f"warning: could not set dataless-file I/O policy (errno {err})",
            file=sys.stderr,
        )
        return False
    return True
