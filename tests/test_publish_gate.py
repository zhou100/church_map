from datetime import datetime, timezone
import math

import pytest
from scripts.publish_gate import evaluate, distance_m
from scripts.publish_approved import section
from muse_handoff.mac import intake_counts

NOW = datetime(2026, 11, 6, 8, tzinfo=timezone.utc)


class _FakeHealthClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class _FakeHealthResponse:
    def __init__(self, status_code, payload=None, *, invalid_json=False):
        self.status_code = status_code
        self._payload = payload
        self._invalid_json = invalid_json

    def json(self):
        if self._invalid_json:
            raise ValueError("invalid JSON body")
        return self._payload


def entry(i=1, **row):
    return {'kind': 'insert', 'subject': str(i), 'church_id': None,
            'changes': [('name', 'fill', None, 'Private Name')],
            'row': {'name': 'Private Name', 'address': f'{i} Main', 'city': 'City',
                    'state': 'CA', 'zip_code': '94000', 'possible_match_church_id': None,
                    'possible_match_candidate_id': None, 'match_confidence': 'high', **row}}


def gate(plan=None, **kw):
    args = dict(plan=[entry()] if plan is None else plan,
                run_results={'results': [{'status': 'success'}, {'status': 'pass'}]},
                as_of_date='2026-11-06', publish_log=[], health={'read_only': False},
                now=NOW)
    return evaluate(**(args | kw))


def test_fill_passes_and_replacement_blocks_whole_row():
    assert gate()['rows'][0]['decision'] == 'auto'
    p = entry()
    p['changes'].append(('phone', 'replace', 'old', 'new'))
    result = gate([p, entry(2)])
    assert [r['decision'] for r in result['rows']] == ['pending', 'auto']
    assert result['rows'][0]['changes'] == p['changes']


@pytest.mark.parametrize('size,expected', [(200, 'auto_eligible'), (201, 'pending')])
def test_auto_limit(size, expected):
    result = gate([entry(i) for i in range(size)])
    assert result['summary']['publish_gate'] == expected
    assert result['summary']['publish_pending_rows'] == (size if size > 200 else 0)


def test_limit_counts_only_row_eligible_subset():
    result = gate([entry(i) for i in range(200)] + [entry(300, match_confidence='low')])
    assert result['summary']['publish_auto_rows'] == 200
    assert 'auto_limit' not in result['run_reasons']


@pytest.mark.parametrize('override,reason', [
    ({'as_of_date': '2026-11-05'}, 'stale_as_of_date'),
    ({'run_results': {'results': [{'status': 'warn'}]}}, 'dbt_not_passed'),
    ({'run_results': {}}, 'dbt_not_passed'),
    ({'health': None}, 'health_unavailable'),
    ({'health': {'read_only': 'false'}}, 'health_unavailable'),
    ({'health': {'read_only': True}}, 'read_only'),
    ({'publish_log': [{'id': 1, 'action': 'insert'}, {'id': 2, 'action': 'revert'}]}, 'revert_since_publish'),
])
def test_run_conditions(override, reason):
    result = gate([entry(1), entry(2)], **override)
    assert all(reason in r['reasons'] and r['decision'] == 'pending' for r in result['rows'])
    assert gate()['summary']['publish_gate'] == 'auto_eligible'


def test_later_publication_and_pacific_midnight():
    assert gate(publish_log=[{'id': 1, 'action': 'revert'}, {'id': 2, 'action': 'update'}])['run_reasons'] == []
    assert gate(now=datetime(2026, 11, 6, 7, 59, tzinfo=timezone.utc))['run_reasons'] == ['stale_as_of_date']


@pytest.mark.parametrize('row,reason', [
    ({'possible_match_church_id': 1}, 'possible_match'),
    ({'possible_match_candidate_id': 'candidate'}, 'possible_match'),
    ({'match_confidence': 'low'}, 'low_match_confidence'),
])
def test_identity(row, reason):
    result = gate([entry(1, **row), entry(2)])
    assert reason in result['rows'][0]['reasons']
    assert result['rows'][1]['decision'] == 'auto'


