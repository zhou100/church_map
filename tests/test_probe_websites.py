import asyncio
import csv

import pytest

from analytics.scripts import build_seeds as seeds
from analytics.scripts import probe_websites as probe
from muse_handoff.validate_returns import notes_have_conflict


def verify(text, name='Grace Church', street='123 Main St', city='Springfield'):
    return probe.verify_website_text(text, name, street, city)


def test_verified_street_address_wins_even_without_name_or_city():
    out = verify('<html>Join us at 123 Main Street, Springfield</html>')
    assert out == {'verdict': 'verified', 'match': 'street', 'note': ''}


def test_name_and_city_verify_when_no_street_address_is_on_the_page():
    out = verify('Welcome to Grace Church in Springfield!')
    assert out == {'verdict': 'verified', 'match': 'name_city', 'note': ''}


def test_name_punctuation_and_city_spacing_are_normalized():
    assert verify('St Marys Catholic Church, San Jose', name="St. Mary's Catholic Church",
                  street='', city='San Jose')['verdict'] == 'verified'


@pytest.mark.parametrize('text', [
    'Grace Church in Springfield, 456 Oak Avenue',
    'Grace Church in Springfield, 999 Main Street',
    'Grace Church in Springfield, 123 Main Road',
])
def test_a_conflicting_street_address_always_holds_even_with_name_and_city(text):
    out = verify(text)
    assert out['verdict'] == 'not_verified' and out['note'] == 'conflicting_street'


def test_conflicting_street_holds_even_when_expected_street_is_present():
    out = verify('Grace Church, 123 Main St. Our office is at 45 Commerce Drive.')
    assert out['verdict'] == 'not_verified' and out['note'] == 'conflicting_street'


@pytest.mark.parametrize('text', [
    'Grace Chapel in Springfield',          # different name
    'Grace Church in Shelbyville',          # different city
    'Grace Church',                         # city missing
    'Springfield',                          # name missing
])
def test_name_and_city_must_both_be_present(text):
    assert verify(text)['verdict'] == 'not_verified'


def test_no_city_and_no_street_does_not_verify():
    assert verify('Grace Church', street='', city='')['verdict'] == 'not_verified'


def test_page_with_street_but_blank_expected_street_is_conflicting():
    out = probe.verify_website_text('Grace Church in Springfield, 123 Main St', 'Grace Church', '', 'Springfield')
    assert out['verdict'] == 'not_verified' and out['note'] == 'conflicting_street'


def test_website_targets_only_name_only_or_blank_evidence(tmp_path):
    with (tmp_path / 'muse_manifest.csv').open('w', newline='', encoding='utf-8') as f:
        w = csv.writer(f); w.writerow(['church_id', 'name']); w.writerow(['1', 'Grace Church'])
    with (tmp_path / 'muse_results.csv').open('w', newline='', encoding='utf-8') as f:
        w = csv.writer(f)
        w.writerow(['church_id', 'current_name', 'official_url', 'url_evidence', 'street_address', 'city',
                    'status', 'address_is_worship_location'])
        w.writerow(['1', '', 'https://a.example', 'name_only', '1 Main St', 'Springfield', 'active', 'yes'])
        w.writerow(['2', 'Other', 'https://b.example', '', '2 Main St', 'Springfield', 'active', 'yes'])
        w.writerow(['3', 'Third', 'https://c.example', 'address_matches', '3 Main St', 'Springfield', 'active', 'yes'])
        w.writerow(['4', 'Phone Only', 'https://e.example', 'name_only', '5 Main St', 'Springfield', 'active', 'yes'])
    with (tmp_path / 'muse_candidates.csv').open('w', newline='', encoding='utf-8') as f:
        w = csv.writer(f)
        w.writerow(['candidate_id', 'candidate_name', 'official_url', 'url_evidence',
                    'street_address', 'city', 'status', 'address_is_worship_location'])
        w.writerow(['C-1', 'Grace Chapel', 'https://d.example', 'name_only', '4 Main St', 'Springfield', 'active', 'yes'])
    with (tmp_path / 'source_checks.csv').open('w', newline='', encoding='utf-8') as f:
        w = csv.writer(f)
        w.writerow(['subject_type', 'subject_id', 'fact_group', 'verdict'])
        for sid in ('1', '2', '3', '4'):
            w.writerow(['church', sid, 'status', 'verified'])
            w.writerow(['church', sid, 'address', 'verified'])
        w.writerow(['church', '4', 'phone', 'verified'])
        w.writerow(['candidate', 'C-1', 'status', 'verified'])
        w.writerow(['candidate', 'C-1', 'address', 'verified'])
    rows = probe.website_targets(tmp_path)
    assert {(r['subject_type'], r['subject_id'], r['expected_name']) for r in rows} == {
        ('church', '1', 'Grace Church'), ('church', '2', 'Other'), ('church', '4', 'Phone Only'),
        ('candidate', 'C-1', 'Grace Chapel')}


