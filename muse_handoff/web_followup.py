"""Web-only follow-up queue: near-ready churches first, then old-proof rechecks.

The follow-up mode of ``build_bulk_queue.py`` reads the current dbt readiness
snapshot from the Mac analytics Postgres (or a private CSV export), pairs it
with the current seed rows, status registry, open packages and latest returns,
and builds normal Muse packages with the existing package formats.

Selection rules:
  * Never queue a subject already in an unfinished package.
  * Never queue a subject Muse answered in the last ``recent_days`` (30 by
    default) unless the latest answer could not check it: any latest source
    re-check verdict in ``fetch_failed``/``robots_blocked``/``unsupported``/
    ``unsafe_url``, or latest notes reporting an open/fetch/robots/rate-limit
    failure.
  * Priority order: active rows that could become visit ready or map ready
    (including known-website missing/stale service times, address or language,
    and active records with no known website); unresolved congregations close
    to the call-first group; held rows a second check could release; sources
    older than allowed; old-proof rechecks; and other recent could-not-check
    retries. A recent answer that is only an unresolved/no-result search is
    skipped unless a new lead (a website verified after the last answer), a
    hold, or an old source justifies a second check. Facebook-only leads and
    out-of-scope/closed/duplicate records are skipped. No private row is
    written to stdout or the public repo.

The package builders are the existing ``new-verify`` and
``new-service-fixes`` commands plus the repository's worship/recheck layouts.
"""
from __future__ import annotations

import collections
import csv
import json
import math
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

CN_VERDICTS = {"fetch_failed", "robots_blocked", "unsupported", "unsafe_url"}
ANSWER_FAILURE_RE = re.compile(
    r"(could not (?:check|be checked|open|fetch|read|load|resolve)|"
    r"couldn't (?:check|open|fetch|read)|unable to (?:check|open|fetch|read)|"
    r"(?:page |site |homepage |own site )?(?:fetch|open) failed|page fetch failed|"
    r"timed out|timeout|rate[- ]?limit\w*|"
    r"blocked by (?:firewall|robot|unauthorized)|firewall|robot[- ]challenge|"
    r"robots(?:\.txt)? (?:disallows|blocks|forbids|unreadable|bars named)|"
    r"(?:returned|HTTP) (?:403|429)|(?:403|429) (?:on|when)|"
    r"cannot be opened|not opened|not fetched)", re.I)

WEB_ONLY = """

## Web-only package — no Facebook needed

No Facebook needed. Do not open Facebook in this package. If a row's only remaining lead is a Facebook Page, leave `status = unresolved` and write `facebook lead` in `notes`; do not open the Page in this pass.

The normal output files, validation command and delivery rules above still apply.
"""

MISSING_FACTS_TASK = """# {wp_id} — fill missing visit facts: {title}

**Rules:** `reference/BRIEF_v3.md` (v3.8) applies in full. How to pick up and deliver: `README_FOR_MUSE.md`.

## Why these rows

These {n} active congregations are missing one or more visit facts or a dated status proof: phone, children's program, service languages, worship location, address, or active proof. `activity_check` lists what is missing for each row (for example `missing visit facts: phone; service_languages`); it is not a failed status quote.

## What

For each row, use the church's own site or its denomination's site (section A search) and fill what is missing:

1. **Missing facts (A5):** fill the facts listed in `activity_check` — street/worship address (`street_address`, `address_is_worship_location`), office phone, weekend service times and languages, children's program — each with its own source URL, source type and verbatim excerpt. If `active_proof` is listed, re-cite a dated own-site or denomination source within 12 months. If a fact is not stated on a source you can open, leave it blank and say what you checked in `notes`.
2. **Keep what was right:** the input shows our current values without excerpts. Keep and re-cite every fact you keep; blank a fact only if its source no longer states it and say so in `notes`.
3. **Status:** keep `status = active` with a dated source within 12 months; if no dated proof remains, set `status = unresolved` with the A4 `activity checked:` line in `notes`.

## Input

| File | Rows | sha256 |
|---|---:|---|
| `outbox/{wp_id}/recheck_input.csv` | {n} | `{sha}` |

## Output (in `returns/{wp_id}/`)

| File | Contents |
|---|---|
| `new_candidates.csv` | `new_candidates_TEMPLATE_v3.csv` columns; **exactly one row per input `candidate_ref`, with the `candidate_ref` unchanged**; `task = {task}`; no other rows |
| `run_log.md` | D9 manifest; counts (facts added by group, still unknown); blocked sites; hard rows |
| `DONE.md` | written last; see `README_FOR_MUSE.md` |

## Check before delivering

```bash
python3 reference/validate_returns.py ALL - returns/{wp_id}/new_candidates.csv
```

Zero `ERROR` lines is required. We also check that every input `candidate_ref` has exactly one row and that there are no others.
"""

CALL_FIRST_TASK = """# {wp_id} — fill call-first visit facts: {title}

**Rules:** `reference/BRIEF_v3.md` (v3.8) applies in full. How to pick up and deliver: `README_FOR_MUSE.md`.

## Why these rows

These {n} congregations are `unresolved` (no dated proof of activity in the last 12 months) and close to the **Call or check the website before visiting** group. Our map needs their own-site street address where Sunday worship happens, their own-site service times and languages, and a working contact (verified website or own-site phone). `activity_check` lists the missing facts for each row; it is not a failed status quote.

## What

For each row, use the church's own site or its denomination's site (section A search):

1. **Missing own-site facts:** fill the facts listed in `activity_check` — street/worship address, weekend service times and languages, office phone or verified website. Each fact needs its own source URL, source type and verbatim excerpt; prefer the church's own site (`own_site`).
2. **Status:** keep `status = unresolved` unless a dated own-site or denomination source within 12 months proves current activity; if dated activity is found, set `status = active` with that source and excerpt. If no dated proof remains, keep unresolved with the A4 `activity checked:` line in `notes`.
3. **Keep what was right:** the input shows our current values without excerpts. Keep and re-cite every fact you keep; blank a fact only if its source no longer states it and say so in `notes`.

## Input

| File | Rows | sha256 |
|---|---:|---|
| `outbox/{wp_id}/recheck_input.csv` | {n} | `{sha}` |

## Output (in `returns/{wp_id}/`)

| File | Contents |
|---|---|
| `new_candidates.csv` | `new_candidates_TEMPLATE_v3.csv` columns; **exactly one row per input `candidate_ref`, with the `candidate_ref` unchanged**; `task = {task}`; no other rows |
| `run_log.md` | D9 manifest; counts (facts added by group, still unknown); blocked sites; hard rows |
| `DONE.md` | written last; see `README_FOR_MUSE.md` |

## Check before delivering

```bash
python3 reference/validate_returns.py ALL - returns/{wp_id}/new_candidates.csv
```

Zero `ERROR` lines is required. We also check that every input `candidate_ref` has exactly one row and that there are no others.
"""

