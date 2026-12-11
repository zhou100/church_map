import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'
import test from 'node:test'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'

// Site-wide ODbL notice (#133): most directory rows came from the v1
// OpenStreetMap import, so every surface that lists churches credits
// OpenStreetMap contributors, not only fields a detail page attributes.
const root = fileURLToPath(new URL('../', import.meta.url))

async function withServer(fn) {
  const server = await createServer({
    root, appType: 'custom', logLevel: 'error', server: { middlewareMode: true, ws: false },
  })
  try { return await fn(server) } finally { await server.close() }
}

function assertNotice(html, where) {
  assert.match(html, /class="osm-data-notice[^"]*"/, `${where}: notice missing`)
  assert.match(html, /href="https:\/\/www\.openstreetmap\.org\/copyright"[^>]*>OpenStreetMap contributors<\/a>/, where)
  assert.match(html, /href="https:\/\/opendatacommons\.org\/licenses\/odbl\/"[^>]*>Open Database License<\/a>/, where)
}

test('the notice names OpenStreetMap contributors and the ODbL, with links', async () => {
  await withServer(async server => {
    const { default: OsmDataNotice } = await server.ssrLoadModule('/src/components/OsmDataNotice.jsx')
    assertNotice(renderToStaticMarkup(React.createElement(OsmDataNotice)), 'component')
  })
})

test('privacy page and static church profiles render the notice', async () => {
  await withServer(async server => {
    const { default: Privacy } = await server.ssrLoadModule('/src/pages/Privacy.jsx')
    const { default: PrerenderedChurch } = await server.ssrLoadModule('/src/components/PrerenderedChurch.jsx')
    assertNotice(renderToStaticMarkup(React.createElement(Privacy)), 'privacy')
    // A v1-import church with no OSM fills still gets the site-wide credit.
    const church = { id: 1, name: 'Grace Church', city: 'Austin', state: 'TX', osm_sources: {} }
    assertNotice(renderToStaticMarkup(React.createElement(PrerenderedChurch, { church })), 'prerendered profile')
  })
})

test('search (above the card list), landing footer and both detail views include the notice', async () => {
  // These pages need a router and browser APIs to render, so check the source.
  const read = path => readFile(new URL(`../src/${path}`, import.meta.url), 'utf8')
  const search = await read('pages/Search.jsx')
  const notice = search.indexOf('<OsmDataNotice')
  assert.ok(notice > 0, 'search page renders the notice')
  // Before the list, not after it: an infinite list may never reach its end.
  assert.ok(notice < search.indexOf('className="church-list"'), 'notice sits above the card list')
  // Outside the empty-state branch, so it shows with zero results too.
  assert.ok(notice < search.indexOf('settled && rows.length === 0'), 'notice is outside the empty-state branch')
  const landing = await read('pages/Landing.jsx')
  assert.match(landing.slice(landing.indexOf('<footer')), /<OsmDataNotice/, 'landing footer')
  for (const path of ['pages/ChurchDetail.jsx', 'components/ChurchDetailPanel.jsx']) {
    assert.match(await read(path), /<OsmDataNotice/, path)
  }
})
