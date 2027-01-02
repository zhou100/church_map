"""Public aggregate of an accepted analytics run (#124) and GET /api/coverage."""
from __future__ import annotations

import asyncio
import io
import json
import re
from datetime import datetime, timezone

import pytest
from botocore.exceptions import ClientError
from fastapi import HTTPException

from analytics.scripts import public_numbers as pn
from analytics.scripts.cloud_snapshot import GateError
from backend import public_numbers as schema
from backend.demand_priority import load_metros
from scripts.muse_state_store import Store

RUN = "1" * 32
RECEIPT = {
    "identity": "a" * 64, "scope": "all_congregations_v1", "database_identity": "b" * 64,
    "gate_version": "snapshot_gate_v1", "expected_rows": 134987, "sha256": "c" * 64,
    "taken_at": "2026-12-14T11:30:00+00:00", "bytes": 1, "run_id": RUN,
    "revision": "d" * 40, "as_of_date": "2026-12-14", "dbt_status": "success",
    "seed_sha256": {"muse_results.csv": "e" * 64},
}
FUNNEL = [("national", 134987, 120000, 900, 700, 130000, 103),
          ("peninsula_pilot", 300, 280, 200, 150, 299, 60)]
# city rows: (city_key, state_key, records, in_scope, active, address, coords, visit_ready)
CITY = [("brooklyn", "NY", 900, 850, 3, 2, 880, 0),
        ("queens", "NY", 100, 90, 1, 1, 95, 0),
        ("san francisco", "CA", 500, 480, 40, 30, 490, 12),
        ("nowhere", "ZZ", 7, 7, 7, 7, 7, 7)]
LANGS = [("Spanish", "directory", 40, 30, 20, 10),
         ("Spanish", "new_congregation", 5, 4, 3, 2),
         ("call 650-555-0100", "directory", 1, 1, 1, 1),
         ("http://example.org", "directory", 2, 0, 0, 0)]
NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _default_coverage_switch(monkeypatch):
    """Every test starts at the published default; the switch is tested explicitly."""
    monkeypatch.delenv("VISIT_READY_COVERAGE", raising=False)


def record(**receipt):
    return pn.build_record({**RECEIPT, **receipt}, FUNNEL, CITY, LANGS, load_metros(), now=NOW)


def test_record_is_counts_only_and_labelled_national():
    r = record()
    assert r["visit_ready_coverage"] == "national"
    assert r["snapshot_taken_at"] == RECEIPT["taken_at"] and r["run_id"] == RUN
    national = next(x for x in r["funnel"] if x["geo_scope"] == "national")
    assert national == {"geo_scope": "national", "records": 134987, "in_scope": 120000,
                        "verified_active": 900, "verified_address": 700,
                        "coords_ok": 130000, "visit_ready": 103}
    text = json.dumps(r)
    # No phone, URL, row identifiers or receipt internals reach the public record.
    assert not re.search(r"\d{3}[-. ]\d{3}[-. ]\d{4}", text)
    assert "http" not in text and "seed_sha256" not in text and "identity" not in text


def test_california_only_switch_labels_the_record_california_only(monkeypatch):
    monkeypatch.setenv("VISIT_READY_COVERAGE", "california_only")
    r = record()
    assert r["visit_ready_coverage"] == "california_only"
    assert schema.validate(r) is r


def test_invalid_coverage_switch_fails_closed(monkeypatch):
    monkeypatch.setenv("VISIT_READY_COVERAGE", "global")
    with pytest.raises(schema.InvalidPublicNumbers):
        record()


def test_metros_sum_their_cities_and_ignore_the_rest():
    metros = {m["slug"]: m for m in record()["metros"]}
    assert len(metros) == len(load_metros())
    assert metros["new-york"]["records"] == 1000 and metros["new-york"]["in_scope"] == 940
    assert metros["san-francisco"]["visit_ready"] == 12
    assert sum(m["records"] for m in metros.values()) == 1500  # "nowhere" is in no metro
    assert [m["rank"] for m in record()["metros"]] == sorted(m["rank"] for m in metros.values())


