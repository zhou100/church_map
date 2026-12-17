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
