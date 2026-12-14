"""Darwin dataless-file I/O policy and Postgres LaunchAgent template (no Drive)."""
import ctypes
import importlib.util
import os
import plistlib
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


policy = _load("dataless_io", _ROOT / "muse_handoff" / "dataless_io.py")


def test_policy_is_a_noop_outside_macos():
    def fail_loader(*args, **kwargs):
        raise AssertionError("ctypes must not be called off darwin")

    assert policy.allow_dataless_materialization(platform="linux", loader=fail_loader) is False


def test_darwin_enables_process_materialization():
    calls = []

    class FakeFunction:
        argtypes = None
        restype = None

        def __call__(self, *args):
            calls.append(args)
            return 0

    class FakeLibc:
        setiopolicy_np = FakeFunction()

    def fake_loader(name, use_errno=False):
        assert name is None and use_errno is True
        return FakeLibc()

    assert policy.allow_dataless_materialization(platform="darwin", loader=fake_loader) is True
    assert calls == [
        (
            policy.IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES,
            policy.IOPOL_SCOPE_PROCESS,
            policy.IOPOL_MATERIALIZE_DATALESS_FILES_ON,
        )
    ]
    assert calls[0] == (3, 0, 2)


def test_darwin_reports_setiopolicy_failure(monkeypatch, capsys):
    class FailingFunction:
        argtypes = None
        restype = None

        def __call__(self, *args):
            return -1

    class FakeLibc:
        setiopolicy_np = FailingFunction()

    monkeypatch.setattr(policy.ctypes, "get_errno", lambda: 22)
    assert policy.allow_dataless_materialization(
        platform="darwin", loader=lambda name, use_errno=False: FakeLibc()
    ) is False
    assert "errno 22" in capsys.readouterr().err


def test_apply_io_policy_execs_command_with_guard_env():
    helper = _ROOT / "muse_handoff" / "mac" / "apply_io_policy.py"
    code = """
import ctypes, os, sys
print(os.environ.get("CHURCHMAP_DATALESS_IO_POLICY"))
print(sys.argv[1])
if sys.platform == "darwin":
    libc = ctypes.CDLL(None)
    libc.getiopolicy_np.argtypes = [ctypes.c_int, ctypes.c_int]
    print(libc.getiopolicy_np(3, 0))
"""
    proc = subprocess.run(
        [sys.executable, str(helper), "--exec", sys.executable, "-c", code, "arg-one"],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert lines[:2] == ["1", "arg-one"]
    if sys.platform == "darwin":
        assert lines[2] == "2"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS I/O policy API")
def test_drive_sync_sets_policy_at_import_and_children_inherit(tmp_path):
    env = dict(os.environ)
    env["CHURCHMAP_DRIVE"] = str(tmp_path / "drive")
    env["CHURCHMAP_REGISTRY_DIR"] = str(tmp_path / "registries")
    code = """
import ctypes, importlib.util, subprocess, sys
from pathlib import Path
root = Path(sys.argv[1])
libc = ctypes.CDLL(None)
libc.setiopolicy_np.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
libc.getiopolicy_np.argtypes = [ctypes.c_int, ctypes.c_int]
libc.setiopolicy_np(3, 0, 0)
assert libc.getiopolicy_np(3, 0) != 2
spec = importlib.util.spec_from_file_location("drive_sync_probe", root / "muse_handoff" / "drive_sync.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
assert libc.getiopolicy_np(3, 0) == 2, libc.getiopolicy_np(3, 0)
child = subprocess.check_output(
    [sys.executable, "-c",
     "import ctypes; l=ctypes.CDLL(None); l.getiopolicy_np.argtypes=[ctypes.c_int,ctypes.c_int]; print(l.getiopolicy_np(3,0))"],
    text=True,
).strip()
assert child == "2", child
print("ok")
"""
    proc = subprocess.run(
        [sys.executable, "-c", code, str(_ROOT)],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"


def test_postgres_launchagent_has_locale_and_boot_volume_logs():
    template = _ROOT / "muse_handoff" / "mac" / "launchd" / "com.churchmap.postgres.plist.template"
    job = plistlib.loads(template.read_bytes())
    env = job["EnvironmentVariables"]
    assert env["LC_ALL"] == "en_US.UTF-8"
    assert env["LANG"] == "en_US.UTF-8"
    assert job["StandardOutPath"] == "__HOME__/Library/Logs/churchmap-postgres.out.log"
    assert job["StandardErrorPath"] == "__HOME__/Library/Logs/churchmap-postgres.err.log"
    assert "__PG_DATA__" not in job["StandardOutPath"]
    assert "__PG_DATA__" not in job["StandardErrorPath"]
