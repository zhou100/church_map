"""OpenStreetMap minimum profile (#133): extract, match, dry run, review, apply, revert.

Fills only EMPTY church fields from a matched OSM place of worship, with
provenance (``osm_fills``: source=osm, element type/id/version/timestamp, the
extract's timestamp, tag, match method and confidence). Data comes from local
Geofabrik ``.osm.pbf`` extracts kept outside the repository; this script never
queries Overpass, Nominatim or any paid API.

Subcommands (stdout is aggregate counts only; private files are 0600 in 0700
directories and hold names, phones and URLs, so keep them out of the repo):

* ``extract``         PBF extracts -> one private ``places.jsonl.gz``.
* ``dry-run``         READ-ONLY production read (``BEGIN READ ONLY`` plus
                      ``default_transaction_read_only=on``, asserted) of every
                      visible church in the top-20 metros; matches each one and
                      writes a private ``plan.jsonl`` plus an aggregate
                      Markdown report (match rate and per-field fill counts per
                      metro). Writes nothing to the database.
* ``select-review``   Stratified sample (metro x match method) of matches for
                      hand checking -> private ``review.jsonl``.
* ``review-report``   Precision of the hand-checked sample (Wilson 95% CI).
* ``websites-export`` OSM websites proposed for churches with none ->
                      ``sample.jsonl`` + ``candidates.jsonl`` (+ directory refs)
                      for ``scripts/website_discovery_sample.py evaluate``, the
                      existing identity checker. Only its ``match`` verdicts on
                      the same host are ever written.
* ``apply``           One metro at a time. Without ``--apply`` it is a
                      read-only diff against the current rows; with ``--apply``
                      it writes each still-empty field and its provenance row in
                      one statement, committing per batch. Prints the run id.
* ``revert``          Without ``--apply`` shows what a run wrote; with it,
                      clears every value the run wrote that is still unchanged,
                      and marks the run's provenance rows reverted.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
import random
import subprocess
import sys
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import urlparse

from backend.db.repository import VISIBLE
from backend.demand_priority import Metro, city_key_sql, load_metros, priority_json, state_key_sql
from backend.osm.fields import FIELDS, FIELD_COLUMNS, GATED_FIELDS, plan_fills
from backend.osm.match import DEFAULT_THRESHOLD, OsmIndex, anchor_node_id, element_name, match_church, \
    resolve_shared_elements

DEFAULT_PRIVATE_DIR = Path(os.environ.get("CHURCHMAP_PRIVATE_DIR",
                                          str(Path.home() / "churchmap-private"))) / "133"
DEFAULT_ENV_FILE = Path.home() / ".config" / "churchmap" / "prod.env"
DEFAULT_REVIEW_PER_STRATUM = 2
DEFAULT_SEED = 133
APPLY_BATCH = 200
REPORT_FIELDS = ("hours_or_service_times",) + FIELDS
TARGET_PRECISION = 0.95


class SafeError(Exception):
    """An error whose message never contains private values."""


# ---------------------------------------------------------------------------
# Private files
# ---------------------------------------------------------------------------


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def _write_private(path: Path, text: str, *, overwrite: bool = False) -> None:
    if path.exists() and not overwrite:
        raise SafeError(f"refusing to overwrite {path.name}; pass --overwrite")
    _private_dir(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(path, 0o600)


def _write_jsonl(path: Path, rows: Iterable[Mapping[str, Any]], *, overwrite: bool = False) -> None:
    _write_private(path, "".join(json.dumps(r, sort_keys=True, default=str) + "\n" for r in rows),
                   overwrite=overwrite)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _git_commit() -> str | None:
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True,
                              check=True, cwd=Path(__file__).resolve().parents[1]).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


# ---------------------------------------------------------------------------
# Database access
# ---------------------------------------------------------------------------


def resolve_dsn(args: argparse.Namespace) -> str:
    """DATABASE_URL from the environment, else from --env-file. Never printed."""
    dsn = os.environ.get("DATABASE_URL")
    env_file = getattr(args, "env_file", None)
    if not dsn and env_file and Path(env_file).exists():
        for line in Path(env_file).read_text(encoding="utf-8").splitlines():
            if line.startswith("DATABASE_URL="):
                dsn = line.split("=", 1)[1].strip().strip('"').strip("'")
    if not dsn:
        raise SafeError("DATABASE_URL is not set (environment or --env-file)")
    return dsn


def connect_read_only(dsn: str):
    """A connection whose transaction is READ ONLY, checked before any query.

    Pooled Supabase connections drop startup ``options``, so read-only is set on
    the transaction itself (``BEGIN READ ONLY`` via psycopg ``read_only``, plus
    ``SET LOCAL default_transaction_read_only = on``) and asserted."""
    import psycopg

    con = psycopg.connect(dsn, prepare_threshold=None)
    con.read_only = True
    con.execute("SET LOCAL default_transaction_read_only = on")
    ro = con.execute("SHOW transaction_read_only").fetchone()[0]
    dro = con.execute("SHOW default_transaction_read_only").fetchone()[0]
    if ro != "on" or dro != "on":
        con.close()
        raise SafeError("could not open a read-only transaction; refusing to read")
    return con


# Every visible church in a priority metro, with each fillable column's current
# value. to_jsonb(c) reads opening_hours / wheelchair as NULL where migration
# 0011 has not run yet, so the dry run works before the schema change.
METRO_CHURCHES_SQL = f"""
    WITH demand_metro AS (
        SELECT (m->>'state') AS state, (m->>'city') AS city_key, (m->>'rank')::int AS metro_rank
          FROM jsonb_array_elements(%s::jsonb) AS m
    )
    SELECT c.church_id, d.metro_rank, c.name, c.latitude, c.longitude, c.external_id,
           c.city, c.state, c.zip_code, c.address, c.denomination, c.service_times,
           c.phone, c.website, to_jsonb(c)->>'opening_hours' AS opening_hours,
           to_jsonb(c)->>'wheelchair' AS wheelchair
      FROM churches c
      JOIN demand_metro d
        ON {state_key_sql("c.state")} = d.state
       AND {city_key_sql("c.city")} = d.city_key
     WHERE {VISIBLE}
     ORDER BY d.metro_rank, c.church_id
