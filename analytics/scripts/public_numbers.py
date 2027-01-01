"""Write the public aggregate of an accepted analytics run to private R2.

Runs after ``cloud_dbt`` accepted a run, against the same disposable job
database. It reads only aggregates from the marts, validates the record with
``backend.public_numbers.validate`` and stores:

- ``analytics_private/v1/public_numbers/runs/<run_id>.json``: immutable;
- ``analytics_private/v1/public_numbers/latest.json``: advanced by compare-and-
  swap only when this run's snapshot is newer than the one already there.

``GET /api/coverage`` serves ``latest.json``. No rows, names, addresses,
phones, URLs or excerpts are read into the record; stdout carries counts only.

    python -m analytics.scripts.public_numbers --receipt <private-dir>/dbt/accepted.json
"""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import sys

from analytics.scripts import cloud_snapshot as snapshot
from analytics.scripts.cloud_dbt import job_connection
from analytics.scripts.snapshot_state import AcceptanceStore, previous_record
from backend.demand_priority import city_key_sql, load_metros, state_key_sql
from backend.public_numbers import (FUNNEL_FIELDS, LANGUAGE, LANGUAGE_FIELDS, LATEST_KEY,
                                    MAX_BYTES, OPTIONAL_FUNNEL_FIELDS, PREFIX, SCHEMA,
                                    coverage_from_env, validate)
from scripts.muse_state_store import Store

# A stated language that is not a plain name is counted here, never relayed.
OTHER_LANGUAGE = "Other (unlisted)"

ALL_FUNNEL_FIELDS = FUNNEL_FIELDS + OPTIONAL_FUNNEL_FIELDS

FUNNEL_SQL = """
select geo_scope,
       sum(records)::bigint, sum(in_scope)::bigint, sum(verified_active)::bigint,
       sum(verified_address)::bigint, sum(coords_ok)::bigint, sum(visit_ready)::bigint,
       sum(call_first)::bigint
from analytics.mart_coverage_snapshot
group by geo_scope
order by geo_scope
"""

CITY_SQL = f"""
with all_churches as (
    select c.city, c.state,
           r.is_in_scope, r.verified_active, r.address_displayable,
           r.coords_ok, coalesce(rs.readiness_status = 'visit_ready', false) as visit_ready,
           coalesce(rs.readiness_status = 'call_first', false) as call_first
    from analytics.int_location_readiness r
    join analytics.stg_churches c using (church_id)
    left join analytics.stg_readiness_status rs using (church_id)
    where c.city is not null and c.state is not null
    union all
    select p.city, p.state,
           p.is_in_scope, p.verified_active, p.address_displayable,
           p.coords_ok, coalesce(rs.readiness_status = 'visit_ready', false) as visit_ready,
           coalesce(rs.readiness_status = 'call_first', false) as call_first
    from analytics.int_published_candidate_readiness p
    left join analytics.stg_readiness_status rs using (church_id)
    where p.city is not null and p.state is not null
)
select {city_key_sql('city')} as city_key, {state_key_sql('state')} as state_key,
       count(*)::bigint,
       count(*) filter (where is_in_scope)::bigint,
       count(*) filter (where verified_active)::bigint,
       count(*) filter (where address_displayable)::bigint,
       count(*) filter (where coords_ok)::bigint,
       count(*) filter (where visit_ready)::bigint,
       count(*) filter (where call_first)::bigint
from all_churches
group by 1, 2
"""

LANGUAGE_SQL = """
select language, origin, sum(congregations)::bigint, sum(active)::bigint,
       sum(with_shown_service_times)::bigint, sum(ready)::bigint
from analytics.mart_language_supply
group by 1, 2
"""

LABEL_SCOPE_SQL = """
select count(*) from (
    select rs.church_id
      from analytics.int_location_readiness r
      join analytics.stg_readiness_status rs using (church_id)
     where rs.readiness_status in ('visit_ready', 'call_first')
       and not coalesce(r.is_in_scope, false)
    union
    select rs.church_id
      from analytics.int_published_candidate_readiness p
      join analytics.stg_readiness_status rs using (church_id)
     where rs.readiness_status in ('visit_ready', 'call_first')
       and not coalesce(p.is_in_scope, false)
) q
"""


def funnel_rows(rows):
    out = []
    for scope, *counts in rows:
        fields = ALL_FUNNEL_FIELDS if len(counts) > len(FUNNEL_FIELDS) else FUNNEL_FIELDS
        out.append({"geo_scope": scope, **dict(zip(fields, map(int, counts)))})
    return out


def metro_rows(city_rows, metros):
    """Sum city-level counts into the priority metros of the demand seed."""
    owner = {key: metro for metro in metros for key in metro.city_keys}
    has_optional = any(len(row) - 2 > len(FUNNEL_FIELDS) for row in city_rows)
    fields = ALL_FUNNEL_FIELDS if has_optional else FUNNEL_FIELDS
    totals = {m.slug: dict.fromkeys(fields, 0) for m in metros}
    for city_key, state_key, *counts in city_rows:
        metro = owner.get((state_key, city_key))
        if metro is None:
            continue
        for field, value in zip(fields, counts):
            totals[metro.slug][field] += int(value)
    return [{"slug": m.slug, "name": m.name, "rank": m.rank, **totals[m.slug]}
            for m in sorted(metros, key=lambda m: m.rank)]


