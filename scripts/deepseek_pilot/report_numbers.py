"""Recompute the DeepSeek-pilot numbers used in the report, from the scratch run.

Outputs counts only (no names, addresses or excerpts). Reads:
  muse_handoff/returns/results_<WP>.csv                 (Muse's delivered rows)
  muse_handoff/returns/pilot_deepseek/<WP>/results.csv  (DeepSeek's rows)
  .../cost_log.csv, .../traces/*.json
  .../_score/score.json and the two recheck CSVs
"""
from __future__ import annotations

import collections
import csv
import glob
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from search_tools import classify  # noqa: E402

WP = os.environ.get("PILOT_WP", "WP-0070")
BASE = ROOT / "muse_handoff" / "returns" / "pilot_deepseek" / WP


def read(p):
    with open(p, encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def norm_street(s):
    suffix = {"street": "st", "avenue": "ave", "boulevard": "blvd", "drive": "dr", "road": "rd",
              "lane": "ln", "court": "ct", "place": "pl", "circle": "cir", "highway": "hwy",
              "parkway": "pkwy", "terrace": "ter", "plaza": "plz", "square": "sq", "way": "way"}
    direction = {"north": "n", "south": "s", "east": "e", "west": "w"}
    toks = []
    for t in re.sub(r"[^a-z0-9 ]+", " ", (s or "").lower()).split():
        toks.append(suffix.get(t, direction.get(t, t)))
    return " ".join(toks)


def norm_times(s):
    s = (s or "").lower().replace("\u2013", "-").replace("\u2014", "-")
    s = s.replace("a.m.", "am").replace("p.m.", "pm").replace("a.m", "am").replace("p.m", "pm")
    out = set()
    for m in re.finditer(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)", s):
        h = int(m.group(1)) % 12 + (12 if m.group(3) == "pm" else 0)
        out.add("%02d:%s" % (h, m.group(2) or "00"))
    for m in re.finditer(r"(?<![\d:])(\d{1,2}):(\d{2})(?!\s*(am|pm))", s):
        out.add("%02d:%s" % (int(m.group(1)) % 24, m.group(2)))
    return out


def row_verdicts(p):
    out = collections.defaultdict(dict)
    for r in read(p):
        out[r["row_key"]][r["group"]] = r["verdict"]
    return out


def main():
    ds = {r["church_id"]: r for r in read(BASE / "results.csv")}
    muse = {r["church_id"]: r for r in read(ROOT / "muse_handoff" / "returns" / ("results_%s.csv" % WP.replace("-", "")))}
    cost = read(BASE / "cost_log.csv")
    score = json.loads((BASE / "_score" / "score.json").read_text())
    dsc = row_verdicts(BASE / "_score" / "recheck_deepseek" / "deepseek_results.csv")
    mc = row_verdicts(BASE / "_score" / "recheck_muse" / "muse_results.csv")

    ids = list(ds)
    n = len(ids)
    out = {"wp": WP, "rows": n}

    # search / fetch from traces
    searches = fetches = 0
    zero_searches = 0
    verdicts = collections.Counter()
    rows_any_hit = rows_own = rows_json_fail = 0
    json_fail_own = 0
    for f in glob.glob(str(BASE / "traces" / "*.json")):
        d = json.load(open(f, encoding="utf-8"))
        tr = d.get("trace", [])
        s = [t for t in tr if t.get("tool") == "search"]
        ft = [t for t in tr if t.get("tool") == "fetch"]
        searches += len(s)
        fetches += len(ft)
        zero_searches += sum(1 for t in s if t.get("n", 0) == 0)
        rows_any_hit += 1 if any(t.get("n", 0) > 0 for t in s) else 0
        for t in ft:
            verdicts[t.get("verdict")] += 1
        own = [t for t in ft if t.get("verdict") == "fetched"
               and classify(t.get("final_url") or t.get("url")) == "other"]
        rows_own += 1 if own else 0
        if "no parseable" in (d.get("out", {}).get("notes") or ""):
            rows_json_fail += 1
            if own:
                json_fail_own += 1
    out["search"] = {"searches": searches, "per_row": round(searches / n, 1),
                     "zero_result_searches": zero_searches, "rows_with_any_hit": rows_any_hit,
                     "rows_with_non_directory_fetch": rows_own,
                     "fetches": fetches, "fetch_verdicts": dict(verdicts)}
    out["agent"] = {"rows_without_json": rows_json_fail, "rows_without_json_but_site_found": json_fail_own}

    # facts / recheck
    out["recheck"] = {
        "deepseek": {"facts": score["recheck"]["deepseek"]["facts"],
                     "verified": score["recheck"]["deepseek"]["verified"],
                     "pass_rate": round(score["recheck"]["deepseek"]["pass_rate"], 4),
                     "fewer_than_verified": dict(collections.Counter(
                         v for r in dsc.values() for g, v in r.items() if v != "verified"))},
        "muse": {"facts": score["recheck"]["muse"]["facts"],
                 "verified": score["recheck"]["muse"]["verified"],
                 "pass_rate": round(score["recheck"]["muse"]["pass_rate"], 4),
                 "fewer_than_verified": dict(collections.Counter(
                     v for r in mc.values() for g, v in r.items() if v != "verified"))},
    }

    # facts present
    out["facts_found"] = {
        "deepseek_any_fact_row": sum(1 for r in ds.values() if any(
            r[k] for k in ("street_address", "phone", "service_times_verbatim", "kids_program_verbatim"))),
        "muse_any_fact_row": sum(1 for c in ids if any(
            muse[c][k] for k in ("street_address", "phone", "service_times_verbatim", "kids_program_verbatim"))),
        "deepseek_official_url": sum(1 for r in ds.values() if r["official_url"]),
        "muse_official_url": sum(1 for c in ids if muse[c]["official_url"]),
    }

    # agreements
    active_ds = [c for c in ids if ds[c]["status"] == "active"]
    active_muse = [c for c in ids if muse[c]["status"] == "active"]
    active_agree = sum(1 for c in ids if (ds[c]["status"] == "active") == (muse[c]["status"] == "active"))
    addr_both = [c for c in ids if ds[c]["street_address"] and muse[c]["street_address"]]
    addr_conflict = [c for c in addr_both if norm_street(ds[c]["street_address"]) != norm_street(muse[c]["street_address"])]
    svc_both = [c for c in ids if ds[c]["service_times_verbatim"] and muse[c]["service_times_verbatim"]]
    svc_overlap = [c for c in svc_both
                   if norm_times(ds[c]["service_times_verbatim"]) & norm_times(muse[c]["service_times_verbatim"])]
    out["agreement"] = {
        "active": {"deepseek_active": len(active_ds), "muse_active": len(active_muse),
                   "agree": active_agree, "rate_all": round(active_agree / n, 4),
                   },
        "address": {"both_present": len(addr_both), "conflicts": len(addr_conflict),
                    "deepseek_only": sum(1 for c in ids if ds[c]["street_address"] and not muse[c]["street_address"]),
                    "muse_only": sum(1 for c in ids if muse[c]["street_address"] and not ds[c]["street_address"]),
                    "both_absent": sum(1 for c in ids if not ds[c]["street_address"] and not muse[c]["street_address"])},
        "service_times": {
            "both_present": len(svc_both), "no_overlap": len(svc_both) - len(svc_overlap),
            "deepseek_superset": sum(1 for c in svc_overlap
                                     if norm_times(ds[c]["service_times_verbatim"]) > norm_times(muse[c]["service_times_verbatim"])),
            "deepseek_only": sum(1 for c in ids if ds[c]["service_times_verbatim"] and not muse[c]["service_times_verbatim"]),
            "muse_only": sum(1 for c in ids if muse[c]["service_times_verbatim"] and not ds[c]["service_times_verbatim"]),
            "both_absent": sum(1 for c in ids if not ds[c]["service_times_verbatim"] and not muse[c]["service_times_verbatim"]),
        },
    }
    # direction of the active disagreements
    ds_active_muse_not = [c for c in ids if ds[c]["status"] == "active" and muse[c]["status"] != "active"]
    muse_active_ds_not = [c for c in ids if muse[c]["status"] == "active" and ds[c]["status"] != "active"]
    out["agreement"]["active"]["deepseek_only_active"] = len(ds_active_muse_not)
    out["agreement"]["active"]["deepseek_only_active_verified"] = sum(
        1 for c in ds_active_muse_not if dsc[c].get("status") == "verified")
    out["agreement"]["active"]["muse_only_active"] = len(muse_active_ds_not)
    out["agreement"]["active"]["muse_only_active_verified"] = sum(
        1 for c in muse_active_ds_not if mc[c].get("status") == "verified")

    # needs_fix
    val = score["validation"]
    out["needs_fix"] = {
        "validator_rows_with_error": len({e.split()[1] for e in val["errors"]}),
        "validator_errors": val["error_count"], "validator_warnings": val["warning_count"],
        "deepseek_rows_with_recheck_failure": sum(1 for c in ids if any(v != "verified" for v in dsc[c].values())),
        "muse_rows_with_recheck_failure": sum(1 for c in ids if any(v != "verified" for v in mc[c].values())),
        "muse_package_needs_fix_rounds": 0,
    }

    # cost / time
    total = sum(float(c["cost_usd"]) for c in cost)
    secs = sum(float(c["seconds"]) for c in cost)
    out["cost_time"] = {
        "total_usd": round(total, 5), "per_church_usd": round(total / n, 5),
        "total_row_seconds": round(secs, 0), "per_church_seconds": round(secs / n, 1),
        "per_church_minutes": round(secs / n / 60, 1),
        "muse_minutes_per_church": round(sum(int(muse[c]["minutes_spent"] or 0) for c in ids) / n, 1),
        "search_calls_per_church": round(searches / n, 1),
    }

    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