def test_run_probes_uses_only_http_200_fetched_text(monkeypatch):
    class FakeFetcher:
        def __init__(self, client): pass
        async def fetch(self, url):
            if 'ok.example' in url:
                return {'verdict': 'fetched', 'http_status': 200,
                        'text': 'Grace Church, 123 Main St, Springfield'}
            if 'blocked.example' in url:
                return {'verdict': 'robots_blocked', 'final_url': url}
            return {'verdict': 'source_gone', 'http_status': 404, 'final_url': url}
    monkeypatch.setattr(probe.rs, 'Fetcher', FakeFetcher)
    targets = [
        {'subject_type': 'church', 'subject_id': '1', 'official_url': 'https://ok.example/',
         'expected_name': 'Grace Church', 'expected_street': '123 Main St', 'expected_city': 'Springfield'},
        {'subject_type': 'church', 'subject_id': '2', 'official_url': 'https://blocked.example/',
         'expected_name': 'Grace Church', 'expected_street': '123 Main St', 'expected_city': 'Springfield'},
        {'subject_type': 'church', 'subject_id': '3', 'official_url': 'https://gone.example/',
         'expected_name': 'Grace Church', 'expected_street': '123 Main St', 'expected_city': 'Springfield'},
    ]
    rows = asyncio.run(probe.run_probes(targets))
    by_id = {r['subject_id']: r for r in rows}
    assert by_id['1']['verdict'] == 'verified' and by_id['1']['match'] == 'street'
    assert by_id['2']['verdict'] == 'robots_blocked'
    assert by_id['3']['verdict'] == 'source_gone'


def test_seed_probe_matches_only_unchanged_url_address_and_name():
    probes = {('church', '1'): {
        'official_url': 'https://grace.example/', 'expected_name': 'Grace Church',
        'expected_street': '123 Main St', 'expected_city': 'Springfield'}}
    row = {'church_id': '1', 'official_url': 'https://grace.example', 'current_name': 'Grace  Church',
           'street_address': '123 Main St', 'city': 'Springfield'}
    assert seeds.website_probe_verified('church', row, 'church_id', 'current_name', probes) == 'true'
    for key, value in [('official_url', 'https://other.example/'), ('street_address', '456 Oak St'),
                       ('city', 'Shelbyville'), ('current_name', 'Grace Chapel')]:
        changed = {**row, key: value}
        assert seeds.website_probe_verified('church', changed, 'church_id', 'current_name', probes) == 'false'
    assert seeds.website_probe_verified('church', row, 'church_id', 'current_name', {}) == 'false'


@pytest.mark.parametrize('notes,expected', [
    ('Address conflict recorded, not resolved', True),
    ('Possible duplicate of another record', True),
    ('Congregation closed in 2025', True),
    ('Merged into the neighboring parish', True),
    ('No known conflict; the church is not closed', False),
    ('No evidence of closure or merger', False),
    ('Regular Sunday worship at 10 am', False),
])
def test_notes_conflict_guard(notes, expected):
    assert notes_have_conflict(notes) is expected


# --- incremental receipt, TTLs, preservation and time budget -----------------

from datetime import datetime, timedelta, timezone

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