def test_shared_address_blocks_both():
    result = gate([entry(1, name='One'), entry(2, address=' 1 MAIN ', name='Two'), entry(3)])
    assert [r['decision'] for r in result['rows']] == ['pending', 'pending', 'auto']
    assert all('shared_address' in r['reasons'] for r in result['rows'][:2])


def test_an_address_change_without_a_city_is_held_pending():
    p = entry()
    p['kind'] = 'update'
    p['church_id'] = 1
    p['subject'] = '1'
    p['row'] = {**p['row'], 'city': '', 'address': '2 New St'}
    p['changes'] = [('address', 'replace', '1 Old St', '2 New St')]
    row = gate([p])['rows'][0]
    assert row['decision'] == 'pending' and 'invalid_change' in row['reasons']


@pytest.mark.parametrize('meters', [50, 51])
def test_coordinate_boundary(meters):
    lat = math.degrees(meters / 6371000)
    assert distance_m((0, 0), (lat, 0)) == pytest.approx(meters)
    p = entry()
    p['kind'] = 'update'
    p['current'] = {'latitude': 0, 'longitude': 0}
    p['changes'] = [('latitude', 'replace', 0, lat)]
    result = gate([p])['rows'][0]
    assert result['decision'] == 'pending' and 'replace' in result['reasons']
    assert ('coordinate_move_gt_50m' in result['reasons']) == (meters > 50)


@pytest.mark.parametrize("first_failure", ["timeout", "connection"])
def test_fetch_health_retries_slow_start_then_returns_ok(monkeypatch, first_failure):
    import requests
    from scripts import publish_gate as g

    clock = _FakeHealthClock()
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        if len(calls) == 1:
            clock.now += kwargs["timeout"]
            error = requests.Timeout if first_failure == "timeout" else requests.ConnectionError
            raise error("production API is waking up")
        clock.now += 1
        return _FakeHealthResponse(200, {"read_only": False})

    monkeypatch.setattr(g, "time", clock, raising=False)
    monkeypatch.setattr(requests, "get", fake_get)

    assert g.fetch_health("https://api.example/") == {"read_only": False}
    assert len(calls) == 2
    assert calls[0][0] == "https://api.example/api/health"
    assert clock.sleeps == [g.HEALTH_RETRY_PAUSE_SECONDS]
    for _, kwargs in calls:
        assert set(kwargs) == {"timeout", "allow_redirects"}
        assert kwargs["allow_redirects"] is False
        assert kwargs["timeout"] <= g.HEALTH_TIMEOUT_SECONDS


@pytest.mark.parametrize("status", [502, 503, 504])
def test_fetch_health_retries_transient_status_then_returns_ok(monkeypatch, status):
    import requests
    from scripts import publish_gate as g

    clock = _FakeHealthClock()
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        clock.now += 1
        if len(calls) == 1:
            return _FakeHealthResponse(status)
        return _FakeHealthResponse(200, {"read_only": False})

    monkeypatch.setattr(g, "time", clock, raising=False)
    monkeypatch.setattr(requests, "get", fake_get)

    assert g.fetch_health("https://api.example") == {"read_only": False}
    assert len(calls) == 2
    assert clock.sleeps == [g.HEALTH_RETRY_PAUSE_SECONDS]


def test_fetch_health_never_ok_gives_up_at_deadline(monkeypatch):
    import requests
    from scripts import publish_gate as g

    clock = _FakeHealthClock()
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        clock.now += 1
        return _FakeHealthResponse(503)

    monkeypatch.setattr(g, "time", clock, raising=False)
    monkeypatch.setattr(requests, "get", fake_get)

    assert g.fetch_health("https://api.example") is None
    assert len(calls) > 1
    assert clock.now == pytest.approx(g.HEALTH_DEADLINE_SECONDS)


