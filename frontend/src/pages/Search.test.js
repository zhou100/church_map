import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { after, before, beforeEach, test } from 'node:test'
import { JSDOM } from 'jsdom'
import React, { act } from 'react'
import { createRoot } from 'react-dom/client'
import { createServer } from 'vite'

// Synthetic DOM tests for empty-results filter reset (#155).
// No live API or database dependency.

const root = fileURLToPath(new URL('../../', import.meta.url))

const dom = new JSDOM('<!doctype html><html><head></head><body></body></html>', {
  url: 'http://localhost/search',
})
for (const name of [
  'window', 'document', 'navigator', 'localStorage', 'sessionStorage',
  'HTMLElement', 'Node', 'Event', 'MutationObserver', 'HTMLInputElement',
  'HTMLButtonElement', 'HTMLFormElement',
]) {
  Object.defineProperty(globalThis, name, {
    value: name === 'window' ? dom.window : dom.window[name],
    configurable: true,
    writable: true,
  })
}
dom.window.matchMedia = () => ({
  matches: false,
  addEventListener() {},
  removeEventListener() {},
})
globalThis.IS_REACT_ACT_ENVIRONMENT = true

let server
let Search
let AuthProvider
let createMemoryRouter
let RouterProvider

before(async () => {
  server = await createServer({
    root,
    appType: 'custom',
    logLevel: 'error',
    server: { middlewareMode: true, ws: false },
    resolve: {
      alias: {
        'react-router-dom': fileURLToPath(new URL('../../node_modules/react-router-dom/dist/index.mjs', import.meta.url)),
        'react-router/dom': fileURLToPath(new URL('../../node_modules/react-router/dist/development/dom-export.mjs', import.meta.url)),
        'react-router': fileURLToPath(new URL('../../node_modules/react-router/dist/development/index.mjs', import.meta.url)),
      },
    },
    ssr: { noExternal: ['react-router-dom', 'react-router'] },
  })
  Search = (await server.ssrLoadModule('/src/pages/Search.jsx')).default
  AuthProvider = (await server.ssrLoadModule('/src/context/AuthContext.jsx')).AuthProvider
  ;({ createMemoryRouter, RouterProvider } = await server.ssrLoadModule('react-router-dom'))
})

after(async () => {
  await server?.close()
})

beforeEach(() => {
  dom.window.localStorage.clear()
  dom.window.sessionStorage.clear()
  document.body.innerHTML = '<div id="root"></div>'
})

function flush() {
  return new Promise(resolve => setTimeout(resolve, 0))
}

async function settle() {
  await act(async () => {
    await flush()
    await flush()
  })
}

async function mountSearch(initialUrl, fetchImpl, onRouter) {
  globalThis.fetch = fetchImpl
  const router = createMemoryRouter([{ path: '/search', element: React.createElement(Search) }], {
    initialEntries: [initialUrl],
  })
  onRouter?.(router)
  const container = document.getElementById('root')
  const reactRoot = createRoot(container)
  await act(async () => {
    reactRoot.render(React.createElement(AuthProvider, null, React.createElement(RouterProvider, { router })))
  })
  await settle()
  return reactRoot
}

test('empty results hide zeroMatch contradiction and offer Reset filters that clears preferences and locked radius', async () => {
  dom.window.localStorage.setItem(
    'churchmap_preferences',
    JSON.stringify({ languages: [], worship: [], kids: ['kids_ministry'] }),
  )
  const requests = []
  const reactRoot = await mountSearch('/search?city=Sparse&state=WY&near=1&center=city&miles=5', async url => {
    requests.push(String(url))
    const parsed = new URL(String(url), 'http://localhost')
    // Locked 5-mile search returns 0 churches; automatic search after reset returns 1 church.
    const isAuto = parsed.searchParams.get('auto_radius') === '1'
    const rows = isAuto ? [{ id: 1, name: 'Valley Chapel', city: 'Sparse', state: 'WY', distance_miles: 12, total_count: 1 }] : []
    return {
      ok: true,
      status: 200,
      headers: new Headers({
        'x-search-scope': isAuto ? 'auto' : 'radius',
        'x-search-radius-miles': isAuto ? '15.0' : '5.0',
        'x-search-widened': '0',
      }),
      json: async () => rows,
    }
  })

  // Contradictory zeroMatch ("These are still good places to start") must not appear on 0 rows.
  assert.equal(document.querySelector('.search-fit-nomatch'), null)
  const resetBtn = document.querySelector('.empty-reset-btn')
  assert.ok(resetBtn, 'Reset filters button rendered on empty results')
  assert.equal(resetBtn.textContent.trim(), 'Reset filters')

  await act(async () => { resetBtn.click() })
  await settle()

  assert.equal(dom.window.localStorage.getItem('churchmap_preferences'), null)
  assert.ok(requests.some(u => u.includes('auto_radius=1')), 'Reset switches locked radius back to automatic')
  assert.match(document.body.textContent, /Valley Chapel/)

  await act(async () => { reactRoot.unmount() })
})