REFRESH_TASK = """# {wp_id} — refresh old proof: {title}

**Rules:** `reference/BRIEF_v3.md` (v3.8) applies in full. How to pick up and deliver: `README_FOR_MUSE.md`.

## Why these rows

These {n} active congregations were verified more than 30 days ago, so their dated proof is due for a refresh. `activity_check` is `old_proof` for these rows; it is not a failed status quote. Re-check each congregation with the full section A search and cite fresh sources.

## What

1. **Status (A1–A4):** find a dated own-site, denomination or Facebook-free source within 12 months and keep `status = active`; if no dated proof remains, set `status = unresolved` with the A4 `activity checked:` line in `notes`.
2. **Facts (A5):** keep and re-cite the current facts you can confirm; fill missing visit facts; blank a fact only if its source no longer states it and say so in `notes`.
3. **Identity:** correct the record if the congregation has moved, renamed, closed or merged, with a source and excerpt.

## Input

| File | Rows | sha256 |
|---|---:|---|
| `outbox/{wp_id}/recheck_input.csv` | {n} | `{sha}` |

## Output (in `returns/{wp_id}/`)

| File | Contents |
|---|---|
| `new_candidates.csv` | `new_candidates_TEMPLATE_v3.csv` columns; **exactly one row per input `candidate_ref`, with the `candidate_ref` unchanged**; `task = {task}`; no other rows |
| `run_log.md` | D9 manifest; counts (status kept/refreshed, facts refreshed); blocked sites; hard rows |
| `DONE.md` | written last; see `README_FOR_MUSE.md` |

## Check before delivering

```bash
python3 reference/validate_returns.py ALL - returns/{wp_id}/new_candidates.csv
```

Zero `ERROR` lines is required. We also check that every input `candidate_ref` has exactly one row and that there are no others.
"""

FOLLOWUP_READINESS_SQL = """
SELECT 'church' AS subject_type,
       l.church_id::text AS subject_id,
       coalesce(l.is_in_scope, false) AS in_scope,
       coalesce(l.visit_ready, false) AS ready,
       coalesce(l.verified_active, false) AS verified_active,
       coalesce(l.muse_status, '') AS muse_status,
       coalesce(l.address_displayable, false) AS address_displayable,
       coalesce(l.address_is_worship_location, '') AS address_is_worship_location,
       coalesce(l.address_source_type, '') AS address_source_type,
       coalesce(l.service_displayable, false) AS service_displayable,
       coalesce(l.service_source_type, '') AS service_source_type,
       coalesce(l.website_verified, false) AS website_verified,
       coalesce(l.phone_displayable, false) AS phone_displayable,
       coalesce(l.phone_source_type, '') AS phone_source_type,
       coalesce(l.fb_page_linkable, false) AS fb_page_linkable,
       coalesce(l.fb_page_fresh, false) AS fb_page_fresh,
       coalesce(l.coords_ok, false) AS coords_ok,
       ((coalesce(l.pin_check, 'unknown') <> 'off' OR coalesce(l.proposed_pin_usable, false))
        AND coalesce(l.proposed_pin_moves_m, 0) <= 1000) AS pin_ok,
       (h.church_id IS NOT NULL) AS reviewed_hold,
       false AS is_new_congregation,
       false AS duplicate_or_match,
       coalesce(m.call_first_note_blocked, false) AS call_first_note_blocked,
       coalesce(m.call_first_pre2023_stale, false) AS call_first_pre2023_stale,
       coalesce(m.call_first_live_verified, false) AS call_first_live_verified,
       m.call_first_live_checked_at
FROM analytics.int_location_readiness l
LEFT JOIN analytics.stg_muse_results m USING (church_id)
LEFT JOIN analytics.stg_reviewed_holds h USING (church_id)
UNION ALL
SELECT 'candidate' AS subject_type,
       c.candidate_id::text AS subject_id,
       (coalesce(ds.scope_status, 'in_scope') IN ('in_scope', 'in_scope_labeled')) AS in_scope,
       coalesce(c.map_ready, false) AS ready,
       coalesce(c.verified_active, false) AS verified_active,
       coalesce(c.muse_status, '') AS muse_status,
       coalesce(c.address_displayable, false) AS address_displayable,
       coalesce(c.address_is_worship_location, '') AS address_is_worship_location,
       coalesce(c.address_source_type, '') AS address_source_type,
       coalesce(c.service_displayable, false) AS service_displayable,
       coalesce(c.service_source_type, '') AS service_source_type,
       coalesce(c.website_verified, false) AS website_verified,
       coalesce(c.phone_displayable, false) AS phone_displayable,
       coalesce(c.phone_source_type, '') AS phone_source_type,
       coalesce(c.fb_page_linkable, false) AS fb_page_linkable,
       coalesce(c.fb_page_fresh, false) AS fb_page_fresh,
       true AS coords_ok,
       coalesce(c.pin_usable, false) AS pin_ok,
       false AS reviewed_hold,
       coalesce(c.is_new_congregation, false) AS is_new_congregation,
       (c.duplicate_of_church_id IS NOT NULL OR c.possible_match_church_id IS NOT NULL
        OR c.possible_match_candidate_id IS NOT NULL
        OR c.possible_match_published_candidate_id IS NOT NULL) AS duplicate_or_match,
       coalesce(c.call_first_note_blocked, false) AS call_first_note_blocked,
       coalesce(c.call_first_pre2023_stale, false) AS call_first_pre2023_stale,
       coalesce(c.call_first_live_verified, false) AS call_first_live_verified,
       c.call_first_live_checked_at
FROM analytics.int_candidate_readiness c
LEFT JOIN analytics_seeds.denomination_scope ds
  ON ds.denomination_key = lower(coalesce(c.denomination_stated, ''))
"""

BOOL_KEYS = {
    "in_scope", "ready", "verified_active", "address_displayable",
    "service_displayable", "website_verified", "phone_displayable",
    "fb_page_linkable", "fb_page_fresh", "coords_ok", "pin_ok",
    "reviewed_hold", "is_new_congregation", "duplicate_or_match",
    "call_first_note_blocked", "call_first_pre2023_stale",
    "call_first_live_verified",
}


