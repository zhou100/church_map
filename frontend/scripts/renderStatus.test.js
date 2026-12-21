import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import test from 'node:test'
import { createServer } from 'vite'
import { renderStatus } from './renderStatus.js'

const SAMPLE_STATS = {
  churches: {
    total: 134987,
    with_website: 9581,
    with_website_pct: 7.1,
    extracted: 7460,
    extracted_pct_of_website: 77.9,
    with_summary: 6586,
    visible: {
      total: 133026,
      with_website: 8980,
      with_website_pct: 6.8,
      with_summary: 6213,
    },
  },
  extraction: {
    stale: 178,
    stale_pct: 2.4,
  },
  crawl: {
    pipeline_ok: false,
    stages: {
      fetch: { stale: true, last_progress: '2026-12-09T17:57:45+00:00' },
      extract: { stale: false, last_progress: '2026-12-09T15:24:32+00:00' },
      tag: { stale: false, last_progress: '2026-12-09T09:00:00+00:00' },
    },
  },
  generated_at: '2026-12-09T23:05:00+00:00',
  cache_ttl_seconds: 300,
}

async function withStatusModule(fn) {
  const root = fileURLToPath(new URL('../', import.meta.url))
  const server = await createServer({
    root,
    appType: 'custom',
    logLevel: 'error',
    server: { middlewareMode: true, ws: false },
  })
  try {
    const { default: Status } = await server.ssrLoadModule('/src/pages/Status.jsx')
    return await fn(Status)
  } finally {
    await server.close()
  }
}

test('status page server-renders coverage counts and puts pipeline inside a collapsed details block', async () => {
  await withStatusModule(Status => {
    const markup = renderStatus(Status, SAMPLE_STATS)

    // Visitor-visible coverage counts appear in the server-rendered body.
    assert.ok(markup.includes('133,026'))
    assert.ok(markup.includes('8,980'))
    assert.ok(markup.includes('6.8% of the directory'))
    assert.ok(markup.includes('6,213'))
    assert.ok(markup.includes('Dec 9, 2026, 11:05 PM UTC'))

    // Pipeline health sits inside a default-collapsed <details> section.
    const detailsStart = markup.indexOf('<details class="pipeline-section">')
    assert.notEqual(detailsStart, -1, 'expected collapsed <details class="pipeline-section">')
    assert.doesNotMatch(markup, /<details[^>]*\bopen\b/)

    const beforeDetails = markup.slice(0, detailsStart)
    const insideDetails = markup.slice(detailsStart)

    assert.doesNotMatch(beforeDetails, /Reading pipeline|Extraction attempts|Stale against prompt/)
    assert.match(insideDetails, /<summary[^>]*>.*Pipeline.*<\/summary>/)
    assert.ok(insideDetails.includes('Reading pipeline'))
    assert.ok(insideDetails.includes('Delayed'))
    assert.ok(insideDetails.includes('7,460'))
    assert.ok(insideDetails.includes('178'))
    assert.ok(insideDetails.includes('Fetch'))
    assert.ok(insideDetails.includes('Extract'))
    assert.ok(insideDetails.includes('Tag'))
  })
})

test('status page renders Healthy state and handles null initialStats cleanly', async () => {
  await withStatusModule(Status => {
    const healthyMarkup = renderStatus(Status, {
      ...SAMPLE_STATS,
      crawl: { ...SAMPLE_STATS.crawl, pipeline_ok: true },
    })
    assert.ok(healthyMarkup.includes('Healthy'))

    const loadingMarkup = renderStatus(Status, null)
    assert.ok(loadingMarkup.includes('Loading current coverage'))
  })
})

test('status page shows missing counts and pipeline health as unknown, never 0 or Delayed', async () => {
  await withStatusModule(Status => {
    const markup = renderStatus(Status, {
      churches: { total: 5 },
      crawl: { stages: { fetch: { last_progress: '2026-12-09T17:57:45+00:00' } } },
      generated_at: '2026-12-09T23:05:00+00:00',
    })

    assert.ok(markup.includes('<span>Churches known</span><strong>5</strong>'))
    assert.ok(markup.includes('<span>Websites recorded</span><strong>Unknown</strong>'))
    assert.ok(markup.includes('<span>Website summaries</span><strong>Unknown</strong>'))
    assert.doesNotMatch(markup, /<strong>0<\/strong>|% of the directory/)

    assert.doesNotMatch(markup, /Delayed|Healthy|On schedule/)
    assert.match(markup, /<span>Reading pipeline<\/span><strong>Unknown<\/strong>/)
    assert.ok(markup.includes('pipeline-badge status-unknown'))
    assert.match(markup, /<dt>Fetch<\/dt><dd><span class="stage-unknown">Unknown<\/span>/)
  })
})

