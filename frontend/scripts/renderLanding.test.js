import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import test from 'node:test'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'
import { renderLanding } from './renderLanding.js'

const SAMPLE_CHURCH = {
  id: 7,
  name: 'Grace & Peace',
  city: 'Brooklyn',
  state: 'NY',
  denomination: 'Baptist',
}

const SAMPLE_STATS = {
  churches: {
    total: 134987,
    with_website: 9581,
    with_website_pct: 7.1,
    with_summary: 6586,
    visible: {
      total: 133026,
      with_website: 8980,
      with_website_pct: 6.8,
      with_summary: 6213,
    },
  },
}

async function withSsrServer(fn) {
  const root = fileURLToPath(new URL('../', import.meta.url))
  const routerShim = fileURLToPath(new URL('./prerenderRouterShim.js', import.meta.url))
  const server = await createServer({
    root,
    appType: 'custom',
    logLevel: 'error',
    server: { middlewareMode: true, ws: false },
    plugins: [{
      name: 'test-prerender-router-shim',
      enforce: 'pre',
      resolveId(source, importer) {
        if (importer?.endsWith('/src/pages/Landing.jsx') && source === '../router') {
          return routerShim
        }
        return null
      },
    }],
  })
  try {
    return await fn(server)
  } finally {
    await server.close()
  }
}

test('homepage prerender preserves adjacent text boundaries and omits hard-coded counts', async () => {
  await withSsrServer(async server => {
    const { default: Landing } = await server.ssrLoadModule('/src/pages/Landing.jsx')
    const markup = renderLanding(Landing, SAMPLE_CHURCH)
    // These are distinct text children in Landing. Static rendering merges
    // them, producing React 425/418 and a full client render during hydration.
    assert.ok(markup.includes('<p>Brooklyn, NY<!-- --> · Baptist</p>'))
    assert.ok(markup.includes('Grace &amp; Peace'))
    assert.ok(markup.includes('href="/search"'))
    assert.match(markup, /aria-expanded="false" aria-controls="([^"]+)"/)
    assert.match(markup, /class="fit-panel" id="[^"]+" hidden=""/)
    assert.doesNotMatch(markup, /<dialog/)
    assert.match(markup, /src="\/editorial\/editorial-mission\.webp"/)
    // Bringing kids shows the three new options and omits Weekday childcare and age bands.
    assert.ok(markup.includes('During the service'))
    assert.ok(markup.includes('Kids ministry'))
    assert.ok(markup.includes('Youth group'))
    assert.ok(!markup.includes('Weekday childcare'))
    assert.ok(!markup.includes('Under 5'))
    assert.ok(!markup.includes('K–5th grade'))
    assert.ok(!markup.includes('6th–12th grade'))

    const { default: ProgramsSection } = await server.ssrLoadModule('/src/components/ProgramsSection.jsx')
    // Profile quotes the matched option + program name and still renders weekday care.
    const matchedHtml = renderToStaticMarkup(React.createElement(ProgramsSection, {
      church: {
        kids_programs: [
          { program_type: null, age_bands: [], name_stated: 'Promiseland' },
          { program_type: 'weekday_care', age_bands: ['preschool'], name_stated: 'Grace Preschool' },
        ],
      },
      prefs: { languages: [], worship: [], kids: ['kids_ministry'] },
    }))
    assert.ok(matchedHtml.includes('Kids ministry: Promiseland'))
    assert.ok(matchedHtml.includes('Weekday childcare or school'))
    assert.ok(matchedHtml.includes('Grace Preschool'))

    // Unknown program info shows "No program info yet" when a kids option is selected, and stays hidden otherwise.
    const unknownHtml = renderToStaticMarkup(React.createElement(ProgramsSection, {
      church: {},
      prefs: { languages: [], worship: [], kids: ['during_service'] },
    }))
    assert.ok(unknownHtml.includes('No program info yet'))
    const noPrefsHtml = renderToStaticMarkup(React.createElement(ProgramsSection, {
      church: {},
      prefs: { languages: [], worship: [], kids: [] },
    }))
    assert.equal(noPrefsHtml, '')
    assert.doesNotMatch(markup, /4,332|133,939/)
    assert.match(markup, /We read church websites across the U\.S\./)
  })
})