def test_fetch_health_returns_read_only_true_without_retry(monkeypatch):
    import requests
    from scripts import publish_gate as g

    clock = _FakeHealthClock()
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return _FakeHealthResponse(200, {"read_only": True})

    monkeypatch.setattr(g, "time", clock, raising=False)
    monkeypatch.setattr(requests, "get", fake_get)

    assert g.fetch_health("https://api.example") == {"read_only": True}
    assert len(calls) == 1
    assert clock.sleeps == []


@pytest.mark.parametrize("status,payload,invalid_json", [
    (404, None, False),
    (400, None, False),
    (200, {"read_only": "false"}, False),
    (200, {}, False),
    (200, None, True),
])
def test_fetch_health_non_retryable_response_returns_none_at_once(
        monkeypatch, status, payload, invalid_json):
    import requests
    from scripts import publish_gate as g

    clock = _FakeHealthClock()
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return _FakeHealthResponse(status, payload, invalid_json=invalid_json)

    monkeypatch.setattr(g, "time", clock, raising=False)
    monkeypatch.setattr(requests, "get", fake_get)

    assert g.fetch_health("https://api.example") is None
    assert len(calls) == 1
    assert clock.sleeps == []


@pytest.mark.parametrize("base_url", ["", "   ", None])
def test_fetch_health_empty_base_url_returns_none_without_request(monkeypatch, base_url):
    import requests
    from scripts import publish_gate as g

    clock = _FakeHealthClock()
    calls = []

    def fake_get(*args, **kwargs):
        calls.append((args, kwargs))
        return _FakeHealthResponse(200, {"read_only": False})

    monkeypatch.setattr(g, "time", clock, raising=False)
    monkeypatch.setattr(requests, "get", fake_get)

    assert g.fetch_health(base_url) is None
    assert calls == []
    assert clock.sleeps == []


def test_health_failure_closed(monkeypatch):
    import requests
    from scripts import publish_gate as g
    clock = _FakeHealthClock()
    calls = []

    def fail(*args, **kwargs):
        calls.append(kwargs)
        clock.now += kwargs["timeout"]
        raise requests.Timeout('private URL and credentials')

    monkeypatch.setattr(g, "time", clock, raising=False)
    monkeypatch.setattr(requests, 'get', fail)
    health = g.fetch_health('https://private.example')
    assert health is None
    assert len(calls) > 1
    assert clock.now == pytest.approx(g.HEALTH_DEADLINE_SECONDS)
    assert gate(health=health)['run_reasons'] == ['health_unavailable']


def test_dry_run_fetches_health_before_opening_database_transactions(tmp_path, monkeypatch):
    import json
    import psycopg
    from scripts import publish_gate as g

    receipt, results = tmp_path / "receipt.json", tmp_path / "run_results.json"
    receipt.write_text(json.dumps({"as_of_date": "2026-11-06"}))
    results.write_text(json.dumps({"results": [{"status": "pass"}]}))
    events = []

    def fake_health(url):
        events.append(("health", url))
        return {"read_only": False}

    def fake_connect(*args, **kwargs):
        events.append(("connect", args[0] if args else kwargs.get("conninfo")))
        raise RuntimeError("stop before database work")

    monkeypatch.setenv("ANALYTICS_DATABASE_URL", "postgresql://example/analytics")
    monkeypatch.setenv("PUBLISH_DATABASE_URL", "postgresql://example/publish")
    monkeypatch.setenv("BACKEND_URL", "https://api.example")
    monkeypatch.setattr(g, "fetch_health", fake_health)
    monkeypatch.setattr(psycopg, "connect", fake_connect)

    with pytest.raises(RuntimeError, match="stop before database work"):
        g.dry_run(tmp_path / "private", receipt, results)
    assert events[0] == ("health", "https://api.example")