test('status page with no churches object shows every count as unknown', async () => {
  await withStatusModule(Status => {
    const markup = renderStatus(Status, { crawl: { pipeline_ok: false } })
    assert.equal((markup.match(/<strong>Unknown<\/strong>/g) || []).length, 3)
    assert.ok(markup.includes('Delayed'))
  })
})

test('status page server-renders the visit-ready hero, funnel, metros, languages, rules and freshness', async () => {
  const { SAMPLE_COVERAGE } = await import('../src/coverage.fixture.js')
  await withStatusModule(Status => {
    const markup = renderStatus(Status, SAMPLE_STATS, SAMPLE_COVERAGE)

    // Hero: the national visit-ready count with its change, and no California-only wording.
    assert.match(markup, /<strong class="coverage-hero-number">5,953<\/strong>/)
    assert.ok(markup.includes('US churches verified'))
    assert.ok(markup.includes('+153 since last week (Dec 9, 2026)'))
    assert.doesNotMatch(markup, /California only|Not measured yet/i)

    // Funnel in order, without a California-only scope tag.
    const order = ['All listings', 'In scope', 'Has map coordinates', 'Address verified',
      'Confirmed active', 'Visit ready']
    const positions = order.map(label => markup.indexOf(`<span class="funnel-label">${label}`))
    assert.ok(positions.every(p => p !== -1), 'every funnel step renders')
    assert.deepEqual([...positions].sort((a, b) => a - b), positions)
    assert.ok(markup.includes('135,000'))
    assert.doesNotMatch(markup, /coverage-scope-tag/)

    // Metros: sortable headers; metros outside California show their real numbers.
    assert.match(markup, /<th scope="col" aria-sort="ascending" class="numeric col-rank"><button type="button" class="sort-button">Rank/)
    assert.ok(markup.includes('9%'))
    assert.ok(markup.includes('(112)'))
    assert.ok(markup.includes('12.4%'))

    // Languages, the rules anchor and the freshness footer.
    assert.ok(markup.includes('<th scope="row">Spanish</th>'))
    assert.ok(markup.includes('id="how-we-check"'))
    assert.ok(markup.includes('re-check found the cited words'))
    assert.ok(markup.includes('Data as of Dec 16, 2026'))
    assert.ok(markup.includes('run c7e3223f'))

    // Directory counts and the collapsed pipeline are still there.
    assert.ok(markup.includes('133,026'))
    assert.doesNotMatch(markup, /<details[^>]*\bopen\b/)

    // Coverage change between runs says the count now covers the whole US.
    const switched = renderStatus(Status, SAMPLE_STATS, {
      ...SAMPLE_COVERAGE,
      previous_week: { status: 'coverage_changed', run_id: 'b'.repeat(32), as_of_date: '2026-12-10', visit_ready_coverage: 'california_only' },
    })
    assert.ok(switched.includes('Now covers the whole US'))
    assert.ok(switched.includes('coverage-change-coverage_changed'))
  })
})

test('status page without an analytics record says it is loading, never shows zero', async () => {
  await withStatusModule(Status => {
    const markup = renderStatus(Status, SAMPLE_STATS, null)
    assert.ok(markup.includes('Loading the latest analytics run'))
    assert.doesNotMatch(markup, /coverage-hero-number/)
    // An older California-only record is not shown under national copy.
    const relabelled = renderStatus(Status, SAMPLE_STATS, { schema: 'public_numbers_v1', visit_ready_coverage: 'california_only', funnel: [] })
    assert.doesNotMatch(relabelled, /coverage-hero-number/)
    // The accuracy rules do not depend on the record.
    assert.ok(markup.includes('How we keep it accurate'))
  })
})

test('status prerender without live data carries no count from an earlier run', async () => {
  await withStatusModule(Status => {
    const markup = renderStatus(Status)
    assert.ok(markup.includes('Loading the latest analytics run'))
    assert.ok(markup.includes('Loading current coverage'))
    assert.doesNotMatch(markup, /coverage-hero-number|status-grid|5,953|133,026|8,492|8,481/)
  })
})