test('homepage renders live visit-ready and visible directory counts from the APIs', async () => {
  const { SAMPLE_COVERAGE } = await import('../src/coverage.fixture.js')
  await withSsrServer(async server => {
    const { default: Landing } = await server.ssrLoadModule('/src/pages/Landing.jsx')
    const markup = renderLanding(Landing, SAMPLE_CHURCH, SAMPLE_STATS, SAMPLE_COVERAGE)
    assert.match(markup, /<strong class="coverage-band-number">5,953<\/strong>/)
    assert.ok(markup.includes('US churches verified. You can plan a visit from them.'))
    assert.ok(markup.includes('<strong>6,213</strong>'))
    assert.ok(markup.includes('<strong>133,026</strong>'))
    assert.doesNotMatch(markup, /4,332|133,939|134,987/)
  })
})

test('the homepage never fills empty ratings with example scores', async () => {
  await withSsrServer(async server => {
    const { default: Landing } = await server.ssrLoadModule('/src/pages/Landing.jsx')
    const markup = renderLanding(Landing, SAMPLE_CHURCH)
    // Placeholder ratings read as real data. The landing page must not render
    // the old example set; a church's real dimensions are the only source.
    assert.doesNotMatch(markup, /example ratings/i)
    for (const placeholder of ['4.6', '4.8', '4.2', '4.0', '3.4', '3.8']) {
      assert.ok(!markup.includes(placeholder), `placeholder rating ${placeholder} rendered`)
    }

    // The same component still renders real review data, and unknown
    // dimensions stay visibly unknown rather than becoming a score.
    const { default: DimensionBars } = await server.ssrLoadModule('/src/components/DimensionBars.jsx')
    const real = renderToStaticMarkup(React.createElement(DimensionBars, {
      dimensions: { worship_energy: 4.6, community_warmth: 4.8 },
      counts: { worship_energy: 3, community_warmth: 4 },
    }))
    assert.match(real, /Worship energy/)
    assert.match(real, />4\.6</)
    assert.match(real, />4\.8</)
    const unknown = renderToStaticMarkup(React.createElement(DimensionBars, {
      dimensions: { worship_energy: null },
    }))
    assert.doesNotMatch(unknown, /4\.6/)
    assert.match(unknown, /No ratings yet/)
    // #160: an average needs three visitors; with fewer, each rating shows instead.
    const few = renderToStaticMarkup(React.createElement(DimensionBars, {
      dimensions: { worship_energy: 4.6 },
      counts: { worship_energy: 2 },
      reviews: [{ worship_energy: 5 }, { worship_energy: 4 }],
    }))
    assert.doesNotMatch(few, /4\.6/)
    assert.match(few, />5 · 4</)
    assert.match(few, /2 visitors/)
  })
})