def test_real_readonly_dry_run_private_evidence(tmp_path, monkeypatch, capsys):
    import csv
    import json
    import os
    import psycopg
    from scripts import publish_gate as g
    if not os.environ.get('DATABASE_URL'):
        pytest.skip('isolated Postgres DATABASE_URL required')
    url = os.environ['DATABASE_URL']
    assert '127.0.0.1:55493/churchmap_publisher_test' in url or 'test' in url
    with psycopg.connect(url, autocommit=True) as con:
        # All fixtures are isolated; refuse to reuse any real analytics schema.
        con.execute('CREATE SCHEMA analytics')
        # check_visibility refuses an empty directory, which production never is.
        directory_id = con.execute("INSERT INTO churches (name, source) VALUES ('Gate directory fixture', 'osm') "
                                   "RETURNING church_id").fetchone()[0]
        try:
            con.execute('CREATE TABLE analytics.mart_publish_churches (church_id bigint)')
            con.execute('CREATE TABLE analytics.mart_publish_new (external_id text, name text, address text, '
                        'city text, state text)')
            con.execute("INSERT INTO analytics.mart_publish_new VALUES "
                        "('gate-private', 'Private Name', '1 Private Street', 'Private City', 'CA')")
            con.execute('CREATE TABLE analytics.stg_muse_results (church_id bigint, personal_phone_withheld text)')
            con.execute('CREATE TABLE analytics.stg_muse_candidates (candidate_id text, possible_match_church_id bigint, possible_match_candidate_id text, match_confidence text, personal_phone_withheld text)')
            con.execute("INSERT INTO analytics.stg_muse_candidates VALUES ('gate-private', NULL, NULL, 'high', 'no')")
            monkeypatch.setenv('PUBLISH_DATABASE_URL', url)
            monkeypatch.setenv('ANALYTICS_DATABASE_URL', url)
            monkeypatch.setattr(g, 'fetch_health', lambda _: None)
            receipt, results = tmp_path / 'receipt.json', tmp_path / 'run_results.json'
            receipt.write_text(json.dumps({'as_of_date': '2026-11-06'}))
            results.write_text(json.dumps({'results': [{'status': 'pass'}]}))
            directory = tmp_path / 'private'
            summary = g.dry_run(directory, receipt, results)
            assert summary['publish_gate'] == 'pending'
            assert summary['publish_reason_health_unavailable'] == 1
            assert not con.execute("SELECT 1 FROM churches WHERE external_id='gate-private'").fetchone()
            row_report = json.loads((directory / 'rows.json').read_text())
            diff = list(csv.DictReader(next(directory.glob('publish_diff_*.csv')).open()))
            assert len(diff) == len(row_report['rows'][0]['changes']) == 4
            assert [(r['field'], r['new_value']) for r in diff] == [(c[0], c[3]) for c in row_report['rows'][0]['changes']]
            assert capsys.readouterr().out == ''
        finally:
            con.execute('DROP SCHEMA analytics CASCADE')
            con.execute('DELETE FROM churches WHERE church_id = %s', (directory_id,))


@pytest.mark.parametrize('change', [
    ('scope_status', 'replace', 'in_scope', 'pending'),
    ('scope_status', 'replace', 'out_of_scope', 'duplicate'),
    ('scope_status', 'fill', None, 'out_of_scope'),
    ('scope_status', 'fill', None, 'duplicate'),
    ('scope_status', 'fill', None, 'not_a_congregation'),
    ('display_tradition', 'fill', None, 'Example Tradition'),
])
def test_d1_write_is_set_aside_and_the_rest_is_evaluated(change):
    p = entry()
    p.update(kind='update', church_id=1, subject='1')
    p['changes'] = [change]
    result = gate([p, entry(2)])
    assert result['run_reasons'] == []
    assert 'd1_write' in result['rows'][0]['reasons']
    assert result['rows'][0]['decision'] == 'pending'
    assert result['rows'][1]['decision'] == 'auto'
    assert result['summary']['publish_reason_d1_write'] == 1
    assert result['summary']['publish_auto_rows'] == 1
    assert result['summary']['publish_gate'] == 'auto_eligible'
    assert result['d1_held'] == [{'subject': '1', 'church_id': 1,
                                  'fields': [change[0]], 'reason': 'd1_write'}]
    assert gate()['summary']['publish_gate'] == 'auto_eligible'


