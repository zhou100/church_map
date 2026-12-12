"""Score the DeepSeek pilot against Muse on the same sampled rows.

Runs the same two controls the project uses:
  * for verification packages, ``muse_handoff/validate_returns.py`` (mechanical
    acceptance) and ``analytics/scripts/recheck_sources.py`` (re-fetch each cited
    page; the excerpt must appear verbatim);
  * for worship-location packages, the TASK.md rules (one row per subject, enum,
    full worship street, excerpt supports the answer) plus the same re-check.

Writes score.json + the two recheck CSVs. Recheck output is redirected to the
pilot scratch folder, never the real ``muse_handoff/returns/recheck/``.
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
sys.path.insert(0, str(ROOT / "muse_handoff"))
import recheck_sources as rs  # noqa: E402
import validate_returns as vr  # noqa: E402

GROUPS = ("status", "address", "phone", "service", "kids")
SUFFIX = {"street": "st", "avenue": "ave", "boulevard": "blvd", "drive": "dr", "road": "rd",
          "lane": "ln", "court": "ct", "place": "pl", "circle": "cir", "highway": "hwy",
          "parkway": "pkwy", "terrace": "ter", "plaza": "plz", "square": "sq", "way": "way"}
DIRECTION = {"north": "n", "south": "s", "east": "e", "west": "w"}
WORSHIP_CONTEXT = re.compile(
    r"\b(worship|worship service|services?|mass|masses|sunday|join us|gather|meet|meets|visit|location|located|"
    r"directions|campus|sanctuary|come)\b", re.I)


def read_csv(p: Path) -> list[dict]:
    with p.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def norm_street(s: str) -> str:
    toks = []
    for t in re.sub(r"[^a-z0-9 ]+", " ", (s or "").lower()).split():
        toks.append(SUFFIX.get(t, DIRECTION.get(t, t)))
    return " ".join(toks)


def norm_times(s: str) -> set:
    s = (s or "").lower().replace("\u2013", "-").replace("\u2014", "-")
    s = s.replace("a.m.", "am").replace("p.m.", "pm").replace("a.m", "am").replace("p.m", "pm")
    out = set()
    for m in re.finditer(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)", s):
        h = int(m.group(1)) % 12 + (12 if m.group(3) == "pm" else 0)
        out.add("%02d:%s" % (h, m.group(2) or "00"))
    for m in re.finditer(r"(?<![\d:])(\d{1,2}):(\d{2})(?!\s*(am|pm))", s):
        out.add("%02d:%s" % (int(m.group(1)) % 24, m.group(2)))
    return out


# ---------------------------------------------------------------- validation

def run_validate_verify(wp: str, results: Path) -> dict:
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


def validate_worship(wp: str, rows: list[dict]) -> dict:
    """The TASK.md rules, mechanically, on a sampled subset of one package."""
    inputs = {r["subject_id"]: r for r in
              read_csv(ROOT / "muse_handoff" / "outbox" / wp / "worship_location_input.csv")}
    errors, warnings = [], []
    seen = Counter(r["subject_id"] for r in rows)
    for sid, n in seen.items():
        if n > 1:
            errors.append("%s appears %d times" % (sid, n))
        if sid not in inputs:
            errors.append("%s not in the package input" % sid)
    for r in rows:
        sid = r["subject_id"]
        if sid not in inputs:
            continue
        ans = r["address_is_worship_location"]
        if ans not in ("yes", "no", "unknown"):
            errors.append("%s answer %r not allowed" % (sid, ans))
        if r["subject_type"] != inputs[sid]["subject_type"]:
            errors.append("%s subject_type changed" % sid)
        if r["source_url"] and not re.match(r"^https?://", r["source_url"]):
            errors.append("%s source_url is not http(s)" % sid)
        if r["source_url"] and vr.is_directory_url(r["source_url"]):
            errors.append("%s cites a church directory (S5 locate-only)" % sid)
        if len(r["excerpt"] or "") > 200:
            errors.append("%s excerpt is longer than 200 chars" % sid)
        if not re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?Z$", r["checked_at"] or ""):
            errors.append("%s checked_at is not an ISO UTC stamp" % sid)
        if ans == "yes":
            if not (r["source_url"] and r["excerpt"]):
                errors.append("%s yes without source_url and excerpt" % sid)
            elif not vr.excerpt_supports_street(r["excerpt"], inputs[sid]["street_address"]):
                errors.append("%s yes excerpt does not state the recorded street" % sid)
            elif not WORSHIP_CONTEXT.search(r["excerpt"]):
                errors.append("%s yes excerpt is a bare address, not a worship/location statement" % sid)
        elif ans == "no":
            if not (r["source_url"] and r["excerpt"]):
                errors.append("%s no without source_url and excerpt" % sid)
            ws = r["worship_street_address"]
            if not ws or not re.match(r"^\d", ws):
                errors.append("%s no without a full worship street" % sid)
            elif not vr.excerpt_supports_street(r["excerpt"], ws):
                errors.append("%s no excerpt does not state the worship street" % sid)
        elif ans == "unknown":
            if not r["notes"]:
                errors.append("%s unknown without notes" % sid)
            if not r["source_url"]:
                warnings.append("%s unknown without a cited source" % sid)
    return {"errors": errors, "warnings": warnings,
            "error_count": len(errors), "warning_count": len(warnings),
            "rows": len(rows), "answers": dict(Counter(r["address_is_worship_location"] for r in rows))}


# ---------------------------------------------------------------- recheck

def filtered_muse(muse: list[dict], ids: set[str], dest: Path, key: str) -> Path:
    rows = [r for r in muse if r[key] in ids]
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
            "by_group": {g: dict(Counter(r["verdict"] for r in rows if r["group"] == g)) for g in GROUPS}}


def row_verdicts(recheck_file: Path) -> dict[str, dict[str, str]]:
    """row_key -> {fact group: verdict}; a row can have several facts."""
    out: dict[str, dict[str, str]] = defaultdict(dict)
    for r in read_csv(recheck_file):
        out[r["row_key"]][r["group"]] = r["verdict"]
    return out


# ---------------------------------------------------------------- metrics

def metrics_verify(ours: list[dict], muse: dict[str, dict], ours_recheck: dict, muse_recheck: dict,
                   cost_rows: list[dict]) -> dict:
    ids = [r["church_id"] for r in ours]
    n = len(ids)
    ours_rows = row_verdicts(Path(ours_recheck["file"]))
    muse_rows = row_verdicts(Path(muse_recheck["file"]))

    def found_source(r):
        return bool(r["official_url"] or any(r.get("%s_source_url" % g) for g in GROUPS))

    active_agree = sum(1 for r in ours if (r["status"] == "active") == (muse[r["church_id"]]["status"] == "active"))
    addr_scope = [(norm_street(r["street_address"]), norm_street(muse[r["church_id"]]["street_address"]))
                  for r in ours if r["street_address"] and muse[r["church_id"]]["street_address"]]
    svc_scope = [(norm_times(r["service_times_verbatim"]), norm_times(muse[r["church_id"]]["service_times_verbatim"]))
                 for r in ours if r["service_times_verbatim"] and muse[r["church_id"]]["service_times_verbatim"]]
    total_cost = sum(float(c["cost_usd"]) for c in cost_rows)
    total_seconds = sum(float(c["seconds"]) for c in cost_rows)
    ds_only_active = [r["church_id"] for r in ours if r["status"] == "active" and muse[r["church_id"]]["status"] != "active"]
    muse_only_active = [r["church_id"] for r in ours if muse[r["church_id"]]["status"] == "active" and r["status"] != "active"]
    return {
        "rows": n,
        "search_yield": {
            "deepseek_rows_with_any_source": sum(1 for r in ours if found_source(r)),
            "deepseek_rows_with_official_url": sum(1 for r in ours if r["official_url"]),
            "muse_rows_with_official_url": sum(1 for r in ours if muse[r["church_id"]]["official_url"]),
            "deepseek_active": sum(1 for r in ours if r["status"] == "active"),
            "muse_active": sum(1 for r in ours if muse[r["church_id"]]["status"] == "active"),
        },
        "recheck": _recheck_block(ours_recheck, muse_recheck, ours_rows, muse_rows, ids),
        "agreement": {
            "active": {"agree": active_agree, "n": n, "rate": active_agree / n,
                       "deepseek_only_active": len(ds_only_active),
                       "deepseek_only_active_verified": sum(1 for c in ds_only_active
                                                            if ours_rows.get(c, {}).get("status") == "verified"),
                       "muse_only_active": len(muse_only_active),
                       "muse_only_active_verified": sum(1 for c in muse_only_active
                                                        if muse_rows.get(c, {}).get("status") == "verified")},
            "address": _pair_block([(r["street_address"], muse[r["church_id"]]["street_address"]) for r in ours],
                                   lambda a, b: norm_street(a) == norm_street(b)),
            "service_times": _pair_block([(r["service_times_verbatim"], muse[r["church_id"]]["service_times_verbatim"])
                                          for r in ours],
                                         lambda a, b: bool(norm_times(a) & norm_times(b))),
        },
        "needs_fix": {
            "deepseek_rows_with_recheck_failure": sum(1 for c in ids if any(v != "verified" for v in ours_rows.get(c, {}).values())),
            "muse_rows_with_recheck_failure": sum(1 for c in ids if any(v != "verified" for v in muse_rows.get(c, {}).values())),
            "muse_package_needs_fix_rounds": 0,
        },
        "cost": {"total_usd": round(total_cost, 6), "per_church_usd": round(total_cost / max(n, 1), 6),
                 "total_seconds": round(total_seconds, 1), "per_church_seconds": round(total_seconds / max(n, 1), 1)},
    }


def metrics_worship(ours: list[dict], muse: dict[str, dict], ours_recheck: dict, muse_recheck: dict,
                    cost_rows: list[dict]) -> dict:
    ids = [r["subject_id"] for r in ours]
    n = len(ids)
    ours_rows = row_verdicts(Path(ours_recheck["file"]))
    muse_rows = row_verdicts(Path(muse_recheck["file"]))
    answer_agree = sum(1 for r in ours if r["address_is_worship_location"] == muse[r["subject_id"]]["address_is_worship_location"])
    no_pairs = [(norm_street(r["worship_street_address"]), norm_street(muse[r["subject_id"]]["worship_street_address"]))
                for r in ours if r["address_is_worship_location"] == "no"
                and muse[r["subject_id"]]["address_is_worship_location"] == "no"]
    total_cost = sum(float(c["cost_usd"]) for c in cost_rows)
    total_seconds = sum(float(c["seconds"]) for c in cost_rows)
    return {
        "rows": n,
        "answers": {
            "deepseek": dict(Counter(r["address_is_worship_location"] for r in ours)),
            "muse": dict(Counter(muse[r["subject_id"]]["address_is_worship_location"] for r in ours)),
        },
        "search_yield": {
            "deepseek_rows_with_source": sum(1 for r in ours if r["source_url"]),
            "muse_rows_with_source": sum(1 for r in ours if muse[r["subject_id"]]["source_url"]),
            "deepseek_rows_with_worship_address": sum(1 for r in ours if r["worship_street_address"]),
        },
        "recheck": _recheck_block(ours_recheck, muse_recheck, ours_rows, muse_rows, ids),
        "agreement": {
            "answer": {"agree": answer_agree, "n": n, "rate": answer_agree / n},
            "worship_address_when_both_no": {
                "agree": sum(1 for a, b in no_pairs if a == b), "n": len(no_pairs),
                "rate": (sum(1 for a, b in no_pairs if a == b) / len(no_pairs)) if no_pairs else None},
        },
        "needs_fix": {
            "deepseek_rows_with_recheck_failure": sum(1 for c in ids if any(v != "verified" for v in ours_rows.get(c, {}).values())),
            "muse_rows_with_recheck_failure": sum(1 for c in ids if any(v != "verified" for v in muse_rows.get(c, {}).values())),
        },
        "cost": {"total_usd": round(total_cost, 6), "per_subject_usd": round(total_cost / max(n, 1), 6),
                 "total_seconds": round(total_seconds, 1), "per_subject_seconds": round(total_seconds / max(n, 1), 1)},
    }


def _recheck_block(ours_recheck, muse_recheck, ours_rows, muse_rows, ids) -> dict:
    def clean(x):
        return {"facts": x["facts"], "verified": x["verdicts"].get("verified", 0),
                "pass_rate": round(x["verdicts"].get("verified", 0) / max(x["facts"], 1), 4),
                "verdicts": x["verdicts"], "by_group": x["by_group"]}
    return {
        "deepseek": {**clean(ours_recheck),
                     "rows_with_any_verified": sum(1 for c in ids if "verified" in ours_rows.get(c, {}).values())},
        "muse": {**clean(muse_recheck),
                 "rows_with_any_verified": sum(1 for c in ids if "verified" in muse_rows.get(c, {}).values())},
    }


def _pair_block(pairs: list[tuple[str, str]], same) -> dict:
    scope = [(a, b) for a, b in pairs if a or b]
    both = [(a, b) for a, b in pairs if a and b]
    return {
        "both_present": len(both),
        "conflicts": sum(1 for a, b in both if not same(a, b)),
        "one_sided": len(scope) - len(both),
        "both_absent": len(pairs) - len(scope),
        "agree_in_scope": sum(1 for a, b in scope if same(a, b)),
        "n_scope": len(scope),
        "rate": (sum(1 for a, b in scope if same(a, b)) / len(scope)) if scope else None,
    }


# ---------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wp", default="WP-0070")
    ap.add_argument("--kind", choices=("verify", "worship"), default="verify")
    ap.add_argument("--ours", required=True)
    ap.add_argument("--muse", default="")
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    ours_path = Path(args.ours).resolve()
    out_dir = (Path(args.out) if args.out else ours_path.parent / "_score").resolve()
    wp, kind = args.wp, args.kind
    if kind == "verify":
        muse_path = Path(args.muse) if args.muse else ROOT / "muse_handoff" / "returns" / ("results_%s.csv" % wp.replace("-", ""))
        key, id_key = "church_id", "church_id"
    else:
        muse_path = Path(args.muse) if args.muse else ROOT / "muse_handoff" / "returns" / ("worship_location_%s.csv" % wp.replace("-", ""))
        key, id_key = "subject_id", "subject_id"

    ours = read_csv(ours_path)
    ids = {r[id_key] for r in ours}
    muse_all = read_csv(muse_path)
    muse = {r[key]: r for r in muse_all}
    cost_rows = read_csv(ours_path.parent / "cost_log.csv")

    out_dir.mkdir(parents=True, exist_ok=True)
    ours_named = out_dir / ("deepseek_%s.csv" % ("results" if kind == "verify" else "worship"))
    with ours_named.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(ours[0].keys()))
        w.writeheader()
        w.writerows(ours)
    muse_sample = filtered_muse(muse_all, ids, out_dir / ("muse_%s.csv" % ("results" if kind == "verify" else "worship")), key)

    if kind == "verify":
        validation = run_validate_verify(wp, ours_named)
    else:
        validation = validate_worship(wp, ours)
    ours_recheck = run_recheck(ours_named, out_dir / "recheck_deepseek")
    muse_recheck = run_recheck(muse_sample, out_dir / "recheck_muse")
    m = (metrics_verify if kind == "verify" else metrics_worship)(ours, muse, ours_recheck, muse_recheck, cost_rows)
    m["validation"] = validation
    m["wp"] = wp
    m["kind"] = kind
    (out_dir / "score.json").write_text(json.dumps(m, indent=2), encoding="utf-8")
    print(json.dumps(m, indent=2))


if __name__ == "__main__":
    main()
