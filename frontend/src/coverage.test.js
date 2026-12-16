import assert from 'node:assert/strict'
import { existsSync } from 'node:fs'
import { test } from 'node:test'
import {
  ACCURACY_RULES,
  changeText,
  formatPct,
  freshness,
  funnelSteps,
  heroNumber,
  languageRows,
  metroRows,
  readCoverage,
  sortMetros,
} from './coverage.js'
import { verifiedBadge } from './churchProfile.js'
import { SAMPLE_COVERAGE, funnelRow } from './coverage.fixture.js'

test('readCoverage accepts only the national public_numbers_v1 record', () => {
  assert.equal(readCoverage(SAMPLE_COVERAGE).national.visit_ready, 5953)
  assert.equal(readCoverage(null), null)
  assert.equal(readCoverage({ ...SAMPLE_COVERAGE, schema: 'public_numbers_v2' }), null)
  // An older California-only record must not appear under national copy.
  assert.equal(readCoverage({ ...SAMPLE_COVERAGE, visit_ready_coverage: 'california_only' }), null)
  assert.equal(readCoverage({ ...SAMPLE_COVERAGE, funnel: [SAMPLE_COVERAGE.funnel[0]] }), null)
})

test('hero shows the national visit-ready count and its change since last week', () => {
  const coverage = readCoverage(SAMPLE_COVERAGE)
  const hero = heroNumber(coverage)
  assert.equal(hero.visitReady, 5953)
  assert.deepEqual(hero.change, { status: 'found', delta: 153, since: 'Dec 9, 2026' })
  assert.equal(changeText(hero.change), '+153 since last week (Dec 9, 2026)')
  assert.equal(changeText({ status: 'found', delta: -3, since: 'Dec 9, 2026' }), '−3 since last week (Dec 9, 2026)')
  assert.equal(changeText({ status: 'found', delta: 0, since: null }), 'No change since last week')
})

test('coverage change between weeks says the count now covers the whole US, never weekly growth', () => {
  for (const previous of [
    { status: 'coverage_changed', run_id: 'b'.repeat(32), as_of_date: '2026-12-10', visit_ready_coverage: 'california_only' },
    { status: 'found', run_id: 'b'.repeat(32), as_of_date: '2026-12-10', visit_ready: 105, visit_ready_coverage: 'california_only' },
  ]) {
    const hero = heroNumber(readCoverage({ ...SAMPLE_COVERAGE, previous_week: previous }))
    assert.deepEqual(hero.change, { status: 'coverage_changed' })
    const text = changeText(hero.change)
    assert.match(text, /whole US/)
    assert.doesNotMatch(text, /\+5,848|since last week|California/i)
  }
})

test('a missing or failed comparison is unknown, never zero change', () => {
  const none = heroNumber(readCoverage({ ...SAMPLE_COVERAGE, previous_week: { status: 'none' } }))
  assert.equal(none.change.status, 'none')
  assert.match(changeText(none.change), /No earlier week/)
  for (const previous of [undefined, { status: 'unavailable' }, { status: 'found', visit_ready: -1 }]) {
    const hero = heroNumber(readCoverage({ ...SAMPLE_COVERAGE, previous_week: previous }))
    assert.equal(hero.change.status, 'unavailable')
    assert.doesNotMatch(changeText(hero.change), /No change|\+0/)
  }
  assert.equal(heroNumber(null).visitReady, null)
})

test('funnel reads the national row in step order against all listings', () => {
  const steps = funnelSteps(readCoverage(SAMPLE_COVERAGE))
  assert.deepEqual(steps.map(s => s.key),
    ['records', 'in_scope', 'coords_ok', 'verified_address', 'verified_active', 'visit_ready'])
  assert.deepEqual(steps.map(s => s.count), [135000, 108000, 134900, 7400, 7200, 5953])
  assert.equal(steps[0].pctOfAll, 100)
  // 134,900 of 135,000 rounds to 99.9, never to a full 100%.
  assert.equal(steps[2].pctOfAll, 99.9)
  assert.equal(funnelSteps({ national: { records: 50000, visit_ready: 3 } }).at(-1).pctOfAll, 0.04)
  assert.equal(formatPct(0.04), '<0.1%')
  assert.equal(steps.at(-1).pctOfAll, 4.4)
  assert.ok(steps.every(s => !/California/i.test(s.detail)))
  // A malformed count is unknown, not 0.
  const broken = readCoverage({ ...SAMPLE_COVERAGE, funnel: [funnelRow('national', { records: 10, in_scope: 'x' })] })
  const inScope = funnelSteps(broken).find(s => s.key === 'in_scope')
  assert.equal(inScope.count, null)
  assert.equal(inScope.pctOfAll, null)
})