def target(sid, url=None, name='Grace Church', street='123 Main St', city='Springfield'):
    return {'subject_type': 'church', 'subject_id': sid,
            'official_url': url or f'https://{sid}.example/',
            'expected_name': name, 'expected_street': street, 'expected_city': city}


def receipt(t, verdict, checked_at, **extra):
    row = {**t, 'verdict': verdict, 'match': 'street' if verdict == 'verified' else '',
           'http_status': '200' if verdict == 'verified' else '',
           'checked_at': checked_at.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
           'note': '', 'last_attempt_at': checked_at.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}
    row.update(extra)
    return row


def test_receipt_reuse_ttls_and_temporary_classification():
    t = target('x')
    def row(verdict, age, **extra):
        return receipt(t, verdict, NOW - age, **extra)
    assert probe.is_reusable(row('verified', timedelta(days=29)), NOW)
    assert not probe.is_reusable(row('verified', timedelta(days=30)), NOW)
    assert probe.is_reusable(row('not_verified', timedelta(days=6, hours=23)), NOW)
    assert not probe.is_reusable(row('not_verified', timedelta(days=7)), NOW)
    assert probe.is_reusable(row('robots_blocked', timedelta(days=6)), NOW)
    assert probe.is_reusable(row('fetch_failed', timedelta(hours=23), http_status='429'), NOW)
    assert not probe.is_reusable(row('fetch_failed', timedelta(hours=25), http_status='429'), NOW)
    assert probe.is_reusable(row('fetch_failed', timedelta(hours=23), note='ReadTimeout'), NOW)
    assert not probe.is_reusable(row('fetch_failed', timedelta(hours=25), note='ReadTimeout'), NOW)
    for extra in ({'note': 'ReadTimeout'}, {'note': 'ConnectError'}, {'http_status': '408'},
                  {'http_status': '425'}, {'http_status': '429'}, {'http_status': '500'},
                  {'http_status': '503'}, {'http_status': '599'}):
        assert probe.is_temporary_failure({'verdict': 'fetch_failed', **extra})
    for extra in ({'http_status': '403'}, {'http_status': '400'}, {'note': 'too many redirects'}):
        assert not probe.is_temporary_failure({'verdict': 'fetch_failed', **extra})
    # A recent temporary-failure attempt after an expired verified proof waits one day.
    preserved = receipt(t, 'verified', NOW - timedelta(days=40), last_attempt_at=(NOW - timedelta(hours=2)).strftime('%Y-%m-%dT%H:%M:%SZ'))
    assert probe.is_reusable(preserved, NOW)
    assert not probe.is_reusable({**preserved, 'last_attempt_at': (NOW - timedelta(hours=25)).strftime('%Y-%m-%dT%H:%M:%SZ')}, NOW)


def test_only_new_changed_or_expired_rows_fetched_oldest_first():
    reused = [
        (target('r1'), receipt(target('r1'), 'verified', NOW - timedelta(days=10))),
        (target('r2'), receipt(target('r2'), 'not_verified', NOW - timedelta(days=1))),
        (target('r3'), receipt(target('r3'), 'fetch_failed', NOW - timedelta(hours=1), http_status='429')),
    ]
    expired = [
        (target('e1'), receipt(target('e1'), 'verified', NOW - timedelta(days=45))),
        (target('e2'), receipt(target('e2'), 'not_verified', NOW - timedelta(days=9))),
        (target('e3'), receipt(target('e3'), 'fetch_failed', NOW - timedelta(hours=30), http_status='503')),
    ]
    changed = [
        (target('c1'), receipt(target('c1', url='https://old.example/'), 'verified', NOW - timedelta(days=1))),
        (target('c2'), receipt(target('c2', name='Old Name'), 'verified', NOW - timedelta(days=1))),
        (target('c3'), receipt(target('c3', street='9 Old St'), 'verified', NOW - timedelta(days=1))),
        (target('c4'), receipt(target('c4', city='Old Town'), 'verified', NOW - timedelta(days=1))),
    ]
    new = [(target('n1'), None)]
    pairs = reused + expired + changed + new
    targets = [t for t, _ in pairs]
    existing = [r for _, r in pairs if r is not None]
    rows, jobs, pending = probe.plan_probes(targets, existing, NOW)
    assert [key[1] for _, key, _, _ in pending] == ['c1', 'c2', 'c3', 'c4', 'n1', 'e1', 'e2', 'e3']
    assert set(rows) == {('church', x) for x in ('r1', 'r2', 'r3', 'e1', 'e2', 'e3')}
    assert [job['url'] for job in jobs] == [
        'https://c1.example/', 'https://c2.example/', 'https://c3.example/', 'https://c4.example/',
        'https://n1.example/', 'https://e1.example/', 'https://e2.example/', 'https://e3.example/']


