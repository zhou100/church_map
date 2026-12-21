import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  buildStatusSeo,
  directoryCounts,
  extractCoverage,
  formatCount,
  formatUtcTimestamp,
  pipelineHealth,
  pipelineStages,
  statusCounts,
} from './directoryCounts.js'

const WHOLE_TABLE = { total: 134377, with_website: 9032, with_website_pct: 6.7, with_summary: 6008 }

test('visitor-facing counts come from the visible rows', () => {
  const visible = { total: 133100, with_website: 9000, with_website_pct: 6.8, with_summary: 5990 }
  assert.deepEqual(directoryCounts({ ...WHOLE_TABLE, visible }), {
    total: 133100, withWebsite: 9000, withWebsitePct: 6.8, withSummary: 5990,
  })
})

test('an API without visible counts falls back to the whole table', () => {
  assert.deepEqual(directoryCounts(WHOLE_TABLE), {
    total: 134377, withWebsite: 9032, withWebsitePct: 6.7, withSummary: 6008,
  })
})

test('extractCoverage returns null when stats are missing, empty, or invalid', () => {
  assert.equal(extractCoverage(null), null)
  assert.equal(extractCoverage(undefined), null)
  assert.equal(extractCoverage({}), null)
  assert.equal(extractCoverage({ churches: { total: 0, with_summary: 0 } }), null)
  assert.equal(extractCoverage({ churches: { total: 100, with_summary: -1 } }), null)
  assert.equal(extractCoverage({ churches: { total: '100', with_summary: 10 } }), null)
})

test('extractCoverage reads visible counts when valid', () => {
  const visible = { total: 133026, with_website: 8980, with_website_pct: 6.8, with_summary: 6213 }
  assert.deepEqual(extractCoverage({ churches: { ...WHOLE_TABLE, visible } }), {
    total: 133026, withWebsite: 8980, withWebsitePct: 6.8, withSummary: 6213,
  })
})

test('formatCount and formatUtcTimestamp are locale/timezone deterministic', () => {
  assert.equal(formatCount(133026), '133,026')
  assert.equal(formatCount(8492), '8,492')
  assert.equal(formatUtcTimestamp('2026-12-09T23:05:00+00:00'), 'Dec 9, 2026, 11:05 PM UTC')
  assert.equal(formatUtcTimestamp('not-a-date'), null)
  assert.equal(formatUtcTimestamp(null), null)
})

test('buildStatusSeo embeds live coverage numbers for link previews and falls back cleanly', () => {
  const withStats = buildStatusSeo({
    churches: {
      ...WHOLE_TABLE,
      visible: { total: 133026, with_website: 8980, with_website_pct: 6.8, with_summary: 6213 },
    },
  })
  assert.match(withStats.description, /6,213/)
  assert.match(withStats.description, /133,026/)
  assert.match(withStats.description, /8,980/)

  const fallback = buildStatusSeo(null)
  assert.equal(fallback.title, 'Coverage & Status')
  assert.doesNotMatch(fallback.description, /4,332|133,939/)
})

test('pipelineStages returns ordered stage freshness with UTC timestamps', () => {
  const stages = pipelineStages({
    stages: {
      fetch: { stale: true, last_progress: '2026-12-09T17:57:45+00:00' },
      extract: { stale: false, last_progress: '2026-12-09T15:24:32+00:00' },
      tag: { stale: false, last_progress: null },
    },
  })
  assert.deepEqual(stages, [
    { name: 'fetch', label: 'Fetch', stale: true, lastProgress: 'Dec 9, 2026, 5:57 PM UTC' },
    { name: 'extract', label: 'Extract', stale: false, lastProgress: 'Dec 9, 2026, 3:24 PM UTC' },
    { name: 'tag', label: 'Tag', stale: false, lastProgress: null },
  ])
  assert.deepEqual(pipelineStages(null), [])
})

test('statusCounts keeps missing or malformed fields null instead of 0', () => {
  assert.deepEqual(statusCounts(null), {
    total: null, withWebsite: null, withWebsitePct: null, withSummary: null,
  })
  assert.deepEqual(statusCounts({ churches: { total: 5, with_website: '9', with_summary: -1 } }), {
    total: 5, withWebsite: null, withWebsitePct: null, withSummary: null,
  })
  assert.deepEqual(statusCounts({ churches: { ...WHOLE_TABLE, visible: { total: 0, with_summary: 0 } } }), {
    total: 0, withWebsite: null, withWebsitePct: null, withSummary: 0,
  })
})

test('pipelineHealth and stage staleness are unknown unless the API says true or false', () => {
  assert.equal(pipelineHealth(undefined), null)
  assert.equal(pipelineHealth({}), null)
  assert.equal(pipelineHealth({ pipeline_ok: 'yes' }), null)
  assert.equal(pipelineHealth({ pipeline_ok: false }), false)
  assert.equal(pipelineHealth({ pipeline_ok: true }), true)
  assert.equal(pipelineStages({ stages: { fetch: {} } })[0].stale, null)
})
