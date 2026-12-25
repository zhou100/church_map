import { after, before, test } from 'node:test'
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'
import {
  CALL_FIRST_LABEL,
  isCallFirst,
  isStartingPoint,
  pickStartingPoints,
  verifiedBadge,
} from './churchProfile.js'
import { callFirstCount, callFirstFunnelRow, heroNumber } from './coverage.js'
import { SAMPLE_COVERAGE } from './coverage.fixture.js'

const root = fileURLToPath(new URL('../', import.meta.url))
let server
let MemoryRouter
let ChurchCard
let PrerenderedChurch
let Status

before(async () => {
  server = await createServer({
    root,
    appType: 'custom',
    logLevel: 'silent',
    server: { middlewareMode: true, hmr: false, ws: false },
    resolve: {
      alias: {
        'react-router-dom': fileURLToPath(new URL('../node_modules/react-router-dom/dist/index.mjs', import.meta.url)),
        'react-router/dom': fileURLToPath(new URL('../node_modules/react-router/dist/development/dom-export.mjs', import.meta.url)),
        'react-router': fileURLToPath(new URL('../node_modules/react-router/dist/development/index.mjs', import.meta.url)),
      },
    },
    ssr: { noExternal: ['react-router-dom', 'react-router'] },
  })
  ;({ MemoryRouter } = await server.ssrLoadModule('react-router-dom'))
  ;({ default: ChurchCard } = await server.ssrLoadModule('/src/components/ChurchCard.jsx'))
  ;({ default: PrerenderedChurch } = await server.ssrLoadModule('/src/components/PrerenderedChurch.jsx'))
  ;({ default: Status } = await server.ssrLoadModule('/src/pages/Status.jsx'))
})

after(async () => {
  await server?.close()
})

const CALL_FIRST_CHURCH = {
  id: 501,
  name: 'Cedar Valley Community Church',
  denomination: 'Non-denominational',
  address: '410 Cedar Ave',
  city: 'Springfield',
  state: 'OR',
  service_times: 'Sunday 10:00 AM',
  phone: '(555) 014-2200',
  website: 'https://cedarvalley.example.org',
  latitude: 44.0462,
  longitude: -123.022,
  review_count: 0,
  readiness_status: 'call_first',
  verified_at: '2026-12-16T12:00:00+00:00',
  verified_source_types: ['own_site'],
  fact_sources: {
    address: { source_url: 'https://cedarvalley.example.org/visit', source_type: 'own_site', checked_at: '2026-12-16T12:00:00+00:00' },
    service_times: { source_url: 'https://cedarvalley.example.org/visit', source_type: 'own_site', checked_at: '2026-12-16T12:00:00+00:00' },
  },
}

const VISIT_READY_CHURCH = {
  id: 502,
  name: 'Harbor Grace Fellowship',
  denomination: 'Baptist',
  address: '125 Harbor Way',
  city: 'Springfield',
  state: 'OR',
  service_times: 'Sunday 9:30 AM & 11:00 AM',
  phone: '(555) 014-2211',
  website: 'https://harborgrace.example.org',
  latitude: 44.05,
  longitude: -123.018,
  review_count: 0,
  readiness_status: 'visit_ready',
  verified_at: '2026-12-16T12:00:00+00:00',
  verified_source_types: ['own_site'],
}

test('call_first helper, verifiedBadge suppression, and starting-point exclusion', () => {
  assert.equal(CALL_FIRST_LABEL, 'Call or check the website before visiting')
  assert.equal(isCallFirst(CALL_FIRST_CHURCH), true)
  assert.equal(isCallFirst(VISIT_READY_CHURCH), false)
  assert.equal(isCallFirst({ id: 503, name: 'Plain Church' }), false)

  // Call-first never renders the green Verified badge even when facts have verified_at.
  assert.equal(verifiedBadge(CALL_FIRST_CHURCH), null)
  assert.ok(verifiedBadge(VISIT_READY_CHURCH)?.text.startsWith('Verified'))

  // Landing "Start here" picks never include call-first churches.
  assert.equal(isStartingPoint(CALL_FIRST_CHURCH), false)
  assert.equal(isStartingPoint(VISIT_READY_CHURCH), true)
  assert.deepEqual(
    pickStartingPoints([CALL_FIRST_CHURCH, VISIT_READY_CHURCH], 3).map(c => c.id),
    [VISIT_READY_CHURCH.id],
  )
})