def _truth(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("t", "true", "1", "yes")


def normalize_readiness(row: dict) -> dict:
    out = {k: row.get(k, "") for k in (
        "subject_type", "subject_id", "muse_status", "address_is_worship_location",
        "address_source_type", "service_source_type", "phone_source_type",
        "call_first_live_checked_at")}
    out["subject_type"] = str(out["subject_type"] or "").strip().lower()
    out["subject_id"] = str(out["subject_id"] or "").strip()
    for key in BOOL_KEYS:
        out[key] = _truth(row.get(key))
    return out


def load_readiness_csv(path) -> list[dict]:
    rows = []
    with Path(path).open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            rows.append(normalize_readiness(row))
    return rows


def query_readiness(env=None) -> list[dict]:
    """Read the current dbt readiness tables read-only from the Mac analytics DB."""
    import psycopg  # noqa: PLC0415

    env = env if env is not None else os.environ
    url = (env.get("ANALYTICS_DATABASE_URL") or "").strip()
    if url:
        kwargs = {"conninfo": url}
    else:
        host = (env.get("CHURCHMAP_PG_SOCKET") or env.get("ANALYTICS_PGHOST")
                or "127.0.0.1")
        kwargs = {
            "host": host,
            "port": int(env.get("ANALYTICS_PGPORT") or 5433),
            "user": env.get("ANALYTICS_PGUSER") or "analytics",
            "dbname": env.get("ANALYTICS_PGDATABASE") or "churchmap_analytics",
        }
    with psycopg.connect(**kwargs) as con:
        con.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
        cur = con.execute(FOLLOWUP_READINESS_SQL)
        cols = [d.name for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    return [normalize_readiness(r) for r in rows]


def load_notes(seeds: Path, returns_dirs: list[Path] | None = None) -> dict[tuple[str, str], str]:
    """Latest return notes keyed by (subject_type, subject_id), from source_file."""
    roots = returns_dirs if returns_dirs is not None else [
        Path(__file__).resolve().parent / "returns",
        (Path(os.environ["CHURCHMAP_DRIVE"]) / "returns")
        if os.environ.get("CHURCHMAP_DRIVE") else None,
    ]
    needed: dict[str, dict[str, set[str]]] = collections.defaultdict(lambda: {"church": set(), "candidate": set()})
    for kind, filename, idcol in (
            ("church", "muse_results.csv", "church_id"),
            ("candidate", "muse_candidates.csv", "candidate_id")):
        for row in _read_csv(Path(seeds) / filename):
            source = (row.get("source_file") or "").strip()
            sid = (row.get(idcol) or "").strip()
            if source and sid:
                needed[source][kind].add(sid)
    notes: dict[tuple[str, str], str] = {}
    for source, by_kind in sorted(needed.items()):
        for root in roots:
            if root is None:
                continue
            path = Path(root) / source
            if not path.exists():
                continue
            try:
                rows = _read_csv(path)
            except (OSError, UnicodeDecodeError):
                continue
            if not rows:
                continue
            if "church_id" in rows[0]:
                kind, idcol = "church", "church_id"
            elif "candidate_ref" in rows[0]:
                kind, idcol = "candidate", "candidate_ref"
            else:
                kind, idcol = "candidate", "candidate_id"
            want = by_kind.get(kind, set())
            for row in rows:
                sid = (row.get(idcol) or "").strip()
                if sid in want:
                    notes[(kind, sid)] = row.get("notes") or ""
            break
    return notes


def _read_csv(path) -> list[dict]:
    path = Path(path)
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as f:
        return [{str(k): ("" if v is None else v) for k, v in row.items() if k}
                for row in csv.DictReader(f)]


def answer_date(seed_row: dict, status: dict[str, dict]) -> str:
    """The date Muse delivered the package that last answered this subject, or ''."""
    lp = (seed_row.get("last_pass") or "").strip()
    if lp.startswith("WP"):
        row = status.get(f"WP-{lp[2:]}")
        if row:
            return (row.get("delivered_at") or row.get("ingested_at") or "")[:10]
    return ""


def _is_facebook_url(url: str, q) -> bool:
    return bool(q.is_facebook(url or ""))


def _contact(rd: dict) -> bool:
    return bool(rd["website_verified"] or (rd["fb_page_linkable"] and rd["fb_page_fresh"])
                or rd["phone_displayable"])


def _visit_gaps(rd: dict) -> list[str]:
    gaps = []
    if not rd["verified_active"]:
        gaps.append("active_proof")
    if not rd["address_displayable"]:
        gaps.append("address")
    elif (rd.get("address_is_worship_location") or "") != "yes":
        gaps.append("worship")
    if not _contact(rd):
        gaps.append("contact")
    return gaps


def _close_to_visit_ready(rd: dict) -> list[str] | None:
    if rd["ready"] or rd["muse_status"] != "active":
        return None
    gaps = _visit_gaps(rd)
    if not gaps or len(gaps) > 2:
        return None
    pin_bad = not rd["pin_ok"] or (rd["subject_type"] == "church" and not rd["coords_ok"])
    if pin_bad and "address" not in gaps:
        return None
    return gaps


def _call_first_gaps(rd: dict) -> list[str] | None:
    if rd["ready"] or rd["muse_status"] != "unresolved":
        return None
    if rd["call_first_note_blocked"] or rd["call_first_pre2023_stale"]:
        return None
    if rd["subject_type"] == "church" and not rd["coords_ok"]:
        return None
    gaps = set()
    address_ok = (rd["address_source_type"] == "own_site" and rd["address_displayable"])
    if not address_ok:
        gaps.add("address")
    elif (rd.get("address_is_worship_location") or "") != "yes":
        gaps.add("worship")
    if not (rd["service_source_type"] == "own_site" and rd["service_displayable"]):
        gaps.add("service")
    if not (rd["website_verified"]
            or (rd["phone_displayable"] and rd["phone_source_type"] == "own_site")):
        gaps.add("contact")
    if not gaps or len(gaps) > 2:
        return None
    if "address" in gaps and "service" in gaps:
        return None
    if not rd["pin_ok"] and "address" not in gaps:
        return None
    return sorted(gaps)


def _old_proof(checks: dict[str, dict], cutoff: str) -> bool:
    for row in checks.values():
        stamp = (row.get("checked_at") or "")[:10]
        if stamp and stamp < cutoff:
            return True
    return False


def _why_visit(gaps: list[str]) -> str:
    labels = {
        "active_proof": "dated proof of current activity",
        "address": "street/worship address",
        "worship": "whether the street address is where Sunday worship happens",
        "contact": "website or phone contact",
    }
    return ("Active record; still missing: " + ", ".join(labels.get(g, g) for g in gaps)
            + ". Confirm identity/status with a dated source and fill the missing visit-ready facts "
              "from the church's own site or its denomination's page.")


def _why_call_first(gaps: list[str]) -> str:
    labels = {
        "address": "own-site street address where Sunday worship happens",
        "worship": "confirmation that the street address is where Sunday worship happens",
        "service": "own-site weekend service times and languages",
        "contact": "verified website or own-site phone",
    }
    return ("Unresolved (no dated proof of activity); close to the Call or check the website before visiting group. "
            "Still missing: " + ", ".join(labels.get(g, g) for g in gaps)
            + ". Fill the missing own-site visit facts and keep unresolved unless a dated source proves current activity.")


def _why_old() -> str:
    return ("Old proof: the last answer or cited proof is older than 30 days. Re-check the congregation "
            "with section A, refresh the dated status source and re-cite the facts.")


def _why_retry(note: str) -> str:
    cue = "notes report a site/page that could not be opened or read" if ANSWER_FAILURE_RE.search(note or "") else "a cited fact could not be checked"
    return ("Previous answer could not check this row (" + cue + "). Retry web-only with section A; "
            "settle entity_type/status with a dated source and fill the facts you can source.")


def _activity_check(seed_row: dict, check_map: dict[str, dict], q) -> str:
    if (seed_row.get("status_source_type") or "") == "other":
        return "other_source"
    verdict = ((check_map.get("status") or {}).get("verdict") or "").strip()
    if verdict in q.FIXABLE or verdict in ("fetch_failed", "unsafe_url"):
        return verdict
    return "other_source"


def _own_website(seed_row: dict, directory_row: dict, q) -> bool:
    for url in (seed_row.get("official_url"), directory_row.get("website")):
        if (url or "").strip() and not q.is_facebook(url):
            return True
    return False


_SEED_DATE_COLS = (
    "status_checked_at", "address_checked_at", "phone_checked_at",
    "service_checked_at", "kids_checked_at", "website_checked_at", "checked_at",
)


def _seed_old_proof(seed_row: dict, cutoff: str) -> bool:
    for col in _SEED_DATE_COLS:
        stamp = (seed_row.get(col) or "")[:10]
        if stamp and stamp < cutoff:
            return True
    return False


def _group_old(check_map: dict[str, dict], group: str, cutoff: str,
               seed_row: dict | None = None) -> bool:
    row = check_map.get(group) or {}
    stamp = (row.get("checked_at") or "")[:10]
    if stamp and stamp < cutoff:
        return True
    seed_stamp = ((seed_row or {}).get(f"{group}_checked_at") or "")[:10]
    return bool(seed_stamp and seed_stamp < cutoff)


def _missing_or_stale_facts(seed_row: dict, rd: dict, check_map: dict[str, dict],
                            cutoff: str) -> list[str]:
    gaps = []
    service_old = _group_old(check_map, "service", cutoff, seed_row)
    service_missing = not rd["service_displayable"]
    languages_missing = not (seed_row.get("service_languages") or "").strip()
    if service_missing:
        gaps.append("service times")
    if languages_missing:
        gaps.append("service languages")
    if service_old and not service_missing and not languages_missing:
        gaps.append("stale service times or languages")
    address_missing = (not rd["address_displayable"]
                       or (rd.get("address_is_worship_location") or "") != "yes")
    if address_missing:
        gaps.append("address")
    elif _group_old(check_map, "address", cutoff, seed_row):
        gaps.append("stale address")
    return gaps


def _held_reason(seed_row: dict, rd: dict, fact_hold_ids: set[str]) -> str:
    cid = str(seed_row.get("church_id") or "")
    if rd.get("reviewed_hold") or cid in fact_hold_ids:
        return "reviewed hold or fact hold"
    if (seed_row.get("status") or rd.get("muse_status") or "") != "unresolved":
        return ""
    reasons = []
    if _truth(seed_row.get("call_first_note_blocked")) or rd.get("call_first_note_blocked"):
        reasons.append("notes blocked")
    if _truth(seed_row.get("call_first_pre2023_stale")) or rd.get("call_first_pre2023_stale"):
        reasons.append("old proof before 2023")
    return "; ".join(reasons)


def load_website_probes(seeds: Path) -> dict[tuple[str, str], str]:
    """Verified live website probe dates, keyed by (subject_type, subject_id)."""
    path = Path(seeds).parent.parent / "exports" / "website_probes.csv"
    out = {}
    for row in _read_csv(path):
        if (row.get("verdict") or "").strip() != "verified":
            continue
        key = ((row.get("subject_type") or "").strip().lower(),
               str(row.get("subject_id") or "").strip())
        stamp = (row.get("checked_at") or "").strip()
        if key[0] and key[1] and stamp:
            out[key] = stamp
    return out


def _new_lead(probes: dict[tuple[str, str], str], key: tuple[str, str], answered: str) -> bool:
    stamp = probes.get(key) or ""
    if not stamp:
        return False
    if not answered:
        return True
    return stamp[:10] > answered[:10]


def _why_website_known(gaps: list[str]) -> str:
    return ("Active record with a known website; missing or stale visit facts: "
            + ", ".join(gaps)
            + ". Confirm identity/status with a dated source and fill these facts from the church's own site "
              "or its denomination's page.")


def _why_no_website() -> str:
    return ("Active record with no known website. Find the congregation's own site or its denomination's "
            "page, then confirm identity/status and fill the missing visit facts and contact from it.")


def _why_held(reason: str, gaps: list[str]) -> str:
    extra = (" Also missing: " + ", ".join(gaps) + ".") if gaps else ""
    return ("Held row (" + (reason or "needs a second check")
            + "). Re-check with a current web source; a second check could release it and fill any missing "
              "visit facts." + extra)


def _why_old_source() -> str:
    return ("Sources older than allowed: one or more cited facts were last checked more than 30 days ago. "
            "Re-fetch the cited pages (or find a current stable page), refresh the dated source and re-cite the facts.")


def _why_new_lead() -> str:
    return ("New lead: a website was verified after the last answer. Check that site and fill the missing "
            "visit facts or dated activity from it.")


def _facebook_only(seed_row: dict, rd: dict, directory_row: dict, q) -> bool:
    official = (seed_row.get("official_url") or "").strip()
    site = (directory_row.get("website") or "").strip()
    has_own = bool((official and not q.is_facebook(official))
                   or (site and not q.is_facebook(site)))
    fb = bool(seed_row.get("facebook_page_url") or seed_row.get("fb_page_linkable")
              or rd.get("fb_page_linkable") or q.is_facebook(site))
    if has_own:
        return False
    return fb and not (seed_row.get("street_address") or seed_row.get("phone")
                       or directory_row.get("address") or directory_row.get("phone"))


def plan_followup(seeds: Path, readiness: list[dict], status: dict[str, dict],
                  outbox: Path, returns_dirs: list[Path] | None,
                  histories: dict[str, dict], q_module,
                  recent_days: int = 30, now: datetime | None = None,
                  directory_rows: dict[str, dict] | None = None,
                  probes: dict[tuple[str, str], str] | None = None) -> dict:
    """Select ordered follow-up row groups. Returns counts + ordered kind groups."""
    q = q_module
    seeds = Path(seeds)
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=recent_days)).strftime("%Y-%m-%d")
    status = status or {}
    checks = collections.defaultdict(dict)
    for row in _read_csv(seeds / "source_checks.csv"):
        checks[(row.get("subject_type", ""), row.get("subject_id", ""))][row.get("fact_group", "")] = row
    directory_rows = directory_rows or {}
    fact_hold_ids = {str(r.get("church_id") or "").strip()
                     for r in _read_csv(seeds / "fact_holds.csv") if r.get("church_id")}
    probes = probes if probes is not None else load_website_probes(seeds)
    notes = load_notes(seeds, returns_dirs)
    open_ids = q.queued_subjects(Path(outbox), status)
    seed_rows = {}
    for r in _read_csv(seeds / "muse_results.csv"):
        seed_rows[("church", (r.get("church_id") or "").strip())] = r
    for r in _read_csv(seeds / "muse_candidates.csv"):
        seed_rows[("candidate", (r.get("candidate_id") or "").strip())] = r
    index = q.load_metro_index(Path(q.METRO_SEED))
    buckets = {b: collections.defaultdict(list) for b in
               ("visit_ready", "website_known", "no_website", "call_first", "held_rows",
                "old_sources", "old_proof", "new_lead", "could_not_check")}
    counts = collections.Counter()
    seen = set()
    for rd in readiness:
        kind = rd["subject_type"]
        sid = rd["subject_id"]
        if kind not in ("church", "candidate") or not sid:
            continue
        key = (kind, sid)
        if key in seen:
            continue
        seen.add(key)
        seed_row = seed_rows.get(key)
        if not seed_row:
            counts["no_seed"] += 1
            continue
        if sid in open_ids:
            counts["open"] += 1
            continue
        if not rd["in_scope"] or rd["duplicate_or_match"]:
            counts["out_of_scope_or_duplicate"] += 1
            continue
        if kind == "candidate" and not rd["is_new_congregation"]:
            counts["candidate_not_new"] += 1
            continue
        if rd["muse_status"] not in ("active", "unresolved"):
            counts["closed_or_other_status"] += 1
            continue
        directory_row = directory_rows.get(sid, {}) if kind == "church" else {}
        if _facebook_only(seed_row, rd, directory_row, q):
            counts["facebook_only"] += 1
            continue
        city = (seed_row.get("city") or directory_row.get("city") or "").strip()
        state = (seed_row.get("state") or directory_row.get("state") or "").strip()
        rank, metro = q.metro_of({"city": city, "state": state}, index)
        host = q.host_of((seed_row.get("official_url") or directory_row.get("website") or ""))
        if host and q.is_facebook(host):
            host = ""
        answered = answer_date(seed_row, status)
        recent = bool(answered and answered >= cutoff)
        check_map = checks.get(key, {})
        cn_verdict = any((r.get("verdict") or "") in CN_VERDICTS for r in check_map.values())
        note = notes.get(key, "")
        cn_note = bool(ANSWER_FAILURE_RE.search(note or ""))
        could_not = cn_verdict or cn_note
        old_source = _old_proof(check_map, cutoff) or _seed_old_proof(seed_row, cutoff)
        old_proof = bool(not answered or answered < cutoff) or old_source
        own_website = _own_website(seed_row, directory_row, q)
        missing_gaps = _missing_or_stale_facts(seed_row, rd, check_map, cutoff)
        active_known = (rd["muse_status"] == "active" and own_website and bool(missing_gaps))
        active_no_website = rd["muse_status"] == "active" and not own_website
        held_reason = _held_reason(seed_row, rd, fact_hold_ids)
        new_lead = _new_lead(probes, key, answered)
        recent_nofail = recent and not could_not
        if recent_nofail and not (active_known or active_no_website or held_reason
                                  or old_source or new_lead):
            counts["recent_answered_excluded"] += 1
            continue
        if not recent:
            counts["eligible_old_answer"] += 1
        elif could_not:
            counts["eligible_recent_could_not_check"] += 1
        else:
            counts["eligible_recent_new_useful"] += 1
        if could_not:
            counts["could_not_check"] += 1
        item = {
            "subject_type": kind, "subject_id": sid, "seed": seed_row,
            "rd": rd, "directory_row": directory_row, "city": city, "state": state,
            "rank": rank, "metro": metro, "host": host,
            "why_extra": "", "note": note,
        }
        visit = _close_to_visit_ready(rd)
        call_first = _call_first_gaps(rd) if visit is None else None

        def add_active_bucket(bucket: str, why: str, gaps: list[str]) -> None:
            item.update(gaps=gaps, why_extra=why)
            if kind == "church":
                item.update(kind="verify", mode="")
                buckets[bucket]["verify"].append(item)
            elif (seed_row.get("status") or "") == "active":
                item.update(kind="recheck_active", mode="missing_facts",
                            activity_check="missing visit facts: " + ("; ".join(gaps) if gaps else "refresh all visit facts"))
                buckets[bucket]["recheck_active"].append(item)
            else:
                item.update(kind="recheck", mode="recheck", activity_check="")
                buckets[bucket]["recheck"].append(item)

        def add_recheck_bucket(bucket: str, why: str, gaps: list[str]) -> None:
            item.update(gaps=gaps, why_extra=why)
            if kind == "church":
                item.update(kind="verify", mode="")
                buckets[bucket]["verify"].append(item)
            elif (seed_row.get("status") or "") == "active":
                item.update(kind="recheck_active", mode="old_proof", activity_check="old_proof")
                buckets[bucket]["recheck_active"].append(item)
            else:
                item.update(kind="recheck", mode="recheck", activity_check="")
                buckets[bucket]["recheck"].append(item)

        assigned = False
        if recent_nofail:
            if active_known:
                counts["website_known"] += 1
                add_active_bucket("website_known", _why_website_known(missing_gaps), missing_gaps)
                assigned = True
            elif active_no_website:
                counts["no_website"] += 1
                add_active_bucket("no_website", _why_no_website(), missing_gaps)
                assigned = True
            elif held_reason:
                counts["held_rows"] += 1
                add_recheck_bucket("held_rows", _why_held(held_reason, missing_gaps), missing_gaps)
                assigned = True
            elif old_source:
                counts["old_sources"] += 1
                add_recheck_bucket("old_sources", _why_old_source(), missing_gaps)
                assigned = True
            elif new_lead:
                counts["new_lead"] += 1
                add_active_bucket("new_lead", _why_new_lead(), missing_gaps)
                assigned = True
        else:
            if visit is not None:
                counts["visit_ready"] += 1
                gaps = visit
                if gaps == ["worship"] and rd["verified_active"] and rd["address_displayable"]:
                    item.update(kind="worship", gaps=gaps, why_extra=_why_visit(gaps))
                    buckets["visit_ready"]["worship"].append(item)
                elif kind == "church":
                    item.update(kind="verify", gaps=gaps, why_extra=_why_visit(gaps))
                    buckets["visit_ready"]["verify"].append(item)
                else:
                    item.update(kind="recheck_active", mode="missing_facts", gaps=gaps,
                                activity_check="missing visit facts: " + "; ".join(gaps),
                                why_extra=_why_visit(gaps))
                    buckets["visit_ready"]["recheck_active"].append(item)
                assigned = True
            elif call_first is not None:
                counts["call_first"] += 1
                gaps = call_first
                if gaps == ["service"]:
                    item.update(kind="service", gaps=gaps, why_extra=_why_call_first(gaps))
                    buckets["call_first"]["service"].append(item)
                elif kind == "church":
                    item.update(kind="verify", gaps=gaps, why_extra=_why_call_first(gaps))
                    buckets["call_first"]["verify"].append(item)
                else:
                    item.update(kind="recheck_active", mode="call_first", gaps=gaps,
                                activity_check="missing call-first facts: " + "; ".join(gaps),
                                why_extra=_why_call_first(gaps))
                    buckets["call_first"]["recheck_active"].append(item)
                assigned = True
            elif old_source:
                counts["old_sources"] += 1
                add_recheck_bucket("old_sources", _why_old_source(), missing_gaps)
                assigned = True
            elif old_proof:
                counts["old_proof"] += 1
                gaps = []
                if kind == "church":
                    item.update(kind="verify", gaps=gaps, why_extra=_why_old())
                    buckets["old_proof"]["verify"].append(item)
                elif (seed_row.get("status") or "") == "active":
                    item.update(kind="recheck_active", mode="old_proof", gaps=gaps,
                                activity_check="old_proof", why_extra=_why_old())
                    buckets["old_proof"]["recheck_active"].append(item)
                else:
                    item.update(kind="recheck", mode="recheck", gaps=gaps, why_extra=_why_old())
                    buckets["old_proof"]["recheck"].append(item)
                assigned = True
            else:
                if rd["ready"]:
                    counts["already_ready_recent_retry_skipped"] += 1
                    continue
                counts["could_not_check_retry"] += 1
                gaps = _visit_gaps(rd) if rd["muse_status"] == "active" else _call_first_gaps(rd) or []
                if kind == "church":
                    item.update(kind="verify", gaps=gaps, why_extra=_why_retry(note))
                    buckets["could_not_check"]["verify"].append(item)
                elif (seed_row.get("status") or "") == "active":
                    act = "missing visit facts: " + ("; ".join(gaps) if gaps else "refresh all visit facts")
                    item.update(kind="recheck_active", mode="missing_facts", gaps=gaps,
                                activity_check=act, why_extra=_why_retry(note))
                    buckets["could_not_check"]["recheck_active"].append(item)
                else:
                    item.update(kind="recheck", mode="recheck", gaps=gaps, why_extra=_why_retry(note))
                    buckets["could_not_check"]["recheck"].append(item)
                assigned = True
        if not assigned:
            continue
    # Priority-ordered kind counts over all selected rows.
    useful_by_kind = collections.Counter()
    for bucket, by_kind in buckets.items():
        for kind_items in by_kind.values():
            for it in kind_items:
                rd = it["rd"]
                seed_row = it["seed"]
                check_map = checks.get((it["subject_type"], it["subject_id"]), {})
                own = _own_website(seed_row, it.get("directory_row") or {}, q)
                missing = _missing_or_stale_facts(seed_row, rd, check_map, cutoff)
                if own and missing:
                    useful_by_kind["website_known_missing_or_stale"] += 1
                elif rd["muse_status"] == "active" and not own:
                    useful_by_kind["no_website_known"] += 1
                elif _held_reason(seed_row, rd, fact_hold_ids):
                    useful_by_kind["held_rows"] += 1
                elif _old_proof(check_map, cutoff):
                    useful_by_kind["old_sources"] += 1
                else:
                    useful_by_kind["retry_or_other"] += 1
    useful_by_flag = collections.Counter()
    for bucket, by_kind in buckets.items():
        for kind_items in by_kind.values():
            for it in kind_items:
                rd = it["rd"]
                seed_row = it["seed"]
                check_map = checks.get((it["subject_type"], it["subject_id"]), {})
                own = _own_website(seed_row, it.get("directory_row") or {}, q)
                missing = _missing_or_stale_facts(seed_row, rd, check_map, cutoff)
                if own and missing:
                    useful_by_flag["website_known_missing_or_stale"] += 1
                if rd["muse_status"] == "active" and not own:
                    useful_by_flag["no_website_known"] += 1
                if _held_reason(seed_row, rd, fact_hold_ids):
                    useful_by_flag["held_rows"] += 1
                if _old_proof(check_map, cutoff):
                    useful_by_flag["old_sources"] += 1
                if _new_lead(probes, (it["subject_type"], it["subject_id"]),
                             answer_date(seed_row, status)):
                    useful_by_flag["new_lead"] += 1
    counts["useful_selected"] = sum(useful_by_kind.values())
    return {"buckets": buckets, "counts": dict(counts), "cutoff": cutoff,
            "open_ids": sorted(open_ids), "useful_by_kind": dict(useful_by_kind),
            "useful_by_flag": dict(useful_by_flag)}