def test_free_text_languages_are_bucketed_never_relayed():
    langs = {(x["language"], x["origin"]): x for x in record()["languages"]}
    assert langs[("Spanish", "directory")]["congregations"] == 40
    assert langs[("Spanish", "new_congregation")]["ready"] == 2
    assert langs[(pn.OTHER_LANGUAGE, "directory")]["congregations"] == 3
    assert not any("650" in lang or "http" in lang for lang, _ in langs)


@pytest.mark.parametrize("damage", [
    lambda r: r.update(rows=[{"church_id": 1}]),
    lambda r: r["funnel"][0].update(phone="650-555-0100"),
    lambda r: r["funnel"][0].update(records=-1),
    lambda r: r["funnel"][0].update(records=True),
    lambda r: r.update(visit_ready_coverage="global"),
    lambda r: r.update(funnel=[x for x in r["funnel"] if x["geo_scope"] != "national"]),
    lambda r: r["languages"].append({"language": "x@y.com", "origin": "directory",
                                     "congregations": 1, "active": 1,
                                     "with_shown_service_times": 1, "ready": 1}),
    lambda r: r.update(snapshot_taken_at="2026-12-14T11:30:00"),
])
def test_schema_rejects_anything_beyond_the_aggregate(damage):
    r = json.loads(json.dumps(record()))
    damage(r)
    with pytest.raises(schema.InvalidPublicNumbers):
        schema.validate(r)



def test_funnel_check_rejects_real_nonsense_but_allows_held_labels_out_of_scope():
    for field, value in (("visit_ready", 200000), ("call_first", 200000)):
        r = json.loads(json.dumps(record()))
        r["funnel"][0][field] = value
        with pytest.raises(schema.InvalidPublicNumbers):
            schema.validate(r)
    r = json.loads(json.dumps(record()))
    r["funnel"][0]["in_scope"] = 200000
    with pytest.raises(schema.InvalidPublicNumbers):
        schema.validate(r)
    # Held labels can sit on out-of-scope or hidden rows: the writer reports
    # them as a warning with a count instead of failing the public step.
    r = json.loads(json.dumps(record()))
    r["funnel"][0]["verified_active"] = 10
    r["funnel"][0]["visit_ready"] = 20
    r["funnel"][0]["in_scope"] = 15
    r["funnel"][0]["call_first"] = 16
    r["metros"][0]["visit_ready"] = r["metros"][0]["in_scope"] + 1
    assert schema.validate(r) is r


def test_public_numbers_reports_out_of_scope_labels_as_warning_count(tmp_path, monkeypatch, capsys):
    receipt = tmp_path / "accepted.json"
    receipt.write_text(json.dumps(RECEIPT))
    monkeypatch.setenv("R2_PRIVATE_CONFIRMED", "true")
    monkeypatch.setenv("ANALYTICS_DATABASE_URL", "unused")
    monkeypatch.setattr(pn, "run", lambda *a, **k: (record(), "advanced"))
    monkeypatch.setattr(pn, "label_scope_warning", lambda url: 15)
    monkeypatch.setattr(pn, "Store", lambda *a: object())
    monkeypatch.setattr(pn, "AcceptanceStore", lambda *a: object())
    monkeypatch.setattr(pn, "load_metros", lambda: [])
    from backend.scrapers_v2 import r2 as r2mod
    class FakeR2:
        bucket = "b"
        def _ensure(self):
            return object()
    monkeypatch.setattr(r2mod, "R2Client", FakeR2)
    assert pn.main(["--receipt", str(receipt)]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["label_scope_warning"] == 15
    assert "WARNING: 15 published readiness label" in captured.err


def test_receipt_must_be_a_valid_accepted_record():
    with pytest.raises(GateError):
        record(dbt_status="failed")


class MemoryS3:
    def __init__(self):
        self.objects, self.version, self.conflict = {}, 0, False

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch=None, IfMatch=None, **kw):
        current = self.objects.get(Key)
        if self.conflict and Key == schema.LATEST_KEY:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        if IfNoneMatch == "*" and current is not None:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        if IfMatch is not None and (current is None or current[1] != IfMatch):
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        assert IfNoneMatch or IfMatch, "every write is conditional"
        self.version += 1
        self.objects[Key] = (Body, f'"{self.version}"')

    def get_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        body, etag = self.objects[Key]
        return {"Body": io.BytesIO(body), "ETag": etag}