@pytest.mark.parametrize('label', ['in_scope', 'in_scope_labeled', 'pending'])
def test_directory_visible_label_fill_stays_routine_section_e(label):
    p = entry()
    p.update(kind='update', church_id=1, subject='1')
    p['changes'] = [('scope_status', 'fill', None, label)]
    result = gate([p, entry(2)])
    row = result['rows'][0]
    assert result['run_reasons'] == []
    assert 'd1_write' not in row['reasons'] and row['decision'] == 'auto'
    assert result['summary']['publish_reason_d1_write'] == 0
    assert result['d1_held'] == []
    assert section(row, set()) == 'E'
    assert intake_counts._section(row, set()) == 'E'
    assert result['rows'][1]['decision'] == 'auto'


def test_visible_label_fill_counts_towards_the_fact_limit():
    def fill(i, label):
        p = entry()
        p.update(kind='update', church_id=i, subject=str(i))
        p['changes'] = [('scope_status', 'fill', None, label)]
        return p

    fills = [fill(i, 'in_scope_labeled') for i in range(200)]
    assert gate(fills)['summary']['publish_auto_rows'] == 200
    assert gate(fills)['summary']['publish_gate'] == 'auto_eligible'
    over = gate(fills + [fill(200, 'in_scope_labeled')])
    assert over['run_reasons'] == ['auto_limit']
    assert over['summary']['publish_auto_rows'] == 0
    # Pending fills stay exempt from the 200-row limit.
    pending = [fill(1000 + i, 'pending') for i in range(300)]
    mixed = gate(fills + pending)
    assert mixed['run_reasons'] == []
    assert mixed['summary']['publish_auto_rows'] == 500


@pytest.mark.parametrize('changes, reason', [
    ([('scope_status', 'fill', None, 'in_scope_labeled')], 'd1_write'),
    ([('scope_status', 'fill', None, 'pending')], 'd1_write'),
    ([('display_tradition', 'fill', None, 'Example Tradition')], 'd1_write'),
])
def test_new_churches_writing_d1_fields_stay_outside_routine_sections(changes, reason):
    p = entry()
    p['changes'] = changes
    result = gate([p])
    row = result['rows'][0]
    assert reason in row['reasons'] and row['decision'] == 'pending'
    assert section(row, set()) is None
    assert intake_counts._section(row, set()) == 'full_review'


def test_pending_fill_is_exempt_but_a_display_tradition_write_sets_the_row_aside():
    p = entry()
    p.update(kind='update', church_id=1, subject='1')
    p['changes'] = [('scope_status', 'fill', None, 'pending')]
    assert gate([p])['rows'][0]['decision'] == 'auto'
    p['changes'].append(('display_tradition', 'fill', None, 'Example Tradition'))
    result = gate([p, entry(2)])
    assert result['run_reasons'] == []
    assert 'd1_write' in result['rows'][0]['reasons']
    assert result['rows'][1]['decision'] == 'auto'
    assert result['d1_held'][0]['fields'] == ['display_tradition']
    # A routine visible-label fill next to a display_tradition write is still
    # set aside because of the tradition write.
    p['changes'] = [('scope_status', 'fill', None, 'in_scope_labeled'),
                    ('display_tradition', 'fill', None, 'Example Tradition')]
    both = gate([p, entry(2)])
    assert both['rows'][0]['decision'] == 'pending'
    assert both['d1_held'][0]['fields'] == ['display_tradition']


def test_direct_publisher_helper_sets_aside_d1_rows():
    from scripts import publish_verified as publisher
    pending_fill = {'kind': 'update', 'changes': [('scope_status', 'fill', None, 'pending')]}
    assert publisher.d1_held(pending_fill) is False
    directory_fill = {'kind': 'update', 'subject': '7', 'church_id': 7,
                      'changes': [('scope_status', 'fill', None, 'in_scope_labeled')]}
    assert publisher.d1_held(directory_fill) is False
    non_directory_fill = {'kind': 'update', 'subject': 'M-1', 'church_id': 7,
                          'changes': [('scope_status', 'fill', None, 'in_scope_labeled')]}
    assert publisher.d1_held(non_directory_fill) is True
    insert_fill = {'kind': 'insert', 'subject': 'ap-1', 'church_id': None,
                   'changes': [('scope_status', 'fill', None, 'in_scope_labeled')]}
    assert publisher.d1_held(insert_fill) is True
    assert publisher.d1_held({'kind': 'update', 'changes': [('scope_status', 'replace', 'a', 'pending')]})
    assert publisher.d1_held({'kind': 'update', 'changes': [('display_tradition', 'fill', None, 'X')]})
    assert publisher.d1_held({'kind': 'update', 'changes': [
        ('scope_status', 'fill', None, 'pending'), ('display_tradition', 'fill', None, 'X')]})