"""

DIRECTORY_REFS_SQL = f"""
    SELECT church_id, name, city, state, address, website, phone
      FROM churches c
     WHERE {VISIBLE}
     ORDER BY church_id
"""


def fetch_metro_churches(con, metros: Sequence[Metro]) -> tuple[list[dict[str, Any]], str]:
    observed = con.execute("SELECT NOW()").fetchone()[0]
    cur = con.execute(METRO_CHURCHES_SQL, (priority_json(metros),))
    names = [d.name for d in cur.description]
    rows = [dict(zip(names, r)) for r in cur.fetchall()]
    return rows, observed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Plan and report
# ---------------------------------------------------------------------------


def build_plan(churches: Sequence[Mapping[str, Any]], index: OsmIndex, metros: Sequence[Metro],
               *, threshold: float = DEFAULT_THRESHOLD) -> list[dict[str, Any]]:
    """One private plan row per church: match result and proposed fills."""
    by_rank = {m.rank: m for m in metros}
    matches = [match_church(c, index, threshold=threshold) for c in churches]
    matches, _ = resolve_shared_elements(matches)
    plan = []
    for church, m in zip(churches, matches):
        metro = by_rank.get(church.get("metro_rank"))
        el = m.element
        row: dict[str, Any] = {
            "church_id": church["church_id"],
            "metro": metro.slug if metro else None,
            "metro_rank": church.get("metro_rank"),
            "status": m.status,
            "method": m.method,
            "confidence": round(m.confidence, 4),
            "name_sim": round(m.name_sim, 4),
            "distance_m": round(m.distance_m, 1) if m.distance_m is not None else None,
            "runner_up_confidence": (round(m.runner_up_confidence, 4)
                                     if m.runner_up_confidence is not None else None),
            "candidates": m.candidates,
            "anchor_in_extract": (anchor_node_id(church.get("external_id")) in index.nodes),
            "has_coordinates": church.get("latitude") is not None and church.get("longitude") is not None,
            "empty_fields": [f for f, col in FIELD_COLUMNS.items()
                             if church.get(col) is None or not str(church.get(col)).strip()],
            # Private: used by select-review and websites-export only.
            "church": {k: church.get(k) for k in ("name", "address", "city", "state", "zip_code",
                                                  "denomination", "phone")},
            "osm": None,
            "fills": [],
            "skipped": {},
            "generic_denomination_upgrade": False,
        }
        if el is not None:
            row["osm"] = {
                "osm_type": el["osm_type"], "osm_id": el["osm_id"], "version": el.get("version"),
                "timestamp": el.get("timestamp"), "extract": el.get("extract"),
                "extract_timestamp": el.get("extract_timestamp"), "name": element_name(el),
                "tags": el.get("tags") or {},
            }
        if m.matched and el is not None:
            planned = plan_fills(church, el)
            row["fills"] = planned["fills"]
            row["skipped"] = planned["skipped"]
            row["generic_denomination_upgrade"] = planned["generic_denomination_upgrade"]
        plan.append(row)
    return plan


def summarize(plan: Sequence[Mapping[str, Any]], metros: Sequence[Metro]) -> dict[str, Any]:
    """Aggregate counts per metro and overall (no names, ids, phones or URLs)."""
    def blank() -> dict[str, Any]:
        return {"churches": 0, "with_coordinates": 0, "status": Counter(), "method": Counter(),
                "anchor_in_extract": 0, "empty": Counter(), "fill": Counter(),
                "generic_denomination_upgrade": 0, "skipped": Counter()}

    per: dict[str, dict[str, Any]] = {m.slug: blank() for m in metros}
    total = blank()
    for row in plan:
        for agg in (per.setdefault(row["metro"] or "unknown", blank()), total):
            agg["churches"] += 1
            agg["with_coordinates"] += int(bool(row.get("has_coordinates")))
            agg["status"][row["status"]] += 1
            agg["anchor_in_extract"] += int(bool(row.get("anchor_in_extract")))
            if row["status"] == "matched":
                agg["method"][row["method"]] += 1
            empty = set(row.get("empty_fields") or [])
            for f in empty:
                agg["empty"][f] += 1
            if {"service_times", "opening_hours"} <= empty:
                agg["empty"]["hours_or_service_times"] += 1
            filled = {f["field"] for f in row.get("fills") or []}
            for f in filled:
                agg["fill"][f] += 1
            if filled & {"service_times", "opening_hours"}:
                agg["fill"]["hours_or_service_times"] += 1
            agg["generic_denomination_upgrade"] += int(bool(row.get("generic_denomination_upgrade")))
            for f, why in (row.get("skipped") or {}).items():
                if why != "already_set":
                    agg["skipped"][f"{f}:{why}"] += 1

    def finish(agg: dict[str, Any]) -> dict[str, Any]:
        n = agg["churches"]
        matched = agg["status"].get("matched", 0)
        return {
            "churches": n,
            "with_coordinates": agg["with_coordinates"],
            "matched": matched,
            "match_rate": (matched / n) if n else None,
            "status": dict(sorted(agg["status"].items())),
            "method": dict(sorted(agg["method"].items())),
            "anchor_in_extract": agg["anchor_in_extract"],
            "empty_today": {f: agg["empty"].get(f, 0) for f in REPORT_FIELDS},
            "fillable": {f: agg["fill"].get(f, 0) for f in REPORT_FIELDS},
            "generic_denomination_upgrade": agg["generic_denomination_upgrade"],
            "skipped_conflicts": dict(sorted(agg["skipped"].items())),
        }

    ordered = [(m.slug, m.name, m.rank) for m in sorted(metros, key=lambda m: m.rank)]
    return {
        "metros": [{"slug": s, "name": n, "rank": r, **finish(per[s])} for s, n, r in ordered],
        "total": finish(total),
    }


def _pct(x: float | None) -> str:
    return "–" if x is None else f"{100 * x:.1f}%"


def render_report(summary: Mapping[str, Any], meta: Mapping[str, Any]) -> str:
    lines = [
        "# OSM minimum profile — dry run (#133)",
        "",
        "Aggregate counts only. No production writes. Fields count only where the",
        "church's value is empty today; `website` counts are candidates that still",
        "need the identity checker before any write.",
        "",
        f"- Observed (UTC, production read-only): {meta.get('observed_at')}",
        f"- Code commit: {meta.get('commit')}",
        f"- OSM places file sha256: {meta.get('places_sha256')} ({meta.get('places')} places)",
        f"- Extract timestamps: {', '.join(meta.get('extract_timestamps') or []) or 'unknown'}",
        f"- Confidence threshold: {meta.get('threshold')}",
        "",
        "## Match rate by metro",
        "",
        "| # | Metro | Churches | Matched | Rate | Id-anchored | Spatial | Ambiguous | Below threshold | No candidate | Shared element |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    rows = list(summary["metros"]) + [{"rank": "", "name": "**All 20**", **summary["total"]}]
    for m in rows:
        st, me = m["status"], m["method"]
        lines.append(
            f"| {m['rank']} | {m['name']} | {m['churches']} | {m['matched']} | {_pct(m['match_rate'])} | "
            f"{me.get('id_anchor', 0)} | {me.get('spatial', 0)} | {st.get('ambiguous', 0)} | "
            f"{st.get('below_threshold', 0)} | {st.get('no_candidate', 0)} | {st.get('shared_element', 0)} |"
        )
    lines += [
        "",
        "## Fill counts by metro (fillable / empty today)",
        "",
        "| Metro | " + " | ".join(REPORT_FIELDS) + " | generic→specific denomination (not applied) |",
        "|---|" + "---|" * (len(REPORT_FIELDS) + 1),
    ]
    for m in rows:
        cells = [f"{m['fillable'][f]} / {m['empty_today'][f]}" for f in REPORT_FIELDS]
        lines.append(f"| {m['name']} | " + " | ".join(cells) + f" | {m['generic_denomination_upgrade']} |")
    conflicts = summary["total"]["skipped_conflicts"]
    lines += ["", "## Address fills withheld for a conflicting element address", ""]
    lines += [f"- {k}: {v}" for k, v in conflicts.items()] or ["- none"]
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Hand-check sample
# ---------------------------------------------------------------------------


def select_review(plan: Sequence[Mapping[str, Any]], *, per_stratum: int = DEFAULT_REVIEW_PER_STRATUM,
                  seed: int = DEFAULT_SEED, only_with_fills: bool = False) -> list[dict[str, Any]]:
    """Up to ``per_stratum`` matches per (metro, method), deterministically.
    ``only_with_fills`` samples only matches that would write a field: the rows
    a wrong match would actually damage."""
    strata: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for row in plan:
        if row["status"] == "matched" and (not only_with_fills or row.get("fills")):
            strata[(row["metro"] or "unknown", row["method"])].append(row)
    rng = random.Random(seed)
    out = []
    for key in sorted(strata):
        pool = sorted(strata[key], key=lambda r: int(r["church_id"]))
        for row in rng.sample(pool, min(per_stratum, len(pool))):
            osm = row.get("osm") or {}
            tags = osm.get("tags") or {}
            out.append({
                "church_id": row["church_id"], "metro": key[0], "method": key[1],
                "stratum_size": len(pool),
                "confidence": row["confidence"], "name_sim": row["name_sim"],
                "distance_m": row["distance_m"], "church": row.get("church"),
                "osm_name": osm.get("name"),
                "osm_url": f"https://www.openstreetmap.org/{osm.get('osm_type')}/{osm.get('osm_id')}",
                "osm_address": " ".join(str(tags.get(k) or "") for k in
                                        ("addr:housenumber", "addr:street", "addr:city",
                                         "addr:state", "addr:postcode")).strip(),
                "osm_denomination": tags.get("denomination"),
                "fills": [f["field"] for f in row.get("fills") or []],
                "verdict": None,          # true_positive | false_positive | uncertain
                "error_type": None,       # wrong_church | wrong_campus | duplicate_row | other
                "note": None,
            })
    return out


def wilson(successes: int, total: int, z: float = 1.959963984540054) -> tuple[float, float] | None:
    if total <= 0:
        return None
    p = successes / total
    denom = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denom
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def review_summary(reviews: Sequence[Mapping[str, Any]], plan: Sequence[Mapping[str, Any]] | None = None
                   ) -> dict[str, Any]:
    """Precision over reviewed matches; `uncertain` counts against precision.

    With the plan, also a method-weighted estimate: each method's precision
    weighted by its share of all matches, since the sample takes the same
    number from each (metro, method) stratum."""
    def block(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        verdicts = Counter(r.get("verdict") for r in rows)
        reviewed = sum(verdicts[v] for v in ("true_positive", "false_positive", "uncertain"))
        tp = verdicts["true_positive"]
        ci = wilson(tp, reviewed)
        return {"reviewed": reviewed, "true_positive": tp, "false_positive": verdicts["false_positive"],
                "uncertain": verdicts["uncertain"], "unreviewed": len(rows) - reviewed,
                "precision": (tp / reviewed) if reviewed else None,
                "wilson95": list(ci) if ci else None,
                "error_types": dict(Counter(r.get("error_type") for r in rows
                                            if r.get("verdict") == "false_positive"))}

    out = {"overall": block(reviews),
           "by_method": {m: block([r for r in reviews if r.get("method") == m])
                         for m in sorted({r.get("method") for r in reviews})}}
    if plan is not None:
        shares = Counter(r["method"] for r in plan if r["status"] == "matched")
        total = sum(shares.values())
        est = 0.0
        ok = total > 0
        for method, n in shares.items():
            p = (out["by_method"].get(method) or {}).get("precision")
            if p is None:
                ok = False
                break
            est += p * n / total
        out["method_weighted_precision"] = est if ok else None
        out["match_share"] = dict(shares)
    out["meets_target"] = bool(out["overall"]["precision"] is not None
                               and out["overall"]["precision"] >= TARGET_PRECISION
                               and out["overall"]["reviewed"] >= 50)
    return out


# ---------------------------------------------------------------------------
# Websites -> identity checker
# ---------------------------------------------------------------------------


def website_candidates(plan: Sequence[Mapping[str, Any]], metros: Sequence[Metro]
                       ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(sample rows, candidate rows) in scripts/website_discovery_sample.py format."""
    pool = Counter(r["metro"] for r in plan)
    sample, candidates = [], []
    for row in plan:
        url = next((f["value"] for f in row.get("fills") or [] if f["field"] == "website"), None)
        if not url:
            continue
        church = row.get("church") or {}
        sample.append({
            "church_id": row["church_id"], "name": church.get("name") or "",
            "street": church.get("address"), "city": church.get("city") or "",
            "state": church.get("state") or "", "metro": row["metro"],
            "denomination": church.get("denomination"), "phone": church.get("phone"),
            "metro_pool_size": pool[row["metro"]],
        })
        candidates.append({
            "church_id": row["church_id"], "queries_run": [], "candidate_urls": [url],
            "agent_note": f"osm {row['osm']['osm_type']}/{row['osm']['osm_id']} website tag (#133)",
            "minutes_spent": 0, "cost_estimate": 0,
        })
    return sample, candidates


