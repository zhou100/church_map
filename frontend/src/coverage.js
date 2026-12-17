// Numbers for the public Coverage and data quality page (#125), read from
// GET /api/coverage: the counts-only record of the latest accepted analytics
// run (backend/public_numbers.py) plus `previous_week`. Anything missing or
// malformed is unknown (null), never zero.
//
// visit_ready covers the whole US (owner decision 2026-12-16): the record says
// so in `visit_ready_coverage`, and an older California-only record is never
// displayed under national copy.

import { buildStatusSeo, formatCount, formatUtcTimestamp } from './directoryCounts.js'

export const COVERAGE_SCHEMA = 'public_numbers_v1'
export const NATIONAL = 'national'

function count(value) {
  return Number.isInteger(value) && value >= 0 ? value : null
}

function pct(numerator, denominator) {
  if (numerator === null || !denominator) return null
  const rounded = Math.round((numerator / denominator) * 1000) / 10
  // 133,929 of 133,939 is not "100%"; nor is 3 of 50,000 "0%".
  if (rounded === 100 && numerator < denominator) return 99.9
  if (rounded === 0 && numerator > 0) return 0.04
  return rounded
}

export function formatPct(value) {
  if (value === null || value === undefined) return null
  if (value > 0 && value < 0.1) return '<0.1%'
  return `${value.toLocaleString('en-US', { maximumFractionDigits: 1 })}%`
}

// The record, or null if it is not one this page knows how to read. A
// different schema or coverage label must not be shown under this page's copy.
export function readCoverage(record) {
  if (!record || typeof record !== 'object') return null
  if (record.schema !== COVERAGE_SCHEMA) return null
  if (record.visit_ready_coverage !== NATIONAL) return null
  if (!Array.isArray(record.funnel)) return null
  const national = record.funnel.find(row => row?.geo_scope === 'national')
  if (!national) return null
  return { ...record, national }
}

export function callFirstCount(coverage) {
  return count(coverage?.national?.call_first)
}

// "N US churches verified — you can plan a visit from them", and its change.
export function heroNumber(coverage) {
  const visitReady = count(coverage?.national?.visit_ready)
  const callFirst = callFirstCount(coverage)
  const previous = coverage?.previous_week
  let change = { status: 'unavailable' }
  if (previous?.status === 'none') {
    change = { status: 'none' }
  } else if (
    previous?.status === 'coverage_changed'
    || (previous?.status === 'found'
      && previous.visit_ready_coverage
      && previous.visit_ready_coverage !== coverage?.visit_ready_coverage)
  ) {
    change = { status: 'coverage_changed' }
  } else if (previous?.status === 'found' && visitReady !== null && count(previous.visit_ready) !== null) {
    change = {
      status: 'found',
      delta: visitReady - previous.visit_ready,
      since: formatDate(previous.as_of_date),
    }
  }
  return { visitReady, callFirst, change }
}

export function changeText(change) {
  if (change.status === 'found') {
    const { delta, since } = change
    const amount = delta === 0 ? 'No change' : `${delta > 0 ? '+' : '−'}${formatCount(Math.abs(delta))}`
    return `${amount} since last week${since ? ` (${since})` : ''}`
  }
  if (change.status === 'coverage_changed') return 'Now covers the whole US; weekly change starts next week.'
  if (change.status === 'none') return 'No earlier week to compare with yet.'
  return 'Change since last week is unavailable right now.'
}

// The national funnel in step order. Each step is counted independently against
// all listings; visit ready requires all of them.
export const FUNNEL_STEPS = [
  {
    key: 'records',
    label: 'All listings',
    detail: 'Church records listed on the site.',
  },
  {
    key: 'in_scope',
    label: 'In scope',
    detail: 'Christian congregations we list (closed places and duplicates hidden).',
  },
  {
    key: 'coords_ok',
    label: 'Has map coordinates',
    detail: 'Valid US coordinates.',
  },
  {
    key: 'verified_address',
    label: 'Address verified',
    detail: 'Address confirmed from a checked source.',
  },
  {
    key: 'verified_active',
    label: 'Confirmed active',
    detail: 'Recent activity on the church’s site, denomination or Facebook Page.',
  },
  {
    key: 'visit_ready',
    label: 'Visit ready',
    detail: 'Active, in scope, meets at the verified address, accurate pin and a way to get in touch.',
  },
]

export function funnelSteps(coverage) {
  const national = coverage?.national
  const all = count(national?.records)
  return FUNNEL_STEPS.map(step => {
    const value = count(national?.[step.key])
    return { ...step, count: value, pctOfAll: pct(value, all) }
  })
}

// Separate count shown under Visit ready when call-first is enabled (> 0).
export function callFirstFunnelRow(coverage) {
  const value = callFirstCount(coverage)
  if (!value) return null
  const all = count(coverage?.national?.records)
  return {
    key: 'call_first',
    label: 'Call or check the website before visiting',
    count: value,
    pctOfAll: pct(value, all),
    detail: 'Separate from visit ready.',
  }
}