BUCKET_LABELS = {
    "visit_ready": "visit-ready gaps",
    "website_known": "known-website missing or stale facts",
    "no_website": "no-website active records",
    "call_first": "call-first gaps",
    "held_rows": "held rows a second check could release",
    "old_sources": "sources older than allowed",
    "old_proof": "old-proof rechecks",
    "new_lead": "new-lead rechecks",
    "could_not_check": "could-not-check retries",
}
BUCKET_ORDER = ("visit_ready", "website_known", "no_website", "call_first", "held_rows",
                "old_sources", "old_proof", "new_lead", "could_not_check")
MODE_LABELS = {
    "activity": "status quote repair",
    "missing_facts": "missing visit facts",
    "call_first": "call-first visit facts",
    "old_proof": "old proof refresh",
    "recheck": "unresolved congregations",
}
MODE_ORDER = ("activity", "missing_facts", "call_first", "old_proof", "recheck")


def _chunks(rows: list[dict], size: int) -> list[list[dict]]:
    return [rows[i:i + size] for i in range(0, len(rows), size)] if rows else []


def _balanced_chunks(rows: list[dict], size: int, min_size: int = 100) -> list[list[dict]]:
    """Split into packages of at most `size`, balancing the tail.

    Groups of 151-198 rows must split into two packages rather than one oversized
    package; a genuine small group stays whole. `min_size` is the preferred lower
    bound when the total can satisfy it without exceeding `size`.
    """
    if not rows:
        return []
    if len(rows) <= size:
        return [rows]
    parts = math.ceil(len(rows) / size)
    base, extra = divmod(len(rows), parts)
    out, at = [], 0
    for n in range(parts):
        take = base + (1 if n < extra else 0)
        out.append(rows[at:at + take])
        at += take
    return out