def language_rows(rows):
    merged = {}
    for language, origin, *counts in rows:
        name = " ".join(str(language or "").split())
        if not LANGUAGE.match(name):
            name = OTHER_LANGUAGE
        slot = merged.setdefault((name, origin), dict.fromkeys(LANGUAGE_FIELDS, 0))
        for field, value in zip(LANGUAGE_FIELDS, counts):
            slot[field] += int(value)
    return [{"language": lang, "origin": origin, **counts}
            for (lang, origin), counts in sorted(merged.items())]


def build_record(receipt, funnel, city, languages, metros, now=None):
    previous_record(receipt)  # same validation as the accepted pointer
    record = {
        "schema": SCHEMA,
        "run_id": receipt["run_id"],
        "revision": receipt["revision"],
        "as_of_date": receipt["as_of_date"],
        "snapshot_taken_at": receipt["taken_at"],
        "generated_at": (now or datetime.now(timezone.utc)).isoformat(),
        "visit_ready_coverage": coverage_from_env(),
        "funnel": funnel_rows(funnel),
        "metros": metro_rows(city, metros),
        "languages": language_rows(languages),
    }
    return validate(record)


def collect(url):
    job_connection(url)  # disposable loopback job database only
    with snapshot.connect(url) as con:
        con.read_only = True
        con.execute("SET LOCAL statement_timeout='120s'")
        return (con.execute(FUNNEL_SQL).fetchall(), con.execute(CITY_SQL).fetchall(),
                con.execute(LANGUAGE_SQL).fetchall())


def label_scope_warning(url):
    """Count published readiness labels sitting on out-of-scope/hidden rows.

    These are labels whose clear is held; the public funnel may show
    visit_ready or call_first above in_scope. Reported as a warning with a
    count, never an error in the public-numbers step.
    """
    job_connection(url)
    with snapshot.connect(url) as con:
        con.read_only = True
        con.execute("SET LOCAL statement_timeout='120s'")
        return int(con.execute(LABEL_SCOPE_SQL).fetchone()[0])


def read_latest(store):
    try:
        response = store.client.get_object(Bucket=store.bucket, Key=LATEST_KEY)
    except Exception as error:
        if getattr(error, "response", {}).get("Error", {}).get("Code") == "NoSuchKey":
            return None, None
        raise
    body = response["Body"]
    try:
        data = body.read(MAX_BYTES + 1)
    finally:
        body.close()
    if len(data) > MAX_BYTES or not response.get("ETag"):
        raise snapshot.GateError("invalid_state_object")
    return validate(json.loads(data)), response["ETag"]


def publish(store, record):
    """Immutable per-run object, then a conditional advance of latest.json."""
    data = snapshot.encoded(validate(record))
    if len(data) > MAX_BYTES:
        raise snapshot.GateError("oversized_receipt")
    store.put_once(f"{PREFIX}/runs/{record['run_id']}.json", data)
    current, etag = read_latest(store)
    if current is not None and (datetime.fromisoformat(current["snapshot_taken_at"]) >=
                                datetime.fromisoformat(record["snapshot_taken_at"])):
        return "kept"  # never move the public number back to an older snapshot
    condition = {"IfMatch": etag} if etag is not None else {"IfNoneMatch": "*"}
    # A conflict fails the step; it is never retried unconditionally.
    store.client.put_object(Bucket=store.bucket, Key=LATEST_KEY, Body=data,
                            ContentType="application/json", **condition)
    return "advanced"


def run(url, store, acceptance, receipt, metros):
    accepted, _ = acceptance.read()
    if accepted is None or accepted.get("run_id") != receipt.get("run_id"):
        raise snapshot.GateError("not_accepted")
    record = build_record(receipt, *collect(url), metros)
    return record, publish(store, record)


def main(argv=None):
    previous_logging = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
            p = snapshot.SafeParser(description=__doc__)
            p.add_argument("--receipt", type=Path, required=True)
            args = p.parse_args(argv)
            if os.environ.get("R2_PRIVATE_CONFIRMED") != "true":
                raise snapshot.GateError("private_store_required")
            from backend.scrapers_v2.r2 import R2Client
            r2 = R2Client()
            client = r2._ensure()
            record, latest = run(os.environ["ANALYTICS_DATABASE_URL"], Store(client, r2.bucket),
                                 AcceptanceStore(client, r2.bucket),
                                 json.loads(args.receipt.read_text()), load_metros())
            try:
                label_warning = label_scope_warning(os.environ["ANALYTICS_DATABASE_URL"])
            except Exception:
                label_warning = None
        national = next(r for r in record["funnel"] if r["geo_scope"] == "national")
        print(json.dumps({"step": "public_numbers", "status": "ok", "latest": latest,
                          "scopes": len(record["funnel"]), "metros": len(record["metros"]),
                          "languages": len(record["languages"]),
                          "national_records": national["records"],
                          "visit_ready": national["visit_ready"],
                          "call_first": national.get("call_first", 0),
                          "visit_ready_coverage": record["visit_ready_coverage"],
                          "label_scope_warning": label_warning}))
        if label_warning:
            print(f"WARNING: {label_warning} published readiness label(s) are on "
                  "out-of-scope or hidden rows; their clears are held.", file=sys.stderr)
        return 0
    except Exception as error:
        print(json.dumps({"step": "public_numbers", "status": "failed",
                          "error_code": snapshot.public_error_code(error)}))
        return 1
    finally:
        logging.disable(previous_logging)


if __name__ == "__main__":
    sys.exit(main())