def test_publish_is_immutable_per_run_and_latest_only_moves_forward():
    client = MemoryS3()
    store = Store(client, "private")
    first = record()
    assert pn.publish(store, first) == "advanced"
    assert f"{schema.PREFIX}/runs/{RUN}.json" in client.objects
    newer = record(run_id="2" * 32, taken_at="2026-12-21T11:30:00+00:00")
    assert pn.publish(store, newer) == "advanced"
    assert json.loads(client.objects[schema.LATEST_KEY][0])["run_id"] == "2" * 32
    older = record(run_id="3" * 32, taken_at="2026-12-01T11:30:00+00:00")
    assert pn.publish(store, older) == "kept"
    assert json.loads(client.objects[schema.LATEST_KEY][0])["run_id"] == "2" * 32


def test_publish_conflict_fails_instead_of_overwriting():
    client = MemoryS3()
    store = Store(client, "private")
    client.conflict = True
    with pytest.raises(ClientError):
        pn.publish(store, record())
    assert schema.LATEST_KEY not in client.objects


class Acceptance:
    def __init__(self, record):
        self.record = record

    def read(self):
        return self.record, '"1"' if self.record else None


@pytest.mark.parametrize("accepted", [None, {**RECEIPT, "run_id": "9" * 32}])
def test_unaccepted_run_never_writes_public_numbers(accepted, monkeypatch):
    client = MemoryS3()
    monkeypatch.setattr(pn, "collect", lambda url: pytest.fail("must not read marts"))
    with pytest.raises(GateError, match="not_accepted"):
        pn.run("unused", Store(client, "private"), Acceptance(accepted), RECEIPT, load_metros())
    assert client.objects == {}


def test_accepted_run_publishes(monkeypatch):
    client = MemoryS3()
    monkeypatch.setattr(pn, "collect", lambda url: (FUNNEL, CITY, LANGS))
    result, latest = pn.run("unused", Store(client, "private"), Acceptance(RECEIPT),
                            RECEIPT, load_metros())
    assert latest == "advanced" and result["run_id"] == RUN