def _order_key(item: dict) -> tuple:
    return (len(item.get("gaps") or []), item["rank"], item["state"], item["city"],
            item["subject_type"], item["subject_id"])


def plan_packages(plan: dict, q) -> list[dict]:
    """Turn selected rows into ordered package specifications (no files yet)."""
    specs = []
    for bucket in BUCKET_ORDER:
        by_kind = plan["buckets"][bucket]
        for kind in ("verify", "worship", "service", "recheck_active", "recheck"):
            items = sorted(by_kind.get(kind, []), key=_order_key)
            if not items:
                continue
            if kind == "verify":
                # One lane keeps packages full (100-150 rows) while host groups stay
                # intact; the follow-up rows are spread thinly across many metros.
                batches = q.stagger_batches(items, q.VERIFY_SIZE, q.VERIFY_MIN,
                                            lane_fn=lambda _item: "followup")
                for i, batch in enumerate(batches, 1):
                    specs.append({
                        "kind": kind, "bucket": bucket, "mode": "", "items": batch,
                        "title": f"web follow-up: {BUCKET_LABELS[bucket]} — directory records "
                                 f"(part {i} of {len(batches)})",
                    })
            elif kind in ("worship", "service"):
                size = q.FACT_SIZE
                batches = _chunks(items, size)
                desc = "worship locations" if kind == "worship" else "service times"
                for i, batch in enumerate(batches, 1):
                    specs.append({
                        "kind": kind, "bucket": bucket, "mode": "", "items": batch,
                        "title": f"web follow-up: {BUCKET_LABELS[bucket]} — {desc} "
                                 f"(part {i} of {len(batches)})",
                    })
            else:
                by_mode = collections.defaultdict(list)
                for item in items:
                    by_mode[item.get("mode") or ("old_proof" if kind == "recheck" else "recheck")].append(item)
                mode_order = [m for m in MODE_ORDER if m in by_mode]
                mode_order += [m for m in by_mode if m not in mode_order]
                for mode in mode_order:
                    batches = _balanced_chunks(by_mode[mode], q.RECHECK_SIZE, 100)
                    for i, batch in enumerate(batches, 1):
                        specs.append({
                            "kind": kind, "bucket": bucket, "mode": mode, "items": batch,
                            "title": f"web follow-up: {BUCKET_LABELS[bucket]} — "
                                     f"{MODE_LABELS.get(mode, mode)} "
                                     f"(part {i} of {len(batches)})",
                        })
    return specs