test('zero preference matches on non-empty results offer inline Reset filters', async () => {
  dom.window.localStorage.setItem(
    'churchmap_preferences',
    JSON.stringify({ languages: [], worship: [], kids: ['kids_ministry'] }),
  )
  const reactRoot = await mountSearch('/search?city=Smalltown&state=WY', async () => ({
    ok: true,
    status: 200,
    headers: new Headers({ 'x-search-scope': 'auto', 'x-search-radius-miles': '25.0', 'x-search-widened': '1', 'x-search-full-matches': '0' }),
    json: async () => [{ id: 2, name: 'Smalltown Chapel', city: 'Smalltown', state: 'WY', distance_miles: 1.0, total_count: 1 }],
  }))

  const nomatch = document.querySelector('.search-fit-nomatch')
  assert.ok(nomatch, 'zeroMatch notice rendered for non-empty unmatched results')
  const resetBtn = nomatch.querySelector('button')
  assert.equal(resetBtn?.textContent.trim(), 'Reset filters')

  await act(async () => { resetBtn.click() })
  await settle()

  assert.equal(dom.window.localStorage.getItem('churchmap_preferences'), null)
  assert.equal(document.querySelector('.search-fit-nomatch'), null)

  await act(async () => { reactRoot.unmount() })
})

test('city-bound radius empty state does not claim unmapped churches never appear', async () => {
  const reactRoot = await mountSearch('/search?city=Sparse&state=WY&near=1&center=city&miles=5', async () => ({
    ok: true,
    status: 200,
    headers: new Headers({
      'x-search-scope': 'radius',
      'x-search-radius-miles': '5.0',
      'x-search-widened': '0',
    }),
    json: async () => [],
  }))

  const empty = document.querySelector('.empty-state')
  assert.ok(empty, 'empty state rendered for empty 5-mile city radius search')
  const text = empty.textContent
  assert.doesNotMatch(text, /Churches without coordinates cannot appear in a distance search\./)
  assert.match(text, /No churches found within 5 miles of the approximate center of Sparse\./)
  assert.match(text, /included for Sparse/i)

  await act(async () => { reactRoot.unmount() })
})

test('city-bound radius search renders mixed mapped and unmapped rows with accurate list-end copy', async () => {
  const reactRoot = await mountSearch('/search?city=Sparse&state=WY&near=1&center=city&miles=5', async () => ({
    ok: true,
    status: 200,
    headers: new Headers({
      'x-search-scope': 'radius',
      'x-search-radius-miles': '5.0',
      'x-search-widened': '0',
      'x-search-unmapped-count': '1',
    }),
    json: async () => [
      { id: 10, name: 'Mapped Chapel', city: 'Sparse', state: 'WY', latitude: 41.14, longitude: -104.82, distance_miles: 1.2, total_count: 2 },
      { id: 11, name: 'Unmapped Fellowship', city: 'Sparse', state: 'WY', latitude: null, longitude: null, distance_miles: null, total_count: 2 },
    ],
  }))

  assert.equal(document.querySelector('.empty-state'), null)
  const text = document.body.textContent
  assert.match(text, /Mapped Chapel/)
  assert.match(text, /Unmapped Fellowship/)
  const listEnd = document.querySelector('.list-end')
  assert.ok(listEnd, 'list-end note rendered after loading all rows')
  assert.match(listEnd.textContent, /within 5 mi, plus 1 in Sparse without a location\./)

  await act(async () => { reactRoot.unmount() })
})

test('profile history keeps the filtered search and restores scroll on both Back actions', async () => {
  const searchUrl = '/search?city=Brooklyn&state=NY&near=1&center=city&miles=5'
  const church = { id: 7, name: 'Grace Chapel', city: 'Brooklyn', state: 'NY', total_count: 1 }
  let router
  let listRequests = 0
  const root = await mountSearch(searchUrl, async input => {
    const path = new URL(String(input), 'http://localhost').pathname
    if (path === '/api/churches') listRequests++
    const payload = {
      '/api/churches': [church],
      '/api/churches/7': church,
      '/api/churches/7/enrich': { hours: ['Sunday: 9 AM'], photos: ['https://example.test/old.jpg'] },
      '/api/churches/7/similar': [],
      '/api/reviews/7': { reviews: [] },
    }[path]
    return { ok: true, status: 200, headers: new Headers(), json: async () => payload }
  }, value => { router = value })

  const results = document.querySelector('.search-page')
  results.scrollTop = 640
  await act(async () => document.querySelector('.church-list [role="button"]').click())
  for (let i = 0; i < 20 && !document.querySelector('.profile-cover'); i++) await settle()
  assert.equal(router.state.location.search, searchUrl.slice('/search'.length))
  assert.equal(router.state.location.state.churchId, 7)
  assert.equal(document.querySelectorAll('.detail-panel .back-link').length, 1)
  assert.match(document.querySelector('.detail-panel .back-link').textContent, /Churches near Brooklyn/)
  assert.equal(document.querySelector('.detail-photo-main'), null)
  await act(async () => router.navigate(-1))
  assert.equal(results.scrollTop, 640)
  assert.ok(document.querySelector('.church-list'))
  await act(async () => router.navigate(1))
  for (let i = 0; i < 20 && !document.querySelector('.profile-cover'); i++) await settle()
  assert.match(document.querySelector('.profile-cover h1').textContent, /Grace Chapel/)
  await act(async () => document.querySelector('.profile-cover .back-link').click())
  assert.equal(results.scrollTop, 640)
  assert.equal(listRequests, 1)
  await act(async () => root.unmount())
})