@pytest.mark.parametrize('withheld', ['yes', 'no', True, False, None])
def test_owner_phone_exception_does_not_veto(withheld):
    p = entry(personal_phone_withheld=withheld)
    p['changes'].append(('phone', 'fill', None, '6505550100'))
    assert gate([p])['summary']['publish_gate'] == 'auto_eligible'


def update_entry(i=1, **row):
    p = entry(i)
    p.update(kind='update', church_id=i, subject=str(i))
    p['row'] = {**p['row'], **row}
    p['current'] = {'latitude': 0, 'longitude': 0, 'city': row.get('city', 'City'),
                    'address': row.get('old_address', '1 Old St')}
    return p


def lat_for_meters(meters):
    return math.degrees(meters / 6371000)


def test_city_replace_with_address_fill_is_safe_only_with_pin_proof_and_confidence():
    for proof in ({'pin_check': 'matches'},
                  {'pin_check': 'unknown', 'proposed_pin_usable': True, 'proposed_pin_moves_m': 500}):
        p = update_entry(city='New City', **proof)
        p['changes'] = [('address', 'fill', None, '100 Main St'),
                        ('city', 'replace', 'Old City', 'New City')]
        row = gate([p])['rows'][0]
        assert row['decision'] == 'auto' and 'replace' not in row['reasons']
    bad = [
        ({'pin_check': 'unknown', 'proposed_pin_usable': True, 'proposed_pin_moves_m': 501}, 'pin >500m'),
        ({'pin_check': 'unknown'}, 'no pin proof'),
        ({'pin_check': 'matches', 'match_confidence': 'low'}, 'low confidence'),
    ]
    for extra, why in bad:
        p = update_entry(city='New City', **extra)
        p['changes'] = [('address', 'fill', None, '100 Main St'),
                        ('city', 'replace', 'Old City', 'New City')]
        assert 'replace' in gate([p])['rows'][0]['reasons'], why
    p = update_entry(pin_check='matches', city='New City')
    p['changes'] = [('city', 'replace', 'Old City', 'New City')]
    assert 'replace' in gate([p])['rows'][0]['reasons']


def test_house_number_completion_is_safe_only_on_the_same_street():
    p = update_entry()
    p['changes'] = [('address', 'replace', 'Main St', '123 Main Street')]
    assert gate([p])['rows'][0]['decision'] == 'auto'
    for old, new, why in [
        ('Main St', '123 Oak St', 'different street'),
        ('123 Main St', '456 Main St', 'old already had a number'),
        ('Main St', 'Main Street', 'no house number added'),
        ('Main St', '123 Main St', 'low confidence'),
    ]:
        p = update_entry(match_confidence='low' if why == 'low confidence' else 'high')
        p['changes'] = [('address', 'replace', old, new)]
        assert 'replace' in gate([p])['rows'][0]['reasons'], why


def test_house_number_completion_rejects_contradicting_directions_or_street_types():
    for old, new, why in [
        ('N Main St', '123 S Main St', 'direction contradiction'),
        ('North Main Street', '123 South Main Street', 'full direction contradiction'),
        ('N Main St', '123 N Main Ave', 'street type contradiction'),
        ('Main St', '123 Main Ave', 'street type contradiction'),
    ]:
        p = update_entry()
        p['changes'] = [('address', 'replace', old, new)]
        assert 'replace' in gate([p])['rows'][0]['reasons'], why
    for old, new, why in [
        ('N Main St', '123 N Main Street', 'same normalized direction/type'),
        ('N Main St', '123 Main St', 'direction missing on new side'),
        ('Main St', '123 N Main St', 'direction missing on old side'),
        ('Main', '123 Main St', 'street type missing on old side'),
        ('N Main', '123 Main St', 'type missing on new side'),
    ]:
        p = update_entry()
        p['changes'] = [('address', 'replace', old, new)]
        assert gate([p])['rows'][0]['decision'] == 'auto', why