def _append_web_only(pkg: Path) -> None:
    task = pkg / "TASK.md"
    text = task.read_text(encoding="utf-8").rstrip() + WEB_ONLY
    task.write_text(text, encoding="utf-8")


def _verify_note(bucket: str) -> str:
    return {
        "visit_ready": "Follow-up web queue: active directory records closest to visit ready. Confirm identity/status with a dated source and fill the missing visit-ready facts; web-only.",
        "website_known": "Follow-up web queue: active records with a known website and missing or stale service times, address or language. Fill those facts from the church's own site or its denomination's page; web-only.",
        "no_website": "Follow-up web queue: active records with no known website. Find the congregation's own site or its denomination's page and fill the missing visit facts and contact; web-only.",
        "call_first": "Follow-up web queue: unresolved directory records close to the Call or check the website before visiting group. Fill the missing own-site visit facts; web-only.",
        "held_rows": "Follow-up web queue: held rows a second web check could release. Re-check with section A and current sources; release the hold reason only if the sources support it; web-only.",
        "old_sources": "Follow-up web queue: sources older than allowed. Re-fetch the cited pages or find a current stable page, refresh the dated source and re-cite the facts; web-only.",
        "old_proof": "Follow-up web queue: old proof. Re-check the dated status and refresh the cited facts from the church's own site or its denomination's page; web-only.",
        "new_lead": "Follow-up web queue: rows with a new website lead verified after the last answer. Check that site and fill the missing visit facts or dated activity from it; web-only.",
        "could_not_check": "Follow-up web queue: previous answer could not check this record. Retry web-only with section A and cite the facts you can source.",
    }[bucket]


