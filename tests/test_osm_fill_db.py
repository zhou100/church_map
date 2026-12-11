"""OSM fill write path against real Postgres (#133, migration 0011).

Fills only empty fields, logs provenance in the same statement, attributes a
field only while it still holds the OSM value, and reverts only unchanged
values. Rows are committed (the async API read needs to see them) and removed
in teardown.
"""
from __future__ import annotations

import asyncio
import os

import psycopg
import pytest

from backend.db.osm_fill import OsmFillRepository

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"),
                                reason="isolated Postgres DATABASE_URL required")

RUN = "osm-test-run"


def fill(church_id, field, value, **extra):
    return {"church_id": church_id, "field": field, "value": value, "osm_type": "way", "osm_id": 4242,
            "osm_version": 7, "osm_timestamp": "2026-01-02T03:04:05Z",
            "extract_timestamp": "2026-12-09T21:20:55Z", "osm_tag": extra.pop("tag", field),
            "match_method": "spatial", "match_confidence": 0.93, **extra}


@pytest.fixture
def con():
    with psycopg.connect(os.environ["DATABASE_URL"]) as c:
        ids = []
        yield c, ids
        c.rollback()
        if ids:
            c.execute("DELETE FROM osm_fills WHERE church_id = ANY(%s)", (ids,))
            c.execute("DELETE FROM churches WHERE church_id = ANY(%s)", (ids,))
            c.commit()


def insert(c, ids, **cols):
    cols = {"name": "OSM fixture church", "source": "osm", **cols}
    cid = c.execute(f"INSERT INTO churches ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})"
                    " RETURNING church_id", list(cols.values())).fetchone()[0]
    ids.append(cid)
    return cid


def osm_profile(church_id):
    from psycopg import AsyncConnection
    from backend.db.repository import ChurchRepository

    async def go():
        acon = await AsyncConnection.connect(os.environ["DATABASE_URL"])
        try:
            return await ChurchRepository(acon).osm_profile(church_id)
        finally:
            await acon.close()
    return asyncio.run(go())


def test_osm_fills_has_rls_and_the_new_columns_exist(con):
    c, _ = con
    assert c.execute("SELECT relrowsecurity FROM pg_class WHERE oid = 'public.osm_fills'::regclass").fetchone()[0]
    cols = {r[0] for r in c.execute("SELECT column_name FROM information_schema.columns "
                                    "WHERE table_name = 'churches'").fetchall()}
    assert {"opening_hours", "wheelchair"} <= cols


def test_fills_only_empty_fields_with_provenance(con):
    c, ids = con
    cid = insert(c, ids, phone="215-555-9999", address="  ", wheelchair=None)
    repo = OsmFillRepository(c)
    assert repo.apply_fill(RUN, fill(cid, "phone", "+1 215 555 0100")) is False
    assert repo.apply_fill(RUN, fill(cid, "street", "12 Elm Street", tag="addr:street")) is True
    assert repo.apply_fill(RUN, fill(cid, "wheelchair", "yes")) is True
    # A second run cannot stack a fill on a field that already has an active one.
    assert repo.apply_fill("osm-other-run", fill(cid, "street", "99 Oak Street")) is False
    c.commit()
    row = c.execute("SELECT phone, address, wheelchair FROM churches WHERE church_id = %s", (cid,)).fetchone()
    assert row == ("215-555-9999", "12 Elm Street", "yes")
    log = c.execute("SELECT field, value, source, osm_type, osm_id, osm_version, osm_tag, match_method "
                    "FROM osm_fills WHERE church_id = %s ORDER BY field", (cid,)).fetchall()
    assert log == [("street", "12 Elm Street", "osm", "way", 4242, 7, "addr:street", "spatial"),
                   ("wheelchair", "yes", "osm", "way", 4242, 7, "wheelchair", "spatial")]
    assert repo.run_summary(RUN) == {"street": {"active": 1, "reverted": 0},
                                     "wheelchair": {"active": 1, "reverted": 0}}

    profile = osm_profile(cid)
    assert profile["wheelchair"] == "yes"
    assert set(profile["osm_sources"]) == {"street", "wheelchair"}
    assert profile["osm_sources"]["street"]["osm_id"] == 4242


def test_attribution_and_revert_respect_later_edits(con):
    c, ids = con
    cid = insert(c, ids)
    repo = OsmFillRepository(c)
    assert repo.apply_fill(RUN, fill(cid, "phone", "+1 215 555 0100"))
    assert repo.apply_fill(RUN, fill(cid, "service_times", "Su 10:00"))
    c.commit()
    # Someone corrects the phone after the run: no OSM credit, and revert keeps it.
    c.execute("UPDATE churches SET phone = '215-555-0199' WHERE church_id = %s", (cid,))
    c.commit()
    assert set(osm_profile(cid)["osm_sources"]) == {"service_times"}

    result = repo.revert_run(RUN)
    c.commit()
    assert result == {"phone": {"restored": 0, "kept_changed": 1},
                      "service_times": {"restored": 1, "kept_changed": 0}}
    row = c.execute("SELECT phone, service_times FROM churches WHERE church_id = %s", (cid,)).fetchone()
    assert row == ("215-555-0199", None)
    assert osm_profile(cid)["osm_sources"] is None
    assert repo.revert_run(RUN) == {}
    # After a revert the field may be filled again by a new run.
    assert repo.apply_fill("osm-second-run", fill(cid, "service_times", "Su 11:00"))
    c.commit()


def test_revert_restores_blank_and_whitespace_exactly(con):
    # A fill treats NULL, '' and blanks as empty; revert must put back exactly
    # that, not NULL for all three.
    c, ids = con
    cid = insert(c, ids, phone="", address="   ", service_times=None)
    repo = OsmFillRepository(c)
    assert repo.apply_fill(RUN, fill(cid, "phone", "+1 215 555 0100"))
    assert repo.apply_fill(RUN, fill(cid, "street", "12 Elm Street", tag="addr:street"))
    assert repo.apply_fill(RUN, fill(cid, "service_times", "Su 10:00"))
    c.commit()
    priors = dict(c.execute("SELECT field, prior_value FROM osm_fills WHERE church_id = %s",
                            (cid,)).fetchall())
    assert priors == {"phone": "", "street": "   ", "service_times": None}
    assert c.execute("SELECT phone, address, service_times FROM churches WHERE church_id = %s",
                     (cid,)).fetchone() == ("+1 215 555 0100", "12 Elm Street", "Su 10:00")

    result = repo.revert_run(RUN)
    c.commit()
    assert result == {f: {"restored": 1, "kept_changed": 0} for f in ("phone", "street", "service_times")}
    assert c.execute("SELECT phone, address, service_times FROM churches WHERE church_id = %s",
                     (cid,)).fetchone() == ("", "   ", None)


def test_current_values_reads_every_fillable_column(con):
    c, ids = con
    cid = insert(c, ids, phone="215-555-0100", wheelchair="no")
    values = OsmFillRepository(c).current_values([cid])[cid]
    assert values["phone"] == "215-555-0100" and values["wheelchair"] == "no"
    assert values["opening_hours"] is None and values["address"] is None


def test_unknown_field_is_rejected_before_sql(con):
    c, _ = con
    with pytest.raises(ValueError):
        OsmFillRepository(c).apply_fill(RUN, fill(1, "name", "x"))
