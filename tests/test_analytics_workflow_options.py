"""Guard the analytics workflow's disposable Postgres service options."""
import shlex
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/analytics.yml"


def _options() -> str:
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return doc["jobs"]["run"]["services"]["postgres"]["options"]


def test_postgres_options_contain_only_health_flags_and_shm_size():
    options = _options()
    assert "#" not in options, options
    parts = shlex.split(options)
    flags = [p for p in parts if p.startswith("--")]
    assert flags == [
        "--health-cmd",
        "--health-interval",
        "--health-timeout",
        "--health-retries",
        "--shm-size=256m",
    ], flags
    assert "pg_isready -U analytics_job -d postgres" in parts
    assert "256mb" not in options


def test_postgres_options_shm_size_uses_docker_unit():
    options = _options()
    shm = shlex.split(options)[shlex.split(options).index("--shm-size=256m")]
    value = shm.split("=", 1)[1]
    assert value.endswith("m") and value[:-1].isdigit()
