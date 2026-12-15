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

async function mountSearch(initialUrl, fetchImpl) {
  globalThis.fetch = fetchImpl
  const router = createMemoryRouter([{ path: '/search', element: React.createElement(Search) }], {
    initialEntries: [initialUrl],
  })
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