def _host(url: str) -> str:
    host = (urlparse(url or "").hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def confirmed_websites(results: Sequence[Mapping[str, Any]], plan: Sequence[Mapping[str, Any]]
                       ) -> tuple[set[int], Counter]:
    """Church ids whose OSM website the identity checker matched on the same host."""
    proposed = {int(r["church_id"]): next(f["value"] for f in r["fills"] if f["field"] == "website")
                for r in plan if any(f["field"] == "website" for f in r.get("fills") or [])}
    ok: set[int] = set()
    counts: Counter = Counter()
    for res in results:
        cid = int(res["church_id"])
        if cid not in proposed:
            continue
        verdict = str(res.get("checker_verdict") or "unknown")
        if verdict == "match" and _host(res.get("selected_url") or "") == _host(proposed[cid]):
            ok.add(cid)
            counts["match"] += 1
        elif verdict == "match":
            counts["match_other_host"] += 1
        else:
            counts[verdict.split(":")[0]] += 1
    counts["not_checked"] = len(set(proposed) - {int(r["church_id"]) for r in results})
    return ok, counts


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------


def fills_for_apply(plan: Sequence[Mapping[str, Any]], metro: str, *, min_confidence: float,
                    websites_ok: set[int]) -> tuple[list[dict[str, Any]], Counter]:
    """Flattened provenance-ready fills for one metro, website gated."""
    out: list[dict[str, Any]] = []
    withheld: Counter = Counter()
    for row in plan:
        if row["metro"] != metro or row["status"] != "matched":
            continue
        if row["confidence"] < min_confidence:
            withheld["below_min_confidence"] += len(row.get("fills") or [])
            continue
        osm = row["osm"]
        for f in row.get("fills") or []:
            if f["field"] in GATED_FIELDS and int(row["church_id"]) not in websites_ok:
                withheld[f"{f['field']}:identity_unconfirmed"] += 1
                continue
            out.append({
                "church_id": int(row["church_id"]), "field": f["field"], "value": f["value"],
                "osm_tag": f["tag"], "osm_type": osm["osm_type"], "osm_id": osm["osm_id"],
                "osm_version": osm.get("version"), "osm_timestamp": osm.get("timestamp"),
                "extract_timestamp": osm.get("extract_timestamp"),
                "match_method": row["method"], "match_confidence": row["confidence"],
            })
    return out, withheld


def diff_against_current(fills: Sequence[Mapping[str, Any]], current: Mapping[int, Mapping[str, Any]]
                         ) -> Counter:
    counts: Counter = Counter()
    for f in fills:
        value = (current.get(f["church_id"]) or {}).get(FIELD_COLUMNS[f["field"]])
        state = "would_write" if value is None or not str(value).strip() else "now_set_skip"
        if f["church_id"] not in current:
            state = "church_missing_skip"
        counts[f"{f['field']}:{state}"] += 1
    return counts


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _load_index(path: Path) -> tuple[OsmIndex, list[str]]:
    from backend.osm.extract import read_places

    places = list(read_places(path))
    stamps = sorted({p.get("extract_timestamp") or "unknown" for p in places})
    return OsmIndex(places), stamps


def cmd_extract(args: argparse.Namespace) -> int:
    from backend.osm.extract import write_places

    pbfs = sorted(Path(args.pbf_dir).glob("*.osm.pbf"))
    if args.states:
        wanted = {s.strip().lower() for s in args.states.split(",")}
        pbfs = [p for p in pbfs if p.name.replace("-latest.osm.pbf", "") in wanted]
    if not pbfs:
        raise SafeError("no .osm.pbf extracts found")
    if args.out.exists() and not args.overwrite:
        raise SafeError("refusing to overwrite places file; pass --overwrite")
    _private_dir(args.out.parent)
    counts = write_places(pbfs, args.out)
    os.chmod(args.out, 0o600)
    print(json.dumps({"extracts": len(pbfs), **counts, "sha256": _sha256(args.out)}, sort_keys=True))
    return 0


def cmd_dry_run(args: argparse.Namespace) -> int:
    metros = load_metros()
    index, stamps = _load_index(args.places)
    con = connect_read_only(resolve_dsn(args))
    try:
        churches, observed = fetch_metro_churches(con, metros)
    finally:
        con.rollback()
        con.close()
    plan = build_plan(churches, index, metros, threshold=args.threshold)
    summary = summarize(plan, metros)
    meta = {"observed_at": observed, "commit": _git_commit(), "places": index.size,
            "places_sha256": _sha256(args.places), "extract_timestamps": stamps,
            "threshold": args.threshold}
    out = Path(args.out_dir)
    _write_jsonl(out / "plan.jsonl", plan, overwrite=args.overwrite)
    _write_private(out / "dry_run_meta.json", json.dumps({**meta, "summary": summary}, indent=2,
                                                          sort_keys=True, default=str) + "\n",
                   overwrite=args.overwrite)
    report = render_report(summary, meta)
    if args.report:
        Path(args.report).write_text(report, encoding="utf-8")
    t = summary["total"]
    print(json.dumps({"observed_at": observed, "churches": t["churches"], "matched": t["matched"],
                      "match_rate": round(t["match_rate"] or 0, 4), "method": t["method"],
                      "status": t["status"], "fillable": t["fillable"]}, sort_keys=True))
    return 0


def cmd_select_review(args: argparse.Namespace) -> int:
    plan = _read_jsonl(args.plan)
    rows = select_review(plan, per_stratum=args.per_stratum, seed=args.seed,
                         only_with_fills=args.only_with_fills)
    _write_jsonl(args.output, rows, overwrite=args.overwrite)
    print(json.dumps({"selected": len(rows), "by_method": dict(Counter(r["method"] for r in rows)),
                      "metros": len({r["metro"] for r in rows})}, sort_keys=True))
    return 0


def cmd_review_report(args: argparse.Namespace) -> int:
    reviews = _read_jsonl(args.review)
    plan = _read_jsonl(args.plan) if args.plan else None
    print(json.dumps(review_summary(reviews, plan), indent=2, sort_keys=True))
    return 0


def cmd_websites_export(args: argparse.Namespace) -> int:
    metros = load_metros()
    plan = _read_jsonl(args.plan)
    sample, candidates = website_candidates(plan, metros)
    out = Path(args.out_dir)
    _write_jsonl(out / "sample.jsonl", sample, overwrite=args.overwrite)
    _write_jsonl(out / "candidates.jsonl", candidates, overwrite=args.overwrite)
    refs = 0
    if not args.skip_directory_refs:
        con = connect_read_only(resolve_dsn(args))
        try:
            rows = con.execute(DIRECTORY_REFS_SQL).fetchall()
        finally:
            con.rollback()
            con.close()
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["church_id", "name", "city", "state", "street_address", "website", "phone"])
        for r in rows:
            writer.writerow([str(r[0])] + [v or "" for v in r[1:]])
        _write_private(out / "directory_refs.csv", buf.getvalue(), overwrite=args.overwrite)
        refs = len(rows)
    print(json.dumps({"website_candidates": len(sample), "directory_refs": refs,
                      "by_metro": dict(sorted(Counter(s["metro"] for s in sample).items()))},
                     sort_keys=True))
    return 0


