"""Launchd intake child interpreter regression tests."""
from pathlib import Path


def test_launchd_incremental_uses_analytics_venv_python():
    from pathlib import Path
    script = Path(__file__).resolve().parents[1] / "muse_handoff" / "intake_incremental.sh"
    text = script.read_text(encoding="utf-8")
    assert 'PY="$REPO/analytics/.venv/bin/python"' in text
    assert '"$PY" muse_handoff/drive_sync.py pull "$@"' in text
    assert "\npython3 muse_handoff/drive_sync.py pull" not in text
    cycle = (Path(__file__).resolve().parents[1] / "muse_handoff" / "intake_cycle.sh").read_text(encoding="utf-8")
    assert 'check_call_first_live.py' in cycle
    assert 'churchmap_run_timeout "$cf_timeout" "$PY"' in cycle
    assert 'CHURCHMAP_ANALYTICS_PYTHON="$PY" "$PY" "$REPO/muse_handoff/drive_sync.py" pull' in cycle