class ResultFetcher:
    result = {'verdict': 'fetched', 'http_status': 200,
              'text': 'Grace Church, 123 Main Street, Springfield'}
    def __init__(self, client):
        pass
    async def fetch(self, url):
        return self.result


@pytest.mark.parametrize('temporary', [
    {'verdict': 'fetch_failed', 'note': 'ReadTimeout'},
    {'verdict': 'fetch_failed', 'http_status': 429},
    {'verdict': 'fetch_failed', 'http_status': 503},
])
def test_temporary_failure_preserves_earlier_verified_row(monkeypatch, temporary):
    t = target('1')
    previous = receipt(t, 'verified', NOW - timedelta(days=40))
    calls = []
    class Fetcher(ResultFetcher):
        async def fetch(self, url):
            calls.append(url)
            return temporary
    monkeypatch.setattr(probe.rs, 'Fetcher', Fetcher)
    rows = asyncio.run(probe.run_probes([t], existing_rows=[previous], now=NOW, budget_seconds=60))
    assert calls == [t['official_url']]
    kept = rows[0]
    assert kept['verdict'] == 'verified' and kept['match'] == 'street'
    assert kept['checked_at'] == previous['checked_at']
    assert kept['last_attempt_at'] == '2026-12-17T12:00:00Z'
    # One-hour cooldown after the temporary failure: no refetch.
    calls.clear()
    rows2 = asyncio.run(probe.run_probes([t], existing_rows=[kept], now=NOW + timedelta(hours=1),
                                         budget_seconds=60))
    assert calls == [] and rows2[0]['verdict'] == 'verified'
    # After one day the expired proof is retried again, still preserving the verified row.
    calls.clear()
    rows3 = asyncio.run(probe.run_probes([t], existing_rows=[rows2[0]], now=NOW + timedelta(hours=25),
                                         budget_seconds=60))
    assert calls == [t['official_url']]
    assert rows3[0]['verdict'] == 'verified' and rows3[0]['checked_at'] == previous['checked_at']


def test_a_loaded_conflict_page_overwrites_earlier_verified_row(monkeypatch):
    t = target('1')
    previous = receipt(t, 'verified', NOW - timedelta(days=40))
    class Fetcher(ResultFetcher):
        async def fetch(self, url):
            return {'verdict': 'fetched', 'http_status': 200,
                    'text': 'Grace Church, 123 Main St, Springfield. Office: 456 Oak Avenue.'}
    monkeypatch.setattr(probe.rs, 'Fetcher', Fetcher)
    rows = asyncio.run(probe.run_probes([t], existing_rows=[previous], now=NOW, budget_seconds=60))
    row = rows[0]
    assert row['verdict'] == 'not_verified' and row['match'] == ''
    assert row['note'] == 'conflicting_street'
    assert row['checked_at'] == '2026-12-17T12:00:00Z'


def test_temporary_failure_on_a_new_row_is_cached_for_one_day(monkeypatch):
    t = target('1')
    class Fetcher(ResultFetcher):
        async def fetch(self, url):
            return {'verdict': 'fetch_failed', 'note': 'ReadTimeout'}
    monkeypatch.setattr(probe.rs, 'Fetcher', Fetcher)
    rows = asyncio.run(probe.run_probes([t], now=NOW, budget_seconds=60))
    row = rows[0]
    assert row['verdict'] == 'fetch_failed' and row['note'] == 'ReadTimeout'
    assert probe.is_reusable(row, NOW + timedelta(hours=23))
    assert not probe.is_reusable(row, NOW + timedelta(hours=25))