def _service_note(bucket: str) -> str:
    return ("Follow-up web queue: call-first service times. These congregations are unresolved and close to the "
            "Call or check the website before visiting group, but their own-site weekend schedule is missing or "
            "not displayable. Cite the times and languages from the church's own page (or denomination page); web-only.")


def _activity_note(activity_values: set[str]) -> str:
    if not activity_values:
        return ""
    return ("Some rows carry activity_check fetch_failed or unsafe_url, meaning our checker could not fetch "
            "or safely cite the previously cited page; cite a stable allowed page you can read instead.")


def _verify_reference(item: dict, q) -> dict:
    row = item.get("directory_row") or {}
    return {col: row.get(col, "") or "" for col in q.REFERENCE_COLS}


def _candidate_input(item: dict, cols: list[str], d) -> dict:
    row = item["seed"]
    out = {c: row.get(c, "") or "" for c in cols}
    out["candidate_ref"] = item["subject_id"]
    out["origin_task"] = row.get("task", "") or ""
    if "activity_check" in cols:
        out["activity_check"] = item.get("activity_check", "")
    return out


def _worship_input(item: dict) -> dict:
    seed = item["seed"]
    rd = item["rd"]
    drow = item.get("directory_row") or {}
    name = (seed.get("current_name") or seed.get("candidate_name")
            or drow.get("name") or "")
    street = (seed.get("street_address") or drow.get("address") or "")
    value = rd.get("address_is_worship_location") or ""
    reason = ("ready except: worship location not confirmed" if value in ("", "unknown")
              else "recorded as not the worship location: give the address where they meet")
    return {
        "subject_type": item["subject_type"], "subject_id": item["subject_id"],
        "name": name, "city": item["city"], "street_address": street,
        "current_source_url": seed.get("address_source_url") or seed.get("official_url") or "",
        "current_value": value, "reason": reason,
    }


def _build_verify_spec(spec: dict, work: Path, q, d, seq: int) -> dict:
    rows_f = work / f"followup_{seq:03d}_rows.csv"
    refs_f = work / f"followup_{seq:03d}_refs.csv"
    q.write_private_csv(rows_f, ["church_id", "handling", "why", "website_reading"], [{
        "church_id": it["subject_id"],
        "handling": q.handling_of(it.get("directory_row") or {}),
        "why": it["why_extra"],
        "website_reading": "",
    } for it in spec["items"]])
    q.write_private_csv(refs_f, q.REFERENCE_COLS,
                        [_verify_reference(it, q) for it in spec["items"]])
    rc, out = q.run_drive_sync(["new-verify", "--title", spec["title"],
                                "--rows", str(rows_f), "--reference-csv", str(refs_f),
                                "--note", _verify_note(spec["bucket"])])
    wp = q._wp_from(out) if rc == 0 else ""
    if not wp:
        raise RuntimeError(f"drive_sync refused a verify package: rc={rc}")
    pkg = d.OUTBOX / wp
    _append_web_only(pkg)
    return {"wp_id": wp, "kind": "verify", "lane": "directory", "tier": "verify",
            "rows": len(spec["items"]), "title": spec["title"], "bucket": spec["bucket"]}


def _build_service_spec(spec: dict, q, d) -> dict:
    ids = ",".join(str(it["subject_id"]) for it in spec["items"])
    rc, out = q.run_drive_sync(["new-service-fixes", "--title", spec["title"],
                                "--ids", ids, "--note", _service_note(spec["bucket"])])
    wp = q._wp_from(out) if rc == 0 else ""
    if not wp:
        raise RuntimeError(f"drive_sync refused a service package: rc={rc}")
    pkg = d.OUTBOX / wp
    _append_web_only(pkg)
    n = len(_read_csv(pkg / "service_fix_input.csv"))
    return {"wp_id": wp, "kind": "service", "lane": "national", "tier": "service",
            "rows": n, "title": spec["title"], "bucket": spec["bucket"]}


