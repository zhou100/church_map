"""Score the DeepSeek pilot against Muse on the same sampled rows.

Runs the same two controls the project uses:
  * ``muse_handoff/validate_returns.py`` (mechanical acceptance),
  * ``analytics/scripts/recheck_sources.py`` (re-fetch each cited page; the excerpt
    must appear verbatim), for both DeepSeek's and Muse's rows of the sample.

Writes score.json + a markdown table fragment. The recheck output is redirected to
the pilot scratch folder, never the real ``muse_handoff/returns/recheck/``.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import re
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "analytics" / "scripts"))
import recheck_sources as rs  # noqa: E402

COLUMNS_FACTS = ("status", "address", "phone", "service", "kids")
SUFFIX = {"street": "st", "avenue": "ave", "boulevard": "blvd", "drive": "dr", "road": "rd",
          "lane": "ln", "court": "ct", "place": "pl", "circle": "cir", "highway": "hwy",
          "parkway": "pkwy", "terrace": "ter", "plaza": "plz", "square": "sq", "way": "way"}
DIRECTION = {"north": "n", "south": "s", "east": "e", "west": "w"}


def read_csv(p: Path) -> list[dict]:
    with p.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def read_sample(ours: Path) -> list[dict]:
    return read_csv(ours)


def norm_street(s: str) -> str:
    s = (s or "").lower()
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    toks = []
    for t in s.split():
        if re.fullmatch(r"\d+", t):
            toks.append(t)
        elif t in SUFFIX:
            toks.append(SUFFIX[t])
        elif t in DIRECTION:
            toks.append(DIRECTION[t])
        elif t in ("saint", "st"):
            toks.append("st")
        else:
            toks.append(t)
    return " ".join(toks)


def norm_times(s: str) -> tuple:
    s = (s or "").lower().replace("\u2013", "-")
    hits = re.findall(r"\d{1,2}(?::\d{2})?\s*(?:am|pm)", s)
    if not hits:
        hits = re.findall(r"\d{1,2}:\d{2}", s)
    out = []
    for h in hits:
        h = re.sub(r"\s+", "", h)
        m = re.match(r"(\d{1,2})(?::(\d{2}))?(am|pm)?", h)
        if m:
            hh = int(m.group(1)) % 12 + (12 if m.group(3) == "pm" else 0)
            out.append("%d:%s" % (hh, m.group(2) or "00"))
    return tuple(sorted(set(out)))


def run_validate(wp: str, results: Path) -> dict:
    manifest = ROOT / "muse_handoff" / "outbox" / wp / "manifest.csv"
    cmd = [sys.executable, "-I", str(ROOT / "muse_handoff" / "validate_returns.py"),
           "ALL", str(results), "-", "--redo", "--manifest", str(manifest)]
    p = subprocess.run(cmd, capture_output=True, text=True)
    lines = (p.stdout or "").splitlines()
    errs = [l for l in lines if l.startswith("ERROR")]
    warns = [l for l in lines if l.startswith("WARN")]
    return {"exit": p.returncode, "errors": errs, "warnings": warns,
            "error_count": len(errs), "warning_count": len(warns),
            "summary": [l for l in lines if l.startswith("Results:") or l.startswith("  status:")
                        or l.startswith("  official_url:") or l.startswith("  street_address:")]}


def filtered_muse(muse: list[dict], ids: set[str], dest: Path) -> Path:
    rows = [r for r in muse if r["church_id"] in ids]
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return dest


def run_recheck(src: Path, out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    rs.OUT_DIR = out_dir
    asyncio.run(rs.run([src]))
    dest = out_dir / ("%s.csv" % src.stem)
    rows = read_csv(dest)
    return {"file": str(dest), "facts": len(rows), "verdicts": dict(Counter(r["verdict"] for r in rows)),
            "by_group": {g: dict(Counter(r["verdict"] for r in rows if r["group"] == g)) for g in COLUMNS_FACTS}}


def row_verdicts(recheck_file: Path) -> dict[str, Counter]:
    out: dict[str, Counter] = defaultdict(Counter)
    for r in read_csv(recheck_file):
        out[r["row_key"]][r["verdict"]] += 1
    return out


def metrics(ours: list[dict], muse: dict[str, dict], ours_recheck: dict, muse_recheck: dict,
            cost_rows: list[dict]) -> dict:
    ids = [r["church_id"] for r in ours]
    n = len(ids)
    def fact_rows(x): return max(1, x["facts"])
    def verified(x): return x["verdicts"].get("verified", 0)

    ours_facts = [r for r in read_csv(Path(ours_recheck["file"]))]
    muse_facts = [r for r in read_csv(Path(muse_recheck["file"]))]
    ours_rows = row_verdicts(Path(ours_recheck["file"]))
    muse_rows = row_verdicts(Path(muse_recheck["file"]))

    # Search yield: any own-site/denomination source found, not just an official_url.
    def found_source(r):
        return bool(r["official_url"] or any(r.get("%s_source_url" % g) for g in ("status", "address", "service", "kids")))

    active_agree = sum(1 for r in ours if (r["status"] == "active") == (muse[r["church_id"]]["status"] == "active"))
    addr_pairs = [(norm_street(r["street_address"]), norm_street(muse[r["church_id"]]["street_address"])) for r in ours]
    addr_scope = [(a, b) for a, b in addr_pairs if a or b]
    svc_pairs = [(norm_times(r["service_times_verbatim"]), norm_times(muse[r["church_id"]]["service_times_verbatim"])) for r in ours]
    svc_scope = [(a, b) for a, b in svc_pairs if a or b]

    total_cost = sum(float(c["cost_usd"]) for c in cost_rows)
    total_seconds = sum(float(c["seconds"]) for c in cost_rows)

    return {
        "rows": n,
        "search_yield": {
            "deepseek_rows_with_any_source": sum(1 for r in ours if found_source(r)),
            "deepseek_rows_with_official_url": sum(1 for r in ours if r["official_url"]),
            "muse_rows_with_official_url": sum(1 for r in ours if muse[r["church_id"]]["official_url"]),
            "deepseek_active": sum(1 for r in ours if r["status"] == "active"),
            "muse_active": sum(1 for r in ours if muse[r["church_id"]]["status"] == "active"),
        },
        "recheck": {
            "deepseek": {"facts": ours_recheck["facts"], "verified": verified(ours_recheck),
                         "pass_rate": verified(ours_recheck) / fact_rows(ours_recheck),
                         "verdicts": ours_recheck["verdicts"], "by_group": ours_recheck["by_group"],
                         "rows_with_any_verified": sum(1 for k in ids if ours_rows.get(k, Counter()).get("verified", 0) > 0)},
            "muse": {"facts": muse_recheck["facts"], "verified": verified(muse_recheck),
                     "pass_rate": verified(muse_recheck) / fact_rows(muse_recheck),
                     "verdicts": muse_recheck["verdicts"], "by_group": muse_recheck["by_group"],
                     "rows_with_any_verified": sum(1 for k in ids if muse_rows.get(k, Counter()).get("verified", 0) > 0)},
        },
        "agreement": {
            "active": {"agree": active_agree, "n": n, "rate": active_agree / n},
            "address": {"agree": sum(1 for a, b in addr_scope if a == b), "n": len(addr_scope),
                        "agree_all": sum(1 for a, b in addr_pairs if a == b), "n_all": n,
                        "rate": (sum(1 for a, b in addr_scope if a == b) / len(addr_scope)) if addr_scope else None},
            "service_times": {"agree": sum(1 for a, b in svc_scope if a == b), "n": len(svc_scope),
                              "agree_all": sum(1 for a, b in svc_pairs if a == b), "n_all": n,
                              "rate": (sum(1 for a, b in svc_scope if a == b) / len(svc_scope)) if svc_scope else None},
        },
        "needs_fix": {
            "deepseek_rows_with_any_recheck_failure": sum(
                1 for k in ids if any(v != "verified" for v in ours_rows.get(k, Counter()).elements())),
            "muse_rows_with_any_recheck_failure": sum(
                1 for k in ids if any(v != "verified" for v in muse_rows.get(k, Counter()).elements())),
        },
        "cost": {"total_usd": round(total_cost, 6), "per_church_usd": round(total_cost / max(n, 1), 6),
                 "total_seconds": round(total_seconds, 1), "per_church_seconds": round(total_seconds / max(n, 1), 1)},
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wp", default="WP-0070")
    ap.add_argument("--ours", required=True)
    ap.add_argument("--muse", default="")
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    ours_path = Path(args.ours).resolve()
    out_dir = (Path(args.out) if args.out else ours_path.parent / "_score").resolve()
    wp = args.wp
    muse_path = Path(args.muse) if args.muse else ROOT / "muse_handoff" / "returns" / ("results_%s.csv" % wp.replace("-", ""))

    ours = read_csv(ours_path)
    ids = {r["church_id"] for r in ours}
    muse_all = read_csv(muse_path)
    muse = {r["church_id"]: r for r in muse_all}
    cost_rows = read_csv(ours_path.parent / "cost_log.csv")

    ours_named = out_dir / "deepseek_results.csv"
    out_dir.mkdir(parents=True, exist_ok=True)
    with ours_named.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(ours[0].keys()))
        w.writeheader()
        w.writerows(ours)
    muse_sample = filtered_muse(muse_all, ids, out_dir / "muse_results.csv")

    validation = run_validate(wp, ours_named)
    ours_recheck = run_recheck(ours_named, out_dir / "recheck_deepseek")
    muse_recheck = run_recheck(muse_sample, out_dir / "recheck_muse")
    m = metrics(ours, muse, ours_recheck, muse_recheck, cost_rows)
    m["validation"] = validation
    m["wp"] = wp
    (out_dir / "score.json").write_text(json.dumps(m, indent=2), encoding="utf-8")

    print(json.dumps(m, indent=2))


if __name__ == "__main__":
    main()
