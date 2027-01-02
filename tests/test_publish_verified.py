"""scripts/publish_verified.py write rules (synthetic rows)."""
from scripts.publish_verified import CHURCH_FIELDS, plan_fields, summarize

FIELDS = ["address", "city", "state", "phone", "website", "latitude", "kids_program"]


def test_fill_blanks_and_replace_differences_only():
    current = {"address": "", "phone": "(650) 555-0100", "website": "https://old.example.org", "latitude": 37.5}
    desired = {"address": "100 Main St", "city": "San Mateo", "state": "CA",
               "phone": "(650)  555-0100", "website": "https://grace.example.org",
               "latitude": 37.5000001, "kids_program": "Sunday school"}
    plan = {f: (a, o, n) for f, a, o, n in plan_fields(current, desired, FIELDS)}
    assert plan["address"][0] == "fill" and plan["kids_program"][0] == "fill"
    assert plan["city"][0] == "fill" and plan["state"][0] == "fill"
    assert plan["website"] == ("replace", "https://old.example.org", "https://grace.example.org")
    assert "phone" not in plan  # same value, spacing aside
    assert "latitude" not in plan  # same point within 1e-6


def test_never_blanks_a_field():
    assert plan_fields({"phone": "(650) 555-0100"}, {"phone": None}, ["phone"]) == []
    assert plan_fields({"phone": "(650) 555-0100"}, {"phone": "  "}, ["phone"]) == []


def test_never_writes_facebook_into_website():
    assert plan_fields({}, {"website": "https://www.facebook.com/grace"}, ["website"]) == []


def test_a_new_congregation_fills_every_field():
    plan = plan_fields(None, {"address": "1 A St", "city": "Town", "state": "CA", "phone": "x"},
                       ["address", "city", "state", "phone"])
    assert [(f, a) for f, a, _, _ in plan] == [
        ("address", "fill"), ("city", "fill"), ("state", "fill"), ("phone", "fill")]


def test_an_address_change_carries_a_different_city_and_state_together():
    current = {"address": "1 Old St", "city": "Old Town", "state": "CA", "zip_code": "94000"}
    desired = {"address": "2 New St", "city": "New Town", "state": "NV", "zip_code": "89000"}
    changes = plan_fields(current, desired, CHURCH_FIELDS)
    assert changes == [
        ("address", "replace", "1 Old St", "2 New St"),
        ("city", "replace", "Old Town", "New Town"),
        ("state", "replace", "CA", "NV"),
        ("zip_code", "replace", "94000", "89000"),
    ]


def test_an_address_change_without_a_source_city_holds_the_whole_row():
    current = {"address": "1 Old St", "city": "Old Town", "state": "CA",
               "phone": "(650) 555-0100"}
    desired = {"address": "2 New St", "city": None, "state": "NV", "phone": "(650) 555-0199"}
    assert plan_fields(current, desired, CHURCH_FIELDS) == []
    desired["city"] = "  "
    assert plan_fields(current, desired, CHURCH_FIELDS) == []


def test_city_and_state_do_not_change_without_an_address_change():
    current = {"address": "1 Old St", "city": "Old Town", "state": "CA"}
    desired = {"address": "1 Old St", "city": "New Town", "state": "NV"}
    assert plan_fields(current, desired, CHURCH_FIELDS) == []


def test_summary_counts_by_kind_field_and_action():
    plan = [{"kind": "insert", "changes": [("name", "fill", None, "Grace")]},
            {"kind": "update", "changes": [("phone", "replace", "1", "2"), ("address", "fill", None, "x")]}]
    text = summarize(plan)
    assert "churches to update: 1; new congregations to insert: 1" in text
    assert "update phone" in " ".join(text.split()) and "replace 1" in " ".join(text.split())


def test_formatting_only_differences_are_not_rewritten():
    current = {"phone": "+1-510-339-2200", "website": "https://redemptionsf.com", "facebook_url": "http://facebook.com/grace"}
    desired = {"phone": "(510) 339-2200", "website": "https://www.redemptionsf.com/", "facebook_url": "https://www.facebook.com/grace/"}
    assert plan_fields(current, desired, ["phone", "website", "facebook_url"]) == []
    changed = plan_fields({"phone": "(510) 451-9608"}, {"phone": "(415) 346-6466"}, ["phone"])
    assert [(f, a) for f, a, _, _ in changed] == [("phone", "replace")]


def test_private_diff_directory(tmp_path, monkeypatch):
    from scripts import publish_verified as publisher
    monkeypatch.setattr(publisher, 'EXPORTS', tmp_path / 'state')
    plan = [{'kind': 'update', 'subject': '1', 'church_id': 1,
             'changes': [('phone', 'fill', None, 'PRIVATE')]}]
    path = publisher.write_diff(plan, 'fixture', tmp_path / 'private')
    assert 'PRIVATE' in path.read_text()
    assert path.stat().st_mode & 0o777 == 0o600
    assert not publisher.EXPORTS.exists()