def cmd_website_counts(args: argparse.Namespace) -> int:
    plan = _read_jsonl(args.plan)
    results = _read_jsonl(args.results)
    ok, counts = confirmed_websites(results, plan)
    print(json.dumps({"confirmed_same_host": len(ok), "verdicts": dict(sorted(counts.items()))},
                     sort_keys=True))
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    from backend.db.osm_fill import OsmFillRepository

    metros = {m.slug for m in load_metros()}
    if args.metro not in metros:
        raise SafeError("--metro must be one of the top-20 metro slugs")
    plan = _read_jsonl(args.plan)
    websites_ok: set[int] = set()
    if args.website_results:
        websites_ok, _ = confirmed_websites(_read_jsonl(args.website_results), plan)
    fills, withheld = fills_for_apply(plan, args.metro, min_confidence=args.min_confidence,
                                      websites_ok=websites_ok)
    dsn = resolve_dsn(args)
    if not args.apply:
        con = connect_read_only(dsn)
        try:
            current = OsmFillRepository(con).current_values(sorted({f["church_id"] for f in fills}))
        finally:
            con.rollback()
            con.close()
        diff = diff_against_current(fills, current)
        print(json.dumps({"mode": "dry-run", "metro": args.metro, "fills": len(fills),
                          "diff": dict(sorted(diff.items())), "withheld": dict(sorted(withheld.items()))},
                         sort_keys=True))
        return 0

    import psycopg

    run_id = args.run_id or f"osm-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{args.metro}"
    written: Counter = Counter()
    skipped: Counter = Counter()
    by_church: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for f in fills:
        by_church[f["church_id"]].append(f)
    church_ids = sorted(by_church)
    # Batches commit as they go: if the run stops part-way, this id still
    # reverts what it wrote (osm_fills carries it on every row).
    print(json.dumps({"run_id": run_id, "status": "starting"}), file=sys.stderr)
    with psycopg.connect(dsn, prepare_threshold=None) as con:
        repo = OsmFillRepository(con)
        for start in range(0, len(church_ids), APPLY_BATCH):
            with con.transaction():
                for cid in church_ids[start:start + APPLY_BATCH]:
                    for f in by_church[cid]:
                        (written if repo.apply_fill(run_id, f) else skipped)[f["field"]] += 1
    manifest = {"run_id": run_id, "metro": args.metro, "applied_at": _utc_now(), "commit": _git_commit(),
                "plan_sha256": _sha256(args.plan), "written": dict(written), "skipped": dict(skipped),
                "withheld": dict(withheld)}
    _write_private(Path(args.out_dir) / f"{run_id}.json", json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"mode": "apply", **{k: manifest[k] for k in ("run_id", "metro", "written",
                                                                   "skipped", "withheld")}},
                     sort_keys=True))
    return 0