def test_missing_replacement_evidence_fails_closed():
    p = update_entry()
    p['changes'] = [('website', 'replace', 'https://old.example/', 'https://new.example/')]
    assert 'replace' in gate([p])['rows'][0]['reasons']
    p = update_entry(website_verified=False, url_evidence='address_matches')
    p['changes'] = [('website', 'replace', 'https://old.example/', 'https://new.example/')]
    assert 'replace' in gate([p])['rows'][0]['reasons']
    p = update_entry(website_verified=None, url_evidence='')
    p['changes'] = [('website', 'replace', 'https://old.example/', 'https://new.example/')]
    assert 'replace' in gate([p])['rows'][0]['reasons']
    # P2: either city missing is not "same city".
    for row, current_city in (
            ({'city': ''}, ''),
            ({'city': 'Springfield', 'directory_city': '', 'muse_city': ''}, ''),
            ({'city': '', 'directory_city': 'Springfield', 'muse_city': ''}, 'Springfield')):
        p = update_entry(match_confidence='high', match_type='Exact', **row)
        p['current'] = {'latitude': 0, 'longitude': 0, 'city': current_city}
        d = lat_for_meters(2500)
        p['changes'] = [('latitude', 'replace', 0, d), ('longitude', 'replace', 0, 0)]
        result = gate([p])['rows'][0]
        assert result['decision'] == 'pending' and 'coordinate_move_gt_50m' in result['reasons'], (row, current_city)


def test_phone_and_website_replacements_need_own_site_verification_and_url_hygiene():
    p = update_entry(phone_source_type='own_site')
    p['changes'] = [('phone', 'replace', '650-555-0100', '650-555-0199')]
    assert gate([p])['rows'][0]['decision'] == 'auto'
    for source in ('denomination', 'other', 'fb_page', '', None):
        p = update_entry(phone_source_type=source)
        p['changes'] = [('phone', 'replace', '650-555-0100', '650-555-0199')]
        assert 'replace' in gate([p])['rows'][0]['reasons'], source
    p = update_entry()
    p['changes'] = [('phone', 'replace', '650-555-0100', '650-555-0199')]
    assert 'replace' in gate([p])['rows'][0]['reasons']

    p = update_entry(website_verified=True, url_evidence='address_matches')
    p['changes'] = [('website', 'replace', 'https://church.example/contact', 'https://church.example/visit')]
    assert gate([p])['rows'][0]['decision'] == 'auto'
    # A live-verified name-only URL is now an own-site verification too.
    p = update_entry(website_verified=True, url_evidence='name_only')
    p['changes'] = [('website', 'replace', 'https://old.example/', 'https://new.example/')]
    assert gate([p])['rows'][0]['decision'] == 'auto'
    for old, new, why in [
        ('https://church.example/', 'https://church.example/staff', 'root to staff'),
        ('https://church.example/', 'https://church.example/events/2026', 'root to events'),
        ('https://church.example/', 'https://church.example/calendar', 'root to calendar'),
        ('https://church.example/', 'https://church.example/about', 'root to any subpage'),
    ]:
        p = update_entry(website_verified=True, url_evidence='address_matches')
        p['changes'] = [('website', 'replace', old, new)]
        assert 'replace' in gate([p])['rows'][0]['reasons'], why
    p = update_entry(website_verified=False, url_evidence='name_only')
    p['changes'] = [('website', 'replace', 'https://old.example/', 'https://new.example/')]
    assert 'replace' in gate([p])['rows'][0]['reasons']


