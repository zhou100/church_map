"""S6: state/ZIP validation uses the public ZIP-prefix reference (invented cases)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "analytics" / "scripts"))
import address_state as addr  # noqa: E402


def test_ct_zip_rejects_ny_and_accepts_ct():
    assert addr.state_fits_zip("CT", "06812") is True
    assert addr.state_fits_zip("NY", "06812") is False
    assert addr.state_fits_zip(" ct ", "06812") is True


def test_border_prefix_allows_either_state_and_unknown_zip_fails_open():
    assert addr.state_fits_zip("RI", "02879") is True
    assert addr.state_fits_zip("MA", "02879") is True
    assert addr.state_fits_zip("NY", "02879") is False
    assert addr.state_fits_zip("NY", "not-a-zip") is True
    assert addr.state_fits_zip("NY", "") is True


def test_zip_states_empty_for_malformed():
    assert addr.zip_states("123") == frozenset()
    assert addr.zip_states("06812") == frozenset({"CT"})
