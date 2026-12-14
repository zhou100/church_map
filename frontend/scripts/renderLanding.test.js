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

test('homepage renders live visible coverage counts from /api/stats', async () => {
  await withSsrServer(async server => {
    const { default: Landing } = await server.ssrLoadModule('/src/pages/Landing.jsx')
    const markup = renderLanding(Landing, SAMPLE_CHURCH, SAMPLE_STATS)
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

test('CoverageBand shows degraded fallback copy when /api/stats fails', async () => {
  await withSsrServer(async server => {
    const { default: CoverageBand } = await server.ssrLoadModule('/src/components/CoverageBand.jsx')
    const markup = renderToStaticMarkup(
      React.createElement(CoverageBand, { coverage: null, failed: true }),
    )
    assert.match(markup, /Live coverage counts are temporarily unavailable\./)
    assert.doesNotMatch(markup, /4,332|133,939|0 church websites/)
    assert.ok(markup.includes('href="/status"'))
  })
})