export function metroRows(coverage) {
  if (!Array.isArray(coverage?.metros)) return []
  return coverage.metros.map(row => {
    const inScope = count(row.in_scope)
    const visitReady = count(row.visit_ready)
    return {
      slug: row.slug,
      name: row.name,
      rank: row.rank,
      inScope,
      visitReady,
      share: pct(visitReady, inScope),
    }
  })
}

const METRO_VALUES = {
  rank: row => row.rank,
  name: row => row.name,
  in_scope: row => row.inScope,
  share: row => row.share,
}

// The table holds all 20 metros, so sorting it client-side is complete. An
// unknown or not-yet-covered value sorts last in either direction.
export function sortMetros(rows, key = 'rank', direction = 'ascending') {
  const value = METRO_VALUES[key] ?? METRO_VALUES.rank
  const sign = direction === 'descending' ? -1 : 1
  return [...rows].sort((a, b) => {
    const x = value(a)
    const y = value(b)
    if (x === null || y === null) return (x === null) - (y === null) || a.rank - b.rank
    const order = typeof x === 'string' ? x.localeCompare(y) : x - y
    return sign * order || a.rank - b.rank
  })
}

const OTHER = 'Other (unlisted)'

// One row per stated language, directory churches and new congregations
// together. A congregation with two languages counts under each, so these
// rows never add up to a total.
export function languageRows(coverage) {
  if (!Array.isArray(coverage?.languages)) return []
  const merged = new Map()
  for (const row of coverage.languages) {
    if (typeof row?.language !== 'string') continue
    const slot = merged.get(row.language) ?? {
      language: row.language, congregations: 0, withServiceTimes: 0, ready: 0,
    }
    for (const [field, key] of [
      ['congregations', 'congregations'],
      ['with_shown_service_times', 'withServiceTimes'],
      ['ready', 'ready'],
    ]) {
      const value = count(row[field])
      slot[key] = slot[key] === null || value === null ? null : slot[key] + value
    }
    merged.set(row.language, slot)
  }
  return [...merged.values()].sort((a, b) => (
    (a.language === OTHER) - (b.language === OTHER)
    || (b.congregations ?? -1) - (a.congregations ?? -1)
    || a.language.localeCompare(b.language)
  ))
}

// Plain-language rules, each one an automated dbt test in analytics/dbt/tests.
// An analytics run is accepted only if every test passes, so these held for
// the numbers on this page. Add a rule here only with the test that checks it
// (coverage.test.js fails on a rule whose test file does not exist).
export const ACCURACY_RULES = [
  {
    text: 'A fact from a church’s own website or its denomination is shown only if our re-check found the cited words on that page.',
    check: 'assert_shown_web_facts_were_rechecked',
  },
  {
    text: 'A fact from a church’s Facebook Page is shown only if the church is active and the Page posted within the last 12 months.',
    check: 'assert_fb_facts_follow_d3',
  },
  {
    text: 'We offer a place to visit only where the church says it meets. An office or mailing address stays contact information.',
    check: 'assert_ready_only_at_worship_location',
  },
  {
    text: 'A phone number flagged as personal is never kept.',
    check: 'assert_no_personal_phone_kept',
  },
  {
    text: 'Every published fact keeps a link to the page it came from.',
    check: 'assert_publish_facts_carry_their_source',
  },
  {
    text: 'Hidden listings (closed, not a congregation, out of scope) never count as visit ready.',
    check: 'assert_hidden_scope_never_visit_ready',
  },
]

const DATE_FORMAT = new Intl.DateTimeFormat('en-US', {
  month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC',
})

// as_of_date is a calendar date (YYYY-MM-DD); format it as that date.
export function formatDate(isoDate) {
  if (typeof isoDate !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(isoDate)) return null
  const parsed = new Date(`${isoDate}T00:00:00Z`)
  return Number.isNaN(parsed.getTime()) ? null : DATE_FORMAT.format(parsed)
}

export function freshness(coverage) {
  if (!coverage) return null
  return {
    asOf: formatDate(coverage.as_of_date),
    snapshotAt: formatUtcTimestamp(coverage.snapshot_taken_at),
    run: typeof coverage.run_id === 'string' ? coverage.run_id.slice(0, 8) : null,
  }
}

// Title and description for /status link previews: the national visit-ready
// number when the analytics record is readable, then directory counts.
export function buildCoverageSeo(stats, coverage) {
  const directory = buildStatusSeo(stats)
  const visitReady = count(coverage?.national?.visit_ready)
  const asOf = formatDate(coverage?.as_of_date)
  const lead = visitReady === null
    ? ''
    : `${formatCount(visitReady)} US churches verified so you can plan a visit`
      + `${asOf ? ` (data as of ${asOf})` : ''}. `
  return {
    title: 'Coverage & data quality',
    description: lead + directory.description,
  }
}