def _build_worship_spec(spec: dict, q, d) -> dict:
    wp = d.next_wp_id()
    pkg = d.OUTBOX / wp
    pkg.mkdir(parents=True)
    cols = ["subject_type", "subject_id", "name", "city", "street_address",
            "current_source_url", "current_value", "reason"]
    rows = [_worship_input(it) for it in spec["items"]]
    d.write_csv(pkg / "worship_location_input.csv", cols, rows)
    txt = q.W_TASK.format(wp_id=wp, title=spec["title"], n=len(rows),
                          sha=d.sha256(pkg / "worship_location_input.csv"))
    (pkg / "TASK.md").write_text(txt.rstrip() + WEB_ONLY, encoding="utf-8")
    return {"wp_id": wp, "kind": "worship", "lane": "national", "tier": "worship",
            "rows": len(rows), "title": spec["title"], "bucket": spec["bucket"]}


def _build_recheck_spec(spec: dict, q, d) -> dict:
    wp = d.next_wp_id()
    pkg = d.OUTBOX / wp
    pkg.mkdir(parents=True)
    kind = spec["kind"]
    mode = spec["mode"]
    cols = d.ACTIVITY_INPUT_COLS if kind == "recheck_active" else d.RECHECK_INPUT_COLS
    rows = [_candidate_input(it, cols, d) for it in spec["items"]]
    d.write_csv(pkg / "recheck_input.csv", cols, rows)
    if mode == "activity":
        template = d.ACTIVITY_TASK
    elif mode == "missing_facts":
        template = MISSING_FACTS_TASK
    elif mode == "call_first":
        template = CALL_FIRST_TASK
    elif mode == "old_proof":
        template = REFRESH_TASK
    else:
        template = d.RECHECK_TASK
    txt = template.format(wp_id=wp, task=wp.replace("-", ""), title=spec["title"],
                          n=len(rows), sha=d.sha256(pkg / "recheck_input.csv"))
    extra = []
    if mode == "activity":
        note = _activity_note({it.get("activity_check", "") for it in spec["items"]})
        if note:
            extra.append(note)
    elif mode == "recheck":
        if spec["bucket"] == "old_proof":
            extra.append("These unresolved congregations were last checked over 30 days ago. Re-check their dated "
                         "activity and facts with the full section A search and deliver one row per candidate_ref.")
        elif spec["bucket"] == "old_sources":
            extra.append("One or more cited facts for these rows were last checked over 30 days ago. Re-fetch the "
                         "cited pages, refresh the dated sources and deliver one row per candidate_ref.")
        elif spec["bucket"] == "held_rows":
            extra.append("These rows are held (notes conflict or old proof). A second web check could release "
                         "the hold when current sources settle it; deliver one row per candidate_ref.")
        elif spec["bucket"] == "could_not_check":
            extra.append("The previous answer could not check this congregation's site or page. Retry web-only "
                         "with the full section A search and deliver one row per candidate_ref.")
    if extra:
        txt += "\n## Why these rows\n\n" + "\n\n".join(extra) + "\n"
    (pkg / "TASK.md").write_text(txt.rstrip() + WEB_ONLY, encoding="utf-8")
    return {"wp_id": wp, "kind": kind, "lane": "candidates", "tier": kind,
            "rows": len(rows), "title": spec["title"], "bucket": spec["bucket"]}


def run_followup(args, q_module) -> dict:
    """Build (and optionally publish) the follow-up web queue via the repo builder."""
    q = q_module
    d = q._drive_sync_module()
    work = Path(args.work_dir)
    work.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(work, 0o700)
    except OSError:
        pass
    seeds = Path(args.seeds)
    status = q.load_status()
    if getattr(args, "readiness_csv", None):
        readiness = load_readiness_csv(args.readiness_csv)
    else:
        readiness = query_readiness()
    directory_rows = {}
    db_path = Path(args.db)
    if db_path.exists():
        directory_rows = {str(r.get("church_id")): r for r in q.read_churches(db_path)}
    returns_dirs = [Path(p) for p in args.returns_dir] if getattr(args, "returns_dir", None) else None
    plan = plan_followup(seeds, readiness, status, Path(q.OUTBOX), returns_dirs, {},
                         q, recent_days=args.recent_days, directory_rows=directory_rows,
                         probes=load_website_probes(seeds))
    specs = plan_packages(plan, q)
    planned = len(specs)
    max_packages = getattr(args, "max_packages", 0) or 0
    if max_packages:
        specs = specs[:max_packages]
    summary = {
        "mode": "followup-dry-run",
        "planned_packages": planned,
        "kept_packages": len(specs),
        "max_packages": max_packages,
        "planned_rows": sum(len(s["items"]) for s in specs),
        "planned_by_kind": dict(collections.Counter(s["kind"] for s in specs)),
        "planned_by_bucket": dict(collections.Counter(s["bucket"] for s in specs)),
        "useful_by_kind": plan["useful_by_kind"],
        "useful_by_flag": plan["useful_by_flag"],
        "useful_selected": plan["counts"].get("useful_selected", 0),
        "selection": plan["counts"],
        "cutoff": plan["cutoff"],
    }
    if not getattr(args, "build", False):
        return summary
    made = []
    for i, spec in enumerate(specs, 1):
        if spec["kind"] == "verify":
            made.append(_build_verify_spec(spec, work, q, d, i))
        elif spec["kind"] == "service":
            made.append(_build_service_spec(spec, q, d))
        elif spec["kind"] == "worship":
            made.append(_build_worship_spec(spec, q, d))
        else:
            made.append(_build_recheck_spec(spec, q, d))
    summary["mode"] = "followup"
    summary["packages"] = len(made)
    summary["first_wp"] = made[0]["wp_id"] if made else ""
    summary["last_wp"] = made[-1]["wp_id"] if made else ""
    summary["packages_by_kind"] = dict(collections.Counter(e["kind"] for e in made))
    summary["rows_by_kind"] = {k: sum(e["rows"] for e in made if e["kind"] == k)
                               for k in sorted({e["kind"] for e in made})}
    summary["packages_by_bucket"] = dict(collections.Counter(e["bucket"] for e in made))
    summary["rows_by_bucket"] = {k: sum(e["rows"] for e in made if e["bucket"] == k)
                                 for k in sorted({e["bucket"] for e in made})}
    summary["rows"] = sum(e["rows"] for e in made)
    plan_cols = ["wp_id", "kind", "lane", "tier", "rows", "title"]
    q.write_private_csv(work / "queue_plan.csv", plan_cols, made)
    if getattr(args, "publish", False):
        remaining = q.publish_all(made, work)
        summary["published"] = len(made) - len(remaining)
        summary["publish_remaining"] = len(remaining)
    return summary