test('metro visit-ready share is measured in every metro nationwide', () => {
  const rows = metroRows(readCoverage(SAMPLE_COVERAGE))
  const ny = rows.find(r => r.slug === 'new-york')
  assert.equal(ny.visitReady, 112)
  assert.equal(ny.share, 9)
  const la = rows.find(r => r.slug === 'los-angeles')
  assert.equal(la.share, 0)
  const sf = rows.find(r => r.slug === 'san-francisco')
  assert.equal(sf.share, 12.4)
  assert.equal(formatPct(sf.share), '12.4%')
  assert.equal(formatPct(0.04), '<0.1%')
})

test('metros sort by any column, keeping unknown shares last', () => {
  const rows = metroRows(readCoverage(SAMPLE_COVERAGE))
  assert.deepEqual(sortMetros(rows).map(r => r.rank), [1, 2, 12])
  assert.deepEqual(sortMetros(rows, 'share', 'descending').map(r => r.slug),
    ['san-francisco', 'new-york', 'los-angeles'])
  assert.deepEqual(sortMetros(rows, 'share', 'ascending').map(r => r.slug),
    ['los-angeles', 'new-york', 'san-francisco'])
  assert.deepEqual(sortMetros(rows, 'name').map(r => r.slug),
    ['los-angeles', 'new-york', 'san-francisco'])
  assert.deepEqual(sortMetros(rows, 'in_scope', 'descending').map(r => r.slug),
    ['new-york', 'los-angeles', 'san-francisco'])
})

test('languages merge directory and new congregations, largest first, Other last', () => {
  const rows = languageRows(readCoverage(SAMPLE_COVERAGE))
  assert.deepEqual(rows.map(r => r.language), ['Spanish', 'Korean', 'Other (unlisted)'])
  assert.deepEqual(rows[0], { language: 'Spanish', congregations: 372, withServiceTimes: 220, ready: 186 })
  const broken = languageRows({ languages: [
    { language: 'Tongan', origin: 'directory', congregations: 1, with_shown_service_times: 1, ready: 0 },
    { language: 'Tongan', origin: 'new_congregation', congregations: 2, with_shown_service_times: null, ready: 1 },
  ] })
  assert.equal(broken[0].withServiceTimes, null)
})

test('every accuracy rule names a dbt test that exists', () => {
  assert.ok(ACCURACY_RULES.length >= 4 && ACCURACY_RULES.length <= 6)
  for (const rule of ACCURACY_RULES) {
    const path = new URL(`../../analytics/dbt/tests/${rule.check}.sql`, import.meta.url)
    assert.ok(existsSync(path), `${rule.check} is not a dbt test`)
  }
})

test('freshness carries the analytics as-of date and snapshot time', () => {
  assert.deepEqual(freshness(readCoverage(SAMPLE_COVERAGE)), {
    asOf: 'Dec 16, 2026',
    snapshotAt: 'Dec 16, 2026, 11:30 AM UTC',
    run: 'c7e3223f',
  })
  assert.equal(freshness(null), null)
})

test('Verified badge only for a stamped church, naming its sources and date', () => {
  assert.equal(verifiedBadge({ id: 1 }), null)
  assert.equal(verifiedBadge({ verified_at: 'not a date' }), null)
  const badge = verifiedBadge({
    verified_at: '2026-10-21T18:00:00+00:00',
    verified_source_types: ['fb_page', 'own_site', 'aggregator'],
  })
  assert.equal(badge.text, 'Verified · church website + Facebook Page · Oct 21, 2026')
  assert.match(badge.title, /church website and Facebook Page/)
  const dateOnly = verifiedBadge({ verified_at: '2026-10-21T18:00:00+00:00', verified_source_types: [] })
  assert.equal(dateOnly.text, 'Verified · Oct 21, 2026')
})

test('link preview leads with the national visit-ready number when known', async () => {
  const { buildCoverageSeo } = await import('./coverage.js')
  const seo = buildCoverageSeo(null, readCoverage(SAMPLE_COVERAGE))
  assert.equal(seo.title, 'Coverage & data quality')
  assert.match(seo.description, /^5,953 US churches verified so you can plan a visit \(data as of Dec 16, 2026\)\. /)
  assert.doesNotMatch(buildCoverageSeo(null, null).description, /verified/)
})