def test_diff_shows_city_and_state_with_the_address_change(tmp_path):
    from scripts import publish_verified as publisher
    plan = [{'kind': 'update', 'subject': '1', 'church_id': 1,
             'changes': [('address', 'replace', '1 Old St', '2 New St'),
                         ('city', 'replace', 'Old Town', 'New Town'),
                         ('state', 'replace', 'CA', 'NV')]}]
    path = publisher.write_diff(plan, 'fixture-city', tmp_path / 'private')
    text = path.read_text(encoding='utf-8')
    for field, old, new in (('address', '1 Old St', '2 New St'),
                            ('city', 'Old Town', 'New Town'),
                            ('state', 'CA', 'NV')):
        assert f',{field},replace,{old},{new}' in text


def test_apply_and_revert_restore_address_city_and_state_together():
    import os
    import uuid
    import pytest
    import psycopg
    from scripts import publish_verified as publisher
    if not os.environ.get('DATABASE_URL'):
        pytest.skip('isolated Postgres DATABASE_URL required')
    url = os.environ['DATABASE_URL']
    assert 'test' in url
    run_id = f"city-fixture-{uuid.uuid4().hex[:12]}"
    with psycopg.connect(url, autocommit=True, prepare_threshold=None) as prod:
        church_id = prod.execute(
            "INSERT INTO churches (name, address, city, state, source) "
            "VALUES ('City fixture', '1 Old St', 'Old Town', 'CA', 'osm') RETURNING church_id"
        ).fetchone()[0]
        try:
            plan = [{'kind': 'update', 'church_id': church_id, 'subject': str(church_id),
                     'row': {'address_source_url': None, 'checked_at': None},
                     'current': {},
                     'changes': [('address', 'replace', '1 Old St', '2 New St'),
                                 ('city', 'replace', 'Old Town', 'New Town'),
                                 ('state', 'replace', 'CA', 'NV')]}]
            assert publisher.apply(prod, plan, run_id)['updated'] == 1
            assert prod.execute("SELECT address, city, state FROM churches WHERE church_id = %s",
                                (church_id,)).fetchone() == ('2 New St', 'New Town', 'NV')
            logged = prod.execute("SELECT field FROM publish_log WHERE run_id = %s AND action = 'update' "
                                  "ORDER BY id", (run_id,)).fetchall()
            assert [r[0] for r in logged] == ['address', 'city', 'state']
            assert publisher.revert(prod, run_id)['restored'] == 3
            assert prod.execute("SELECT address, city, state FROM churches WHERE church_id = %s",
                                (church_id,)).fetchone() == ('1 Old St', 'Old Town', 'CA')
        finally:
            prod.execute("DELETE FROM publish_log WHERE run_id = %s", (run_id,))
            prod.execute("DELETE FROM churches WHERE church_id = %s", (church_id,))


def test_schema_same_name_view_cannot_mask_missing_column():
    import os
    import pytest
    import psycopg
    from scripts.publish_verified import check_schema
    if not os.environ.get('DATABASE_URL'):
        pytest.skip('isolated Postgres DATABASE_URL required')
    with psycopg.connect(os.environ['DATABASE_URL']) as con:
        # Transactional fixture; no destructive migration or existing view changes.
        con.execute('CREATE SCHEMA publisher_schema_fixture')
        con.execute('CREATE VIEW publisher_schema_fixture.churches AS SELECT kids_program FROM public.churches')
        con.execute('ALTER TABLE public.churches RENAME COLUMN kids_program TO fixture_missing_kids')
        # View output retains kids_program, precisely reproducing the old false pass.
        assert con.execute("SELECT column_name FROM information_schema.columns WHERE table_name='churches' AND column_name='kids_program'").fetchone()
        with pytest.raises(SystemExit, match='kids_program'):
            check_schema(con)
        con.rollback()