def cmd_revert(args: argparse.Namespace) -> int:
    from backend.db.osm_fill import OsmFillRepository

    dsn = resolve_dsn(args)
    if not args.apply:
        con = connect_read_only(dsn)
        try:
            summary = OsmFillRepository(con).run_summary(args.run_id)
        finally:
            con.rollback()
            con.close()
        print(json.dumps({"mode": "dry-run", "run_id": args.run_id, "fields": summary}, sort_keys=True))
        return 0

    import psycopg

    with psycopg.connect(dsn, prepare_threshold=None) as con:
        with con.transaction():
            result = OsmFillRepository(con).revert_run(args.run_id)
    print(json.dumps({"mode": "revert", "run_id": args.run_id, "fields": result}, sort_keys=True))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    def db_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--env-file", type=Path, default=DEFAULT_ENV_FILE,
                       help="File holding DATABASE_URL= (used when the environment has none)")

    p = sub.add_parser("extract", help="PBF extracts -> private places.jsonl.gz")
    p.add_argument("--pbf-dir", type=Path, required=True)
    p.add_argument("--states", default=None, help="Comma-separated Geofabrik state names (default: all)")
    p.add_argument("--out", type=Path, default=DEFAULT_PRIVATE_DIR / "places.jsonl.gz")
    p.add_argument("--overwrite", action="store_true")
    p.set_defaults(func=cmd_extract)

    p = sub.add_parser("dry-run", help="Read-only match + fill report for the top-20 metros")
    p.add_argument("--places", type=Path, default=DEFAULT_PRIVATE_DIR / "places.jsonl.gz")
    p.add_argument("--out-dir", type=Path, default=DEFAULT_PRIVATE_DIR)
    p.add_argument("--report", type=Path, default=None, help="Aggregate Markdown report path")
    p.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    p.add_argument("--overwrite", action="store_true")
    db_args(p)
    p.set_defaults(func=cmd_dry_run)

    p = sub.add_parser("select-review", help="Stratified match sample for hand checking")
    p.add_argument("--plan", type=Path, default=DEFAULT_PRIVATE_DIR / "plan.jsonl")
    p.add_argument("--output", type=Path, default=DEFAULT_PRIVATE_DIR / "review.jsonl")
    p.add_argument("--per-stratum", type=int, default=DEFAULT_REVIEW_PER_STRATUM)
    p.add_argument("--only-with-fills", action="store_true",
                   help="Sample only matches that would write at least one field")
    p.add_argument("--seed", type=int, default=DEFAULT_SEED)
    p.add_argument("--overwrite", action="store_true")
    p.set_defaults(func=cmd_select_review)

    p = sub.add_parser("review-report", help="Precision of the hand-checked sample")
    p.add_argument("--review", type=Path, default=DEFAULT_PRIVATE_DIR / "review.jsonl")
    p.add_argument("--plan", type=Path, default=None)
    p.set_defaults(func=cmd_review_report)

    p = sub.add_parser("websites-export", help="OSM websites -> identity checker inputs")
    p.add_argument("--plan", type=Path, default=DEFAULT_PRIVATE_DIR / "plan.jsonl")
    p.add_argument("--out-dir", type=Path, default=DEFAULT_PRIVATE_DIR / "websites")
    p.add_argument("--skip-directory-refs", action="store_true")
    p.add_argument("--overwrite", action="store_true")
    db_args(p)
    p.set_defaults(func=cmd_websites_export)

    p = sub.add_parser("website-counts", help="Identity-checker verdict counts for OSM websites")
    p.add_argument("--plan", type=Path, default=DEFAULT_PRIVATE_DIR / "plan.jsonl")
    p.add_argument("--results", type=Path, required=True)
    p.set_defaults(func=cmd_website_counts)

    p = sub.add_parser("apply", help="Fill empty fields for one metro (dry run unless --apply)")
    p.add_argument("--plan", type=Path, default=DEFAULT_PRIVATE_DIR / "plan.jsonl")
    p.add_argument("--metro", required=True)
    p.add_argument("--min-confidence", type=float, default=DEFAULT_THRESHOLD)
    p.add_argument("--website-results", type=Path, default=None,
                   help="website_discovery_sample.py evaluate results; without it no website is written")
    p.add_argument("--run-id", default=None)
    p.add_argument("--out-dir", type=Path, default=DEFAULT_PRIVATE_DIR / "runs")
    p.add_argument("--apply", action="store_true", help="Write to the database (owner approval required)")
    db_args(p)
    p.set_defaults(func=cmd_apply)

    p = sub.add_parser("revert", help="Undo one run (dry run unless --apply)")
    p.add_argument("--run-id", required=True)
    p.add_argument("--apply", action="store_true")
    db_args(p)
    p.set_defaults(func=cmd_revert)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except SafeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - never echo rows, values or the DSN
        import psycopg

        if isinstance(exc, psycopg.Error):
            print(f"Error: database error ({type(exc).__name__}); details withheld", file=sys.stderr)
            return 1
        raise


if __name__ == "__main__":
    raise SystemExit(main())