test('ChurchCard shows the exact call-first label next to phone and website without Verified badge', () => {
  const interactiveHtml = renderToStaticMarkup(
    React.createElement(
      MemoryRouter,
      null,
      React.createElement(ChurchCard, { church: CALL_FIRST_CHURCH, onSelect: () => {} }),
    ),
  )
  assert.match(interactiveHtml, /Call or check the website before visiting/)
  assert.match(interactiveHtml, /tel:\(555\) 014-2200/)
  assert.match(interactiveHtml, /https:\/\/cedarvalley\.example\.org/)
  assert.doesNotMatch(interactiveHtml, /verified-badge/)

  // When rendered as a <Link>, contacts are spans (no nested <a> inside <a>).
  const linkHtml = renderToStaticMarkup(
    React.createElement(
      MemoryRouter,
      null,
      React.createElement(ChurchCard, { church: CALL_FIRST_CHURCH }),
    ),
  )
  assert.match(linkHtml, /Call or check the website before visiting/)
  assert.match(linkHtml, /\(555\) 014-2200/)
  assert.equal((linkHtml.match(/<a\b/g) || []).length, 1)

  // Normal visit-ready card keeps Verified badge and omits call-first label.
  const vrHtml = renderToStaticMarkup(
    React.createElement(
      MemoryRouter,
      null,
      React.createElement(ChurchCard, { church: VISIT_READY_CHURCH, onSelect: () => {} }),
    ),
  )
  assert.doesNotMatch(vrHtml, /Call or check the website before visiting/)
  assert.match(vrHtml, /verified-badge/)
})

test('PrerenderedChurch renders the call-first label beside phone and website', () => {
  const html = renderToStaticMarkup(React.createElement(PrerenderedChurch, { church: CALL_FIRST_CHURCH }))
  assert.match(html, /Call or check the website before visiting/)
  assert.match(html, /tel:\(555\) 014-2200/)
  assert.match(html, /https:\/\/cedarvalley\.example\.org/)
})

test('/status coverage keeps call_first separate, hidden when off/zero, shown under visit ready when on', () => {
  // Legacy coverage record without call_first (or setting OFF with call_first: 0)
  assert.equal(callFirstCount(SAMPLE_COVERAGE), null)
  assert.equal(callFirstFunnelRow(SAMPLE_COVERAGE), null)

  const offCoverage = {
    ...SAMPLE_COVERAGE,
    funnel: SAMPLE_COVERAGE.funnel.map(row => ({ ...row, call_first: 0 })),
  }
  assert.equal(callFirstCount({ ...offCoverage, national: offCoverage.funnel[1] }), 0)
  assert.equal(callFirstFunnelRow({ ...offCoverage, national: offCoverage.funnel[1] }), null)

  // Setting ON with synthetic call_first count
  const onCoverage = {
    ...SAMPLE_COVERAGE,
    funnel: SAMPLE_COVERAGE.funnel.map(row => (
      row.geo_scope === 'national' ? { ...row, call_first: 4480 } : { ...row, call_first: 12 }
    )),
  }
  const parsed = { ...onCoverage, national: onCoverage.funnel[1] }
  const hero = heroNumber(parsed)
  assert.equal(hero.visitReady, 5953) // Never added together (5953 + 4480 = 10433 must NOT appear)
  assert.equal(hero.callFirst, 4480)
  assert.equal(callFirstFunnelRow(parsed)?.count, 4480)

  const onHtml = renderToStaticMarkup(React.createElement(Status, { initialCoverage: onCoverage }))
  assert.match(onHtml, /5,953/)
  assert.match(onHtml, /4,480/)
  assert.match(onHtml, /Call or check the website before visiting/)
  assert.doesNotMatch(onHtml, /10,433/)
  assert.ok(onHtml.indexOf('5,953') < onHtml.indexOf('4,480'))

  const offHtml = renderToStaticMarkup(React.createElement(Status, { initialCoverage: offCoverage }))
  assert.match(offHtml, /5,953/)
  assert.doesNotMatch(offHtml, /Call or check the website before visiting/)
})

test('a result shows each language once with its strongest available source', () => {
  const html = renderToStaticMarkup(React.createElement(ChurchCard, {
    showVisitDetails: true,
    church: {
      ...VISIT_READY_CHURCH,
      service_languages: ['Spanish', 'Haitian Creole'],
      extracted_tags: { service_languages: ['spanish', 'Haitian Creole', 'French'] },
    },
    onSelect: () => {},
  }))
  assert.equal((html.match(/>Spanish</gi) || []).length, 1)
  assert.equal((html.match(/>Haitian Creole</gi) || []).length, 1)
  assert.match(html, /From their website<\/span><span class="website-card-chip">French/)
})
