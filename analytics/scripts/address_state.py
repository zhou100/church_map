"""Offline US state/ZIP checks for planned address writes.

The source table is the tracked ``analytics/dbt/seeds/zip_state_prefixes.csv``
one row per 3-digit ZIP prefix with space-separated USPS state codes allowed at
that prefix.  It is deliberately conservative around border ZIPs: a prefix used
across a state line lists every state that uses it, so a legitimate border
address is not blocked, while a clearly foreign state (e.g. NY at a CT 068xx
ZIP) is.
"""
from __future__ import annotations

import csv
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PREFIX_SEED = ROOT / "analytics" / "dbt" / "seeds" / "zip_state_prefixes.csv"

# 3-digit prefix ranges -> allowed USPS state codes.  Special prefixes below
# refine the handful of ranges that cross a state line.
RANGES = [
    (5, 5, "ME"), (6, 9, "PR VI"), (10, 27, "MA"), (28, 29, "RI MA"),
    (30, 38, "NH"), (39, 49, "ME"), (50, 59, "VT"), (60, 69, "CT"),
    (70, 89, "NJ"), (90, 99, "AA AE AP"), (100, 149, "NY"), (150, 196, "PA"),
    (197, 199, "DE"), (200, 205, "DC MD VA"), (206, 219, "MD DC VA"),
    (220, 246, "VA"), (247, 268, "WV"), (270, 289, "NC"), (290, 299, "SC"),
    (300, 319, "GA"), (320, 349, "FL"), (350, 369, "AL"), (370, 385, "TN"),
    (386, 397, "MS"), (398, 399, "GA"), (400, 427, "KY"), (430, 459, "OH"),
    (460, 479, "IN"), (480, 499, "MI"), (500, 528, "IA"), (530, 549, "WI"),
    (550, 567, "MN"), (570, 577, "SD"), (580, 588, "ND"), (590, 599, "MT"),
    (600, 629, "IL"), (630, 658, "MO"), (660, 679, "KS"), (680, 693, "NE"),
    (700, 714, "LA"), (716, 729, "AR"), (730, 739, "OK"), (740, 749, "OK"),
    (750, 799, "TX"), (800, 816, "CO"), (820, 831, "WY"), (832, 838, "ID"),
    (840, 847, "UT"), (850, 865, "AZ"), (870, 884, "NM"), (885, 885, "TX"),
    (889, 898, "NV"), (900, 961, "CA"), (962, 966, "AA AE AP"),
    (967, 968, "HI"), (969, 969, "GU MP AS"), (970, 979, "OR"),
    (980, 994, "WA"), (995, 999, "AK"),
]
SPECIAL_PREFIXES = {
    "028": "RI MA", "039": "ME NH", "201": "VA", "340": "AA AE AP",
    "732": "OK", "733": "TX", "739": "OK", "742": "OK", "755": "TX",
    "885": "TX",
}


def build_prefix_map() -> dict[str, str]:
    out: dict[str, str] = {}
    for low, high, states in RANGES:
        for p in range(low, high + 1):
            out[f"{p:03d}"] = states
    out.update(SPECIAL_PREFIXES)
    return out


def write_seed(path: Path | None = None) -> Path:
    path = path or PREFIX_SEED
    mapping = build_prefix_map()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["zip_prefix", "states"])
        for p in range(0, 1000):
            key = f"{p:03d}"
            w.writerow([key, mapping.get(key, "")])
    return path


@lru_cache(maxsize=1)
def load_prefix_map() -> dict[str, tuple[str, ...]]:
    if PREFIX_SEED.exists():
        with PREFIX_SEED.open(encoding="utf-8", newline="") as f:
            return {
                r["zip_prefix"].strip(): tuple(r.get("states", "").split())
                for r in csv.DictReader(f)
            }
    return {k: tuple(v.split()) for k, v in build_prefix_map().items()}


def zip_states(zip_code: object) -> frozenset[str]:
    text = "".join(ch for ch in str(zip_code or "") if ch.isdigit())
    if len(text) < 5:
        return frozenset()
    return frozenset(load_prefix_map().get(text[:3], ()))


def state_fits_zip(state: object, zip_code: object) -> bool:
    """True when the state is allowed by the ZIP prefix; unknown ZIP fails open."""
    allowed = zip_states(zip_code)
    if not allowed:
        return True
    return str(state or "").strip().upper() in allowed
