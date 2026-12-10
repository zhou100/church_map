import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import test from 'node:test'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'
import { renderLanding } from './renderLanding.js'

test('homepage prerender preserves adjacent text boundaries for hydration', async () => {
  const root = fileURLToPath(new URL('../', import.meta.url))
  const routerShim = fileURLToPath(new URL('./prerenderRouterShim.js', import.meta.url))
  const server = await createServer({
    root,
    appType: 'custom',
    logLevel: 'error',
    server: { middlewareMode: true, hmr: false },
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
    const { default: Landing } = await server.ssrLoadModule('/src/pages/Landing.jsx')
    const markup = renderLanding(Landing, {
      id: 7,
      name: 'Grace & Peace',
      city: 'Brooklyn',
      state: 'NY',
      denomination: 'Baptist',
    })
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
  } finally {
    await server.close()
  }
})
