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


def record(**receipt):
    return pn.build_record({**RECEIPT, **receipt}, FUNNEL, CITY, LANGS, load_metros(), now=NOW)


def test_record_is_counts_only_and_labelled_california_only():
    r = record()
    assert r["visit_ready_coverage"] == "california_only"
    assert r["snapshot_taken_at"] == RECEIPT["taken_at"] and r["run_id"] == RUN
    national = next(x for x in r["funnel"] if x["geo_scope"] == "national")
    assert national == {"geo_scope": "national", "records": 134987, "in_scope": 120000,
                        "verified_active": 900, "verified_address": 700,
                        "coords_ok": 130000, "visit_ready": 103}
    text = json.dumps(r)
    # No phone, URL, row identifiers or receipt internals reach the public record.
    assert not re.search(r"\d{3}[-. ]\d{3}[-. ]\d{4}", text)
    assert "http" not in text and "seed_sha256" not in text and "identity" not in text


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
    lambda r: r.update(visit_ready_coverage="national"),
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
    return stats_mod


def test_coverage_serves_the_validated_record_from_cache(monkeypatch):
    calls = {"n": 0}

    def read():
        calls["n"] += 1
        return record()

    stats_mod = _endpoint(monkeypatch, read)
    first = asyncio.run(stats_mod.coverage())
    assert asyncio.run(stats_mod.coverage()) == first and calls["n"] == 1
    assert first["visit_ready_coverage"] == "california_only"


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