test('homepage example leads with Sunday visit details, marks unknowns, offers verification link, and moves beliefs below', async () => {
  await withSsrServer(async server => {
    const { default: Landing } = await server.ssrLoadModule('/src/pages/Landing.jsx')

    // Complete verified example: visit details appear before history and beliefs.
    const verifiedExample = {
      ...SAMPLE_CHURCH,
      address: '100 Prospect Ave',
      service_times: 'Sundays at 10:30 AM',
      kids_program: 'Nursery and elementary classes during service',
      website: 'https://gracepeace.example',
      website_summary: 'Founded in 1954 as a neighborhood congregation.',
      extracted_tags: {
        theology_summary: 'Historic Protestant teaching.',
        statement_of_faith: ['Scripture is authoritative.'],
      },
      verified_at: '2026-12-11T17:00:00+00:00',
      verified_source_types: ['own_site'],
      fact_sources: {
        service_times: { source_url: 'https://gracepeace.example/visit', source_type: 'own_site', checked_at: '2026-12-11T17:00:00+00:00' },
        address: { source_url: 'https://gracepeace.example/visit', source_type: 'own_site', checked_at: '2026-12-11T17:00:00+00:00' },
        kids_program: { source_url: 'https://gracepeace.example/kids', source_type: 'own_site', checked_at: '2026-12-11T17:00:00+00:00' },
      },
      review_count: 0,
    }
    const verifiedHtml = renderLanding(Landing, verifiedExample)
    assert.doesNotMatch(verifiedHtml, /every church/i)
    assert.ok(verifiedHtml.includes('Sundays at 10:30 AM'))
    assert.ok(verifiedHtml.includes('100 Prospect Ave, Brooklyn, NY'))
    assert.ok(verifiedHtml.includes('Nursery and elementary classes during service'))
    assert.ok(verifiedHtml.includes('No visitor ratings yet'))
    assert.ok(verifiedHtml.includes('https://gracepeace.example/visit'))
    assert.ok(verifiedHtml.includes('Verify on church website'))

    // Visit details strictly precede history/summary and beliefs.
    const visitIdx = verifiedHtml.indexOf('Sundays at 10:30 AM')
    const addressIdx = verifiedHtml.indexOf('100 Prospect Ave')
    const kidsIdx = verifiedHtml.indexOf('Nursery and elementary classes')
    const historyIdx = verifiedHtml.indexOf('Founded in 1954')
    const beliefsIdx = verifiedHtml.indexOf('What they teach')
    assert.ok(visitIdx > 0 && addressIdx > 0 && kidsIdx > 0 && historyIdx > 0 && beliefsIdx > 0)
    assert.ok(visitIdx < historyIdx && addressIdx < historyIdx && kidsIdx < historyIdx)
    assert.ok(historyIdx < beliefsIdx)

    // Partial example: missing fields are marked explicitly as unknown.
    const partialHtml = renderLanding(Landing, SAMPLE_CHURCH)
    assert.ok(partialHtml.includes('Not confirmed yet'))
    assert.ok(partialHtml.includes('Street address not confirmed yet'))
    assert.ok(partialHtml.includes('Not listed yet'))
    assert.ok(partialHtml.includes('No visitor ratings yet'))
    assert.ok(partialHtml.includes('No source link available yet'))
  })
})

test('CoverageBand shows the sentences without numbers when live counts fail', async () => {
  await withSsrServer(async server => {
    const { default: CoverageBand } = await server.ssrLoadModule('/src/components/CoverageBand.jsx')
    const markup = renderToStaticMarkup(
      React.createElement(CoverageBand, { coverage: null, visitReady: null }),
    )
    assert.match(markup, /US churches verified\. You can plan a visit from them\./)
    assert.match(markup, /We read church websites across the U\.S\. so you know more before you visit\./)
    assert.doesNotMatch(markup, /4,332|133,939|0 church websites|NaN|coverage-band-number/)
    assert.ok(markup.includes('href="/status"'))
  })
})

test('CoverageBand formats counts and omits malformed or unavailable numbers', async () => {
  await withSsrServer(async server => {
    const { default: CoverageBand } = await server.ssrLoadModule('/src/components/CoverageBand.jsx')
    const markup = renderToStaticMarkup(React.createElement(CoverageBand, {
      visitReady: 8492,
      coverage: { total: 133492, withSummary: 6433 },
    }))
    assert.match(markup, /<strong class="coverage-band-number">8,492<\/strong>/)
    assert.ok(markup.includes('<strong>6,433</strong> church websites'))
    assert.ok(markup.includes('<strong>133,492</strong> churches we know about'))
    assert.doesNotMatch(markup, /6,220|133,109/)

    for (const malformed of [
      { visitReady: '8492', coverage: { total: -1, withSummary: 6433 } },
      { visitReady: -1, coverage: { total: 133492, withSummary: '6433' } },
      { visitReady: 1.5, coverage: null },
    ]) {
      const fallback = renderToStaticMarkup(React.createElement(CoverageBand, malformed))
      assert.doesNotMatch(fallback, /coverage-band-number/)
      assert.match(fallback, /US churches verified\. You can plan a visit from them\./)
      assert.match(fallback, /We read church websites across the U\.S\./)
      assert.doesNotMatch(fallback, /NaN|0 church websites|-1/)
    }
  })
})