def test_one_unsafe_replacement_still_holds_the_whole_row():
    p = update_entry(phone_source_type='own_site', website_verified=True, url_evidence='address_matches')
    p['changes'] = [('phone', 'replace', '650-555-0100', '650-555-0199'),
                    ('website', 'replace', 'https://church.example/', 'https://church.example/staff')]
    row = gate([p])['rows'][0]
    assert row['decision'] == 'pending' and 'replace' in row['reasons']
    # An insert still holds a replacement; P1 is for correcting existing rows.
    p = entry(2, phone_source_type='own_site')
    p['changes'] = [('phone', 'replace', '650-555-0100', '650-555-0199')]
    assert 'replace' in gate([p])['rows'][0]['reasons']


def test_pin_move_up_to_5km_same_city_exact_high_or_medium_is_auto():
    for meters, conf in ((2500, 'high'), (5000, 'medium'), (51, 'high')):
        p = update_entry(city='Springfield', directory_city='Springfield', muse_city='Springfield',
                         match_confidence=conf, match_type='Exact')
        d = lat_for_meters(meters)
        p['changes'] = [('latitude', 'replace', 0, d), ('longitude', 'replace', 0, 0)]
        row = gate([p])['rows'][0]
        assert row['decision'] == 'auto', (meters, row['reasons'])
        assert 'coordinate_move_gt_50m' not in row['reasons'] and 'replace' not in row['reasons']


@pytest.mark.parametrize('extra,why', [
    ({'match_confidence': 'low', 'match_type': 'Exact'}, 'low confidence'),
    ({'match_confidence': 'high', 'match_type': 'Non_Exact'}, 'not Exact'),
    ({'match_confidence': 'high', 'match_type': ''}, 'missing Exact'),
    ({'match_confidence': 'high', 'match_type': 'Exact', 'directory_city': 'Springfield',
      'muse_city': 'Shelbyville'}, 'different city'),
    ({'match_confidence': 'high', 'match_type': 'Exact', 'notes_conflict': 'true'}, 'conflict flag'),
    ({'match_confidence': 'high', 'match_type': 'Exact', 'notes': 'Address conflict recorded'}, 'conflict note'),
    ({'match_confidence': 'high', 'match_type': 'Exact', 'notes': 'Congregation closed in 2026'}, 'closure note'),
])
def test_pin_move_guards_still_hold(extra, why):
    p = update_entry(city='Springfield', **extra)
    d = lat_for_meters(2500)
    p['changes'] = [('latitude', 'replace', 0, d), ('longitude', 'replace', 0, 0)]
    row = gate([p])['rows'][0]
    assert row['decision'] == 'pending', why
    assert 'coordinate_move_gt_50m' in row['reasons'] and 'replace' in row['reasons']


def test_pin_move_over_5km_is_held_and_negated_conflict_note_allows():
    p = update_entry(city='Springfield', match_confidence='high', match_type='Exact')
    d = lat_for_meters(5001)
    p['changes'] = [('latitude', 'replace', 0, d), ('longitude', 'replace', 0, 0)]
    row = gate([p])['rows'][0]
    assert row['decision'] == 'pending'
    assert 'coordinate_move_gt_50m' in row['reasons'] and 'replace' in row['reasons']

    p = update_entry(city='Springfield', match_confidence='high', match_type='Exact',
                     notes='No known conflict; the congregation is not closed.')
    d = lat_for_meters(2500)
    p['changes'] = [('latitude', 'replace', 0, d), ('longitude', 'replace', 0, 0)]
    assert gate([p])['rows'][0]['decision'] == 'auto'


def test_safe_pin_move_with_unsafe_other_replace_removes_only_coordinate_reason():
    p = update_entry(city='Springfield', match_confidence='high', match_type='Exact',
                     phone_source_type='other')
    d = lat_for_meters(2500)
    p['changes'] = [('latitude', 'replace', 0, d), ('longitude', 'replace', 0, 0),
                    ('phone', 'replace', '650-555-0100', '650-555-0199')]
    row = gate([p])['rows'][0]
    assert row['decision'] == 'pending'
    assert 'replace' in row['reasons'] and 'coordinate_move_gt_50m' not in row['reasons']