def test_cli_fails_closed_without_private_store(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("R2_PRIVATE_CONFIRMED", raising=False)
    receipt = tmp_path / "accepted.json"
    receipt.write_text(json.dumps(RECEIPT))
    assert pn.main(["--receipt", str(receipt)]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out == {"step": "public_numbers", "status": "failed",
                   "error_code": "private_store_required"}


# --- GET /api/coverage --------------------------------------------------------

def _endpoint(monkeypatch, read):
    from backend.routers import stats as stats_mod
    monkeypatch.setattr(stats_mod, "_coverage_cache", {"at": 0.0, "value": None})
    monkeypatch.setattr(stats_mod, "_read_coverage", read)
    monkeypatch.setattr(stats_mod, "_read_previous_week", lambda latest: {"status": "none"})
    return stats_mod


def test_coverage_serves_the_validated_record_from_cache(monkeypatch):
    calls = {"n": 0}

    def read():
        calls["n"] += 1
        return record()

    stats_mod = _endpoint(monkeypatch, read)
    first = asyncio.run(stats_mod.coverage())
    assert asyncio.run(stats_mod.coverage()) == first and calls["n"] == 1
    assert first["visit_ready_coverage"] == "national"
    # last week's figure sits beside the record; the record itself is unchanged
    assert first["previous_week"] == {"status": "none"}
    assert schema.validate({k: v for k, v in first.items() if k != "previous_week"})


def test_coverage_absent_is_404_not_zero(monkeypatch):
    from backend.scrapers_v2.r2 import R2NotFound

    def read():
        raise R2NotFound("absent")

    stats_mod = _endpoint(monkeypatch, read)
    with pytest.raises(HTTPException) as err:
        asyncio.run(stats_mod.coverage())
    assert err.value.status_code == 404


def test_coverage_invalid_object_is_503_and_never_relayed(monkeypatch):
    from backend.routers import stats as stats_mod
    from backend.scrapers_v2 import r2

    bad = json.dumps({**record(), "rows": [{"phone": "650-555-0100"}]}).encode()
    monkeypatch.setattr(r2.R2Client, "get_html", lambda self, key: bad)
    monkeypatch.setattr(stats_mod, "_coverage_cache", {"at": 0.0, "value": None})
    with pytest.raises(HTTPException) as err:
        asyncio.run(stats_mod.coverage())
    assert err.value.status_code == 503 and "650" not in str(err.value.detail)


def test_coverage_reads_the_latest_key(monkeypatch):
    from backend.routers import stats as stats_mod
    from backend.scrapers_v2 import r2

    seen = []
    body = json.dumps(record()).encode()

    def get(self, key):
        seen.append(key)
        return body

    monkeypatch.setattr(r2.R2Client, "get_html", get)
    assert stats_mod._read_coverage()["run_id"] == RUN
    assert seen == [schema.LATEST_KEY]


# --- change since last week (#125) ---------------------------------------------

def _run(run_id, taken, visit_ready=103, coverage="national"):
    funnel = [(scope, *counts[:-1], visit_ready if scope == "national" else counts[-1])
              for scope, *counts in FUNNEL]
    rec = pn.build_record({**RECEIPT, "run_id": run_id, "taken_at": taken,
                           "as_of_date": taken[:10]}, funnel, CITY, LANGS, load_metros(), now=NOW)
    return schema.validate({**rec, "visit_ready_coverage": coverage})


LATEST = _run("a" * 32, "2026-12-14T11:30:00+00:00", visit_ready=110)


def test_previous_week_takes_the_newest_run_six_to_thirteen_days_back():
    earlier = [_run("b" * 32, "2026-12-07T11:00:00+00:00", 100),   # 7 days: in the window
               _run("c" * 32, "2026-12-06T11:00:00+00:00", 90),    # 8 days: older
               _run("d" * 32, "2026-12-12T11:00:00+00:00", 108),   # 2 days: not last week
               _run("e" * 32, "2026-11-20T11:00:00+00:00", 50)]    # 24 days: too old
    prev = schema.previous_week(LATEST, earlier)
    assert prev == {"status": "found", "run_id": "b" * 32, "as_of_date": "2026-12-07",
                    "snapshot_taken_at": "2026-12-07T11:00:00+00:00", "visit_ready": 100,
                    "visit_ready_coverage": "national"}


def test_previous_week_reports_coverage_changed_instead_of_growth():
    ca_only = _run("b" * 32, "2026-12-07T11:00:00+00:00", 105, coverage="california_only")
    national_now = _run("a" * 32, "2026-12-14T11:30:00+00:00", 5953, coverage="national")
    prev = schema.previous_week(national_now, [ca_only])
    assert prev == {"status": "coverage_changed", "run_id": "b" * 32,
                    "as_of_date": "2026-12-07",
                    "snapshot_taken_at": "2026-12-07T11:00:00+00:00",
                    "visit_ready_coverage": "california_only"}
    assert "visit_ready" not in prev
    # Once a national run exists in the window alongside an older CA-only run,
    # the same-coverage run wins.
    nat_earlier = _run("c" * 32, "2026-12-06T11:00:00+00:00", 5900, coverage="national")
    prev2 = schema.previous_week(national_now, [ca_only, nat_earlier])
    assert prev2["status"] == "found" and prev2["visit_ready"] == 5900


def test_previous_week_is_none_without_a_run_in_the_window():
    assert schema.previous_week(LATEST, []) == {"status": "none"}
    assert schema.previous_week(LATEST, [LATEST, _run("d" * 32, "2026-12-12T11:00:00+00:00")]) == \
        {"status": "none"}
    assert schema.previous_week(LATEST, [_run("e" * 32, "2026-11-20T11:00:00+00:00")]) == {"status": "none"}


class _Listing:
    def __init__(self, objects, truncated=False):
        self.objects, self.truncated, self.calls = objects, truncated, []

    def list_objects_v2(self, **kwargs):
        self.calls.append(kwargs)
        return {"IsTruncated": self.truncated,
                "Contents": [{"Key": k, "LastModified": m} for k, m, _ in self.objects]}


def _r2_with(monkeypatch, listing):
    from backend.scrapers_v2 import r2
    bodies = {k: json.dumps(rec).encode() if isinstance(rec, dict) else rec
              for k, _, rec in listing.objects}
    reads = []

    def get(self, key):
        reads.append(key)
        return bodies[key]

    monkeypatch.setattr(r2.R2Client, "_ensure", lambda self: listing)
    monkeypatch.setattr(r2.R2Client, "get_html", get)
    return reads


def _key(record):
    return f"{schema.RUNS_PREFIX}{record['run_id']}.json"


def _at(iso):
    return datetime.fromisoformat(iso)


def test_read_previous_week_lists_runs_and_skips_objects_older_than_the_window(monkeypatch):
    from backend.routers import stats as stats_mod
    week = _run("b" * 32, "2026-12-07T11:00:00+00:00", 100)
    ancient = _run("e" * 32, "2026-11-01T11:00:00+00:00", 10)
    listing = _Listing([(_key(LATEST), _at("2026-12-14T12:00:00+00:00"), LATEST),
                        (_key(week), _at("2026-12-07T12:00:00+00:00"), week),
                        (_key(ancient), _at("2026-11-01T12:00:00+00:00"), ancient)])
    reads = _r2_with(monkeypatch, listing)
    prev = stats_mod._read_previous_week(LATEST)
    assert prev["status"] == "found" and prev["visit_ready"] == 100
    assert reads == [_key(week)]  # neither the latest run nor one modified before the window
    assert listing.calls[0]["Prefix"] == schema.RUNS_PREFIX


@pytest.mark.parametrize("damage", ["truncated", "invalid", "too_many", "no_store"])
def test_read_previous_week_is_unavailable_never_a_guess(monkeypatch, damage):
    from backend.routers import stats as stats_mod
    week = _run("b" * 32, "2026-12-07T11:00:00+00:00", 100)
    objects = [(_key(week), _at("2026-12-07T12:00:00+00:00"), week)]
    if damage == "invalid":
        objects.append((schema.RUNS_PREFIX + "f" * 32 + ".json", _at("2026-12-08T12:00:00+00:00"),
                        json.dumps({**week, "rows": [{"phone": "650-555-0100"}]}).encode()))
    if damage == "too_many":
        objects += [(f"{schema.RUNS_PREFIX}{i:032x}.json", _at("2026-12-10T12:00:00+00:00"), week)
                    for i in range(schema.MAX_PREVIOUS_READS)]
    listing = _Listing(objects, truncated=damage == "truncated")
    _r2_with(monkeypatch, listing)
    if damage == "no_store":
        from backend.scrapers_v2 import r2
        monkeypatch.setattr(r2.R2Client, "_ensure", lambda self: (_ for _ in ()).throw(r2.R2Error("x")))
    assert stats_mod._read_previous_week(LATEST) == {"status": "unavailable"}


def test_coverage_still_serves_the_record_when_last_week_is_unavailable(monkeypatch):
    from backend.routers import stats as stats_mod
    monkeypatch.setattr(stats_mod, "_coverage_cache", {"at": 0.0, "value": None})
    monkeypatch.setattr(stats_mod, "_read_coverage", lambda: LATEST)
    monkeypatch.setattr(stats_mod, "_read_previous_week", lambda latest: {"status": "unavailable"})
    body = asyncio.run(stats_mod.coverage())
    assert body["run_id"] == LATEST["run_id"] and body["previous_week"] == {"status": "unavailable"}