def test_budget_saves_completed_rows_atomically_and_next_run_continues(tmp_path, monkeypatch):
    monkeypatch.setattr(probe.rs, 'HOST_CONCURRENCY', 1)
    calls = []
    class Fetcher:
        def __init__(self, client): pass
        async def fetch(self, url):
            calls.append(url)
            if 'slow.example' in url:
                await asyncio.sleep(0.2)
            return {'verdict': 'fetched', 'http_status': 200,
                    'text': 'Grace Church, 123 Main Street, Springfield'}
    monkeypatch.setattr(probe.rs, 'Fetcher', Fetcher)
    out = tmp_path / 'website_probes.csv'
    targets = [target('done'), target('slow', url='https://slow.example/')]
    asyncio.run(probe.run_probes(targets, existing_rows=[], out_path=out, now=NOW,
                                 budget_seconds=0.01))
    saved = probe.load_probes(out)
    assert [row['subject_id'] for row in saved] == ['done']
    assert saved[0]['verdict'] == 'verified'
    assert not (tmp_path / 'website_probes.csv.tmp').exists()
    # The completed row is reused; only the unfinished row is fetched next time.
    calls.clear()
    asyncio.run(probe.run_probes(targets, existing_rows=saved, out_path=out,
                                 now=NOW + timedelta(minutes=1), budget_seconds=60))
    assert calls == ['https://slow.example/']
    saved = probe.load_probes(out)
    assert {row['subject_id'] for row in saved} == {'done', 'slow'}
    assert all(row['verdict'] == 'verified' for row in saved)


def test_results_are_written_as_they_complete(tmp_path, monkeypatch):
    monkeypatch.setattr(probe.rs, 'HOST_CONCURRENCY', 1)
    class Fetcher(ResultFetcher):
        pass
    monkeypatch.setattr(probe.rs, 'Fetcher', Fetcher)
    writes = []
    original = probe.write_probes
    def spy(rows, path):
        writes.append([row['subject_id'] for row in rows])
        return original(rows, path)
    monkeypatch.setattr(probe, 'write_probes', spy)
    out = tmp_path / 'website_probes.csv'
    asyncio.run(probe.run_probes([target('a'), target('b')], existing_rows=[], out_path=out,
                                 now=NOW, budget_seconds=60))
    assert writes[0] == ['a']
    assert writes[1] == ['a', 'b']


def test_write_probes_is_atomic_on_failure(tmp_path, monkeypatch):
    out = tmp_path / 'website_probes.csv'
    old = receipt(target('1'), 'verified', NOW)
    probe.write_probes([old], out)
    original = out.read_bytes()
    def fail(*args, **kwargs):
        raise OSError('replace failed')
    monkeypatch.setattr(probe.os, 'replace', fail)
    with pytest.raises(OSError, match='replace failed'):
        probe.write_probes([target('2')], out)
    assert out.read_bytes() == original
    assert not (tmp_path / 'website_probes.csv.tmp').exists()


def test_budget_defaults_are_below_the_outer_timeout(monkeypatch):
    assert probe.budget_below(600) == 540
    assert probe.budget_below(10) < 10
    for name in ('CHURCHMAP_WEBSITE_PROBE_BUDGET', 'CHURCHMAP_WEBSITE_PROBE_TIMEOUT'):
        monkeypatch.delenv(name, raising=False)
    assert probe.default_time_budget() == probe.DEFAULT_TIME_BUDGET_S
    monkeypatch.setenv('CHURCHMAP_WEBSITE_PROBE_TIMEOUT', '600')
    assert probe.default_time_budget() == probe.budget_below(600)
    monkeypatch.setenv('CHURCHMAP_WEBSITE_PROBE_TIMEOUT', '10')
    assert probe.default_time_budget() < 10
    monkeypatch.setenv('CHURCHMAP_WEBSITE_PROBE_BUDGET', '25')
    assert probe.default_time_budget() == 25
    assert not {'text', 'excerpt', 'body'} & set(probe.OUT_COLS)