def test_rls_that_hides_rows_stops_the_plan():
    """Production enables RLS on churches and publish_log. A role without a matching
    SELECT policy reads zero rows silently, so build_plan would re-insert every
    published congregation, and a hidden revert would let the gate pass a run it
    must hold. Review of #84: a hidden log cannot be caught by counting the log."""
    import os
    import pytest
    import psycopg
    from scripts.publish_verified import check_visibility
    if not os.environ.get('DATABASE_URL'):
        pytest.skip('isolated Postgres DATABASE_URL required')
    with psycopg.connect(os.environ['DATABASE_URL']) as con:
        # One transaction, rolled back: role, RLS flags, policies and rows all vanish.
        con.execute("INSERT INTO churches (name, source) VALUES ('Directory fixture', 'osm')")
        muse = con.execute("INSERT INTO churches (name, source, external_id) VALUES ('Muse fixture', 'muse', "
                           "'rls-fixture') RETURNING church_id").fetchone()[0]
        con.execute("INSERT INTO publish_log (run_id, church_id, field, action) VALUES "
                    "('rls-fixture', %s, '*', 'insert')", (muse,))
        con.execute('CREATE ROLE rls_fixture_reader NOLOGIN')
        con.execute('GRANT SELECT ON churches, publish_log TO rls_fixture_reader')
        con.execute('ALTER TABLE churches ENABLE ROW LEVEL SECURITY')
        con.execute('ALTER TABLE publish_log ENABLE ROW LEVEL SECURITY')

        def check_as_reader():
            con.execute('SET LOCAL ROLE rls_fixture_reader')
            try:
                check_visibility(con)
            finally:
                con.execute('RESET ROLE')

        def policy(sql):
            con.execute(sql.replace('ROLE', 'rls_fixture_reader'))

        # No policy at all: every read is empty.
        with pytest.raises(SystemExit, match='churches'):
            check_as_reader()
        # Directory visible, published rows hidden.
        policy("CREATE POLICY dir ON churches FOR SELECT TO ROLE USING (source IS DISTINCT FROM 'muse')")
        policy('CREATE POLICY log ON publish_log FOR SELECT TO ROLE USING (true)')
        with pytest.raises(SystemExit, match='churches'):
            check_as_reader()
        # Churches complete, but the log (with its inserts and reverts) hidden.
        policy('CREATE POLICY everything ON churches FOR SELECT TO ROLE USING (true)')
        con.execute('DROP POLICY log ON publish_log')
        with pytest.raises(SystemExit, match='publish_log'):
            check_as_reader()
        policy('CREATE POLICY log ON publish_log FOR SELECT TO ROLE USING (true)')
        check_as_reader()
        # A restrictive policy can hide rows a permissive USING (true) admits.
        policy("CREATE POLICY narrow ON publish_log AS RESTRICTIVE FOR SELECT TO ROLE USING (action <> 'revert')")
        with pytest.raises(SystemExit, match='publish_log'):
            check_as_reader()
        con.rollback()

def test_each_written_fact_uses_its_own_check_date():
    from scripts import publish_verified as publisher
    row = {
        "checked_at": "2026-12-01T00:00:00Z",
        "status_checked_at": "2026-09-01T00:00:00Z",
        "address_checked_at": "2026-09-01T00:00:00Z",
        "phone_checked_at": "2026-12-01T00:00:00Z",
        "status_source_url": "https://one.example/events",
    }
    # A carried address keeps its old date; a new phone uses its new date.
    assert publisher._verified_at(row, {"address"}) == "2026-09-01T00:00:00Z"
    assert publisher._verified_at(row, {"phone"}) == "2026-12-01T00:00:00Z"
    assert publisher._verified_at(row, {"address", "phone"}) == "2026-12-01T00:00:00Z"
    assert publisher._group_checked_at(row, "address") == "2026-09-01T00:00:00Z"
    assert publisher._group_checked_at(row, "phone") == "2026-12-01T00:00:00Z"
    # Explicitly blank per-group date (unreliable old check) does not inherit a newer row date.
    unreliable = {**row, "address_checked_at": "", "status_source_url": ""}
    assert publisher._group_checked_at(unreliable, "address") is None
    assert publisher._verified_at(unreliable, {"address"}) is None

    recorded = []

    class FakeCursor:
        def execute(self, sql, params):
            recorded.append(params)

    full = {**row, "address_source_url": "https://one.example/contact", "address_source_type": "own_site",
            "phone_source_url": "https://one.example/phone", "phone_source_type": "own_site",
            "status_source_type": "own_site"}
    publisher._sources(FakeCursor(), "run-1", 42, full, {"address", "phone"})
    assert {p[1]: p[4] for p in recorded} == {
        "address": "2026-09-01T00:00:00Z",
        "phone": "2026-12-01T00:00:00Z",
        "active": "2026-09-01T00:00:00Z",
    }


def test_verified_at_uses_only_the_check_dates_of_written_facts():
    from scripts import publish_verified as publisher
    row = {
        "checked_at": "2026-12-01T00:00:00Z",
        "status_checked_at": "2026-12-01T00:00:00Z",
        "status_source_url": "https://one.example/events",
        "address_checked_at": "2026-09-01T00:00:00Z",
        "website_checked_at": "2026-12-01T00:00:00Z",
        "facebook_checked_at": "2026-09-01T00:00:00Z",
    }
    # A new status must not date a carried address that is the only field written.
    assert publisher._verified_at(row, {"address"}) == "2026-09-01T00:00:00Z"
    # An old Facebook page carries its own date, not the new website's date.
    assert publisher._verified_at(row, {"facebook_url"}) == "2026-09-01T00:00:00Z"
    assert publisher._verified_at(row, {"website"}) == "2026-12-01T00:00:00Z"
    assert publisher._verified_at(row, {"readiness_status"}) == "2026-12-01T00:00:00Z"


def test_held_address_row_still_clears_readiness():
    current = {"address": "1 Old St", "city": "Old Town", "state": "CA",
               "readiness_status": "visit_ready"}
    desired = {"address": "2 New St", "city": None, "state": "CA",
               "readiness_status": None}
    assert plan_fields(current, desired, CHURCH_FIELDS, clear_readiness=True) == [
        ("readiness_status", "clear", "visit_ready", None)
    ]
