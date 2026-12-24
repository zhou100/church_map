import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { after, before, beforeEach, test } from 'node:test'
import { JSDOM } from 'jsdom'
import React, { act } from 'react'
import { createRoot } from 'react-dom/client'
import { createServer } from 'vite'

// Regression for #189: a slow detail response for church A must not overwrite
// church B after an in-app switch, and feedback must stay bound to the church
// on screen. Isolated synthetic fixtures; no live API or database.

const root = fileURLToPath(new URL('../../', import.meta.url))

const dom = new JSDOM('<!doctype html><html><head></head><body></body></html>', {
  url: 'http://localhost/',
})
for (const name of [
  'window', 'document', 'navigator', 'localStorage', 'Element', 'HTMLElement', 'Node',
  'Event', 'MutationObserver', 'HTMLSelectElement', 'HTMLTextAreaElement',
  'HTMLInputElement', 'HTMLButtonElement', 'HTMLFormElement',
]) {
  Object.defineProperty(globalThis, name, {
    value: name === 'window' ? dom.window : dom.window[name],
    configurable: true,
    writable: true,
  })
}
globalThis.IS_REACT_ACT_ENVIRONMENT = true

let server
let ChurchDetail
let ChurchDetailPanel
let AuthProvider
let ReportWrongInfo
let VisitCheckin
let ReviewForm
let createMemoryRouter
let RouterProvider
let useParams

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
  ChurchDetail = (await server.ssrLoadModule('/src/pages/ChurchDetail.jsx')).default
  ChurchDetailPanel = (await server.ssrLoadModule('/src/components/ChurchDetailPanel.jsx')).default
  AuthProvider = (await server.ssrLoadModule('/src/context/AuthContext.jsx')).AuthProvider
  ReportWrongInfo = (await server.ssrLoadModule('/src/components/ReportWrongInfo.jsx')).default
  VisitCheckin = (await server.ssrLoadModule('/src/components/VisitCheckin.jsx')).default
  ReviewForm = (await server.ssrLoadModule('/src/components/ReviewForm.jsx')).default
  ;({ createMemoryRouter, RouterProvider, useParams } = await server.ssrLoadModule('react-router-dom'))
})

after(async () => {
  await server?.close()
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

function reply(body, status = 200) {
  return { status, body }
}

function deferred() {
  let resolve
  const promise = new Promise(r => { resolve = r })
  return { promise, resolve }
}

const churchA = {
  id: 1,
  name: 'Alpha Community Church',
  city: 'Austin',
  state: 'TX',
  address: '1 Alpha Way',
  service_times: 'Sun 9 AM',
  review_count: 1,
  avg_rating: null,
  few_ratings: [3],
}
const churchB = {
  id: 2,
  name: 'Beta Grace Church',
  city: 'Austin',
  state: 'TX',
  address: '2 Beta Way',
  service_times: 'Sun 11 AM',
  review_count: 1,
  avg_rating: null,
  few_ratings: [5],
}
const reviewsA = {
  dimensions: {},
  dimension_counts: {},
  reviews: [{ id: 11, rating: 3, comment: 'Alpha visitor review', created_at: '2026-12-01T00:00:00Z' }],
}
const reviewsB = {
  dimensions: {},
  dimension_counts: {},
  reviews: [{ id: 22, rating: 5, comment: 'Beta visitor review', created_at: '2026-12-02T00:00:00Z' }],
}
const similarA = [{ id: 3, name: 'Alpha Neighbor Church', city: 'Austin', state: 'TX' }]
const similarB = [{ id: 4, name: 'Beta Neighbor Church', city: 'Austin', state: 'TX' }]
const enrichA = { editorial: 'Alpha editorial', photos: [], hours: ['Alpha hours'], reviews: [] }
const enrichB = { editorial: 'Beta editorial', photos: [], hours: ['Beta hours'], reviews: [] }
const factsA = { facts: { service_time: { listed: 'Sun 9 AM Alpha', yes: 0, no: 0 } } }
const factsB = { facts: { service_time: { listed: 'Sun 11 AM Beta', yes: 1, no: 0 } } }

function createApi() {
  const calls = []
  const overrides = new Map()

  function handle(method, path, handler) {
    const key = `${method} ${path}`
    if (!overrides.has(key)) overrides.set(key, [])
    overrides.get(key).push(handler)
  }

  function defaultResult({ method, path }) {
    const churchMatch = path.match(/^\/api\/churches\/(\d+)$/)
    if (method === 'GET' && churchMatch) {
      const id = Number(churchMatch[1])
      if (id === 1) return reply(churchA)
      if (id === 2) return reply(churchB)
      return reply({ detail: 'Church not found' }, 404)
    }
    const reviewsMatch = path.match(/^\/api\/reviews\/(\d+)$/)
    if (method === 'GET' && reviewsMatch) {
      return reply(Number(reviewsMatch[1]) === 1 ? reviewsA : reviewsB)
    }
    const similarMatch = path.match(/^\/api\/churches\/(\d+)\/similar$/)
    if (method === 'GET' && similarMatch) {
      return reply(Number(similarMatch[1]) === 1 ? similarA : similarB)
    }
    const enrichMatch = path.match(/^\/api\/churches\/(\d+)\/enrich$/)
    if (method === 'POST' && enrichMatch) {
      return reply(Number(enrichMatch[1]) === 1 ? enrichA : enrichB)
    }
    const checkinsMatch = path.match(/^\/api\/churches\/(\d+)\/checkins$/)
    if (checkinsMatch) {
      const id = Number(checkinsMatch[1])
      if (method === 'GET') return reply(id === 1 ? factsA : factsB)
      return reply(id === 1 ? factsA : factsB, 201)
    }
    if (method === 'POST' && /^\/api\/churches\/\d+\/reports$/.test(path)) {
      return reply({ id: 99 }, 201)
    }
    if (method === 'POST' && path === '/api/reviews') return reply({ id: 77 }, 201)
    return reply({ detail: `unexpected ${method} ${path}` }, 404)
  }

  async function fetch(url, options = {}) {
    const method = options.method || 'GET'
    const { pathname } = new URL(String(url), 'http://localhost')
    const body = options.body ? JSON.parse(options.body) : null
    const call = { method, path: pathname, body }
    calls.push(call)
    const queue = overrides.get(`${method} ${pathname}`)
    const result = queue?.length
      ? await queue.shift()(call)
      : await defaultResult(call)
    return {
      ok: result.status >= 200 && result.status < 300,
      status: result.status,
      json: async () => result.body,
    }
  }

  return { calls, handle, fetch }
}

beforeEach(() => {
  dom.window.localStorage.clear()
  document.body.innerHTML = '<div id="root"></div>'
})

async function mountDetail(api, initialPath = '/church/1') {
  globalThis.fetch = api.fetch
  const routes = [{
    path: '/church/:id',
    element: React.createElement(AuthProvider, null, React.createElement(ChurchDetail)),
  }]
  const router = createMemoryRouter(routes, { initialEntries: [initialPath] })
  const container = document.getElementById('root')
  let root
  await act(async () => {
    root = createRoot(container)
    root.render(React.createElement(RouterProvider, { router }))
  })
  await settle()
  return { router, root }
}

async function unmount(root) {
  await act(async () => { root.unmount() })
}

function text(selector) {
  return document.querySelector(selector)?.textContent ?? ''
}

function changeSelect(select, value) {
  const setter = Object.getOwnPropertyDescriptor(dom.window.HTMLSelectElement.prototype, 'value').set
  setter.call(select, value)
  select.dispatchEvent(new dom.window.Event('change', { bubbles: true }))
}

function submit(form) {
  form.dispatchEvent(new dom.window.Event('submit', { bubbles: true, cancelable: true }))
}

async function startStaleRace(api) {
  const slowChurch = deferred()
  const slowReviews = deferred()
  const slowSimilar = deferred()
  api.handle('GET', '/api/churches/1', () => slowChurch.promise)
  api.handle('GET', '/api/reviews/1', () => slowReviews.promise)
  api.handle('GET', '/api/churches/1/similar', () => slowSimilar.promise)

  const { router, root } = await mountDetail(api, '/church/1')
  assert.ok(api.calls.some(c => c.method === 'GET' && c.path === '/api/churches/1'))

  await act(async () => {
    await router.navigate('/church/2')
  })
  await settle()

  assert.equal(text('h1'), churchB.name, 'B loads before the late A response')
  assert.match(document.body.textContent, /Beta visitor review/)

  return {
    root,
    async resolveA({ error = false } = {}) {
      await act(async () => {
        slowChurch.resolve(error ? reply({ detail: 'Alpha failed' }, 500) : reply(churchA))
        slowReviews.resolve(error ? reply({ detail: 'Alpha reviews failed' }, 500) : reply(reviewsA))
        slowSimilar.resolve(error ? reply({ detail: 'Alpha similar failed' }, 500) : reply(similarA))
        await flush()
      })
      await settle()
      await settle()
    },
  }
}

test('late detail, review, similar and enrichment responses for A never replace B', async () => {
  const api = createApi()
  const race = await startStaleRace(api)

  await race.resolveA()

  assert.equal(text('h1'), churchB.name)
  assert.equal(text('.address'), '2 Beta Way, Austin, TX')
  assert.match(document.body.textContent, /Beta visitor review/)
  assert.doesNotMatch(document.body.textContent, /Alpha visitor review/)
  assert.match(document.body.textContent, /Beta editorial/)
  assert.doesNotMatch(document.body.textContent, /Alpha editorial/)
  assert.match(document.body.textContent, /Sun 11 AM Beta/)
  assert.doesNotMatch(document.body.textContent, /Sun 9 AM Alpha/)
  assert.match(text('.similar-churches-grid'), /Beta Neighbor Church/)
  assert.doesNotMatch(text('.similar-churches-grid'), /Alpha Neighbor Church/)

  await unmount(race.root)
})

test('a late error for A does not replace B or show A errors on B', async () => {
  const api = createApi()
  const race = await startStaleRace(api)

  await race.resolveA({ error: true })

  assert.equal(text('h1'), churchB.name)
  assert.equal(text('.error-msg'), '')
  assert.doesNotMatch(document.body.textContent, /Alpha failed/)
  assert.doesNotMatch(document.body.textContent, /Failed to load/)
  assert.match(document.body.textContent, /Beta visitor review/)

  await unmount(race.root)
})

test('the search detail panel also ignores late responses when switching churches', async () => {
  const api = createApi()
  const slowChurch = deferred()
  const slowReviews = deferred()
  const slowSimilar = deferred()
  api.handle('GET', '/api/churches/1', () => slowChurch.promise)
  api.handle('GET', '/api/reviews/1', () => slowReviews.promise)
  api.handle('GET', '/api/churches/1/similar', () => slowSimilar.promise)
  globalThis.fetch = api.fetch

  const prefs = { languages: [], worship: [], kids: [] }
  function PanelRoute() {
    const params = useParams()
    return React.createElement(
      AuthProvider,
      null,
      React.createElement(ChurchDetailPanel, {
        churchId: Number(params.id), prefs, onBack() {}, onSelect() {},
      }),
    )
  }
  const router = createMemoryRouter([{ path: '/panel/:id', element: React.createElement(PanelRoute) }], {
    initialEntries: ['/panel/1'],
  })
  const container = document.getElementById('root')
  let root
  await act(async () => {
    root = createRoot(container)
    root.render(React.createElement(RouterProvider, { router }))
  })
  await settle()
  assert.ok(api.calls.some(c => c.method === 'GET' && c.path === '/api/churches/1'))

  await act(async () => { await router.navigate('/panel/2') })
  await settle()
  assert.equal(text('h1'), churchB.name)

  await act(async () => {
    slowChurch.resolve(reply(churchA))
    slowReviews.resolve(reply(reviewsA))
    slowSimilar.resolve(reply(similarA))
    await flush()
  })
  await settle()
  await settle()

  assert.equal(text('h1'), churchB.name)
  assert.match(document.body.textContent, /Beta visitor review/)
  assert.doesNotMatch(document.body.textContent, /Alpha visitor review/)
  assert.match(document.body.textContent, /Beta editorial/)
  assert.doesNotMatch(document.body.textContent, /Alpha editorial/)
  assert.ok(document.querySelector('.review-form'))

  await unmount(root)
})

test('report, check-in and rating submit to the church on screen after a stale race', async () => {
  dom.window.localStorage.setItem('churchmap_user', JSON.stringify({ user_id: 7, name: 'Test Visitor' }))
  dom.window.localStorage.setItem('churchmap_token', 'test-token')
  const api = createApi()
  const race = await startStaleRace(api)

  await race.resolveA()
  assert.equal(text('h1'), churchB.name)

  // Wrong-info report.
  const reportForm = document.querySelector('.report-form')
  assert.ok(reportForm)
  await act(async () => {
    changeSelect(reportForm.querySelector('select'), 'address')
    changeSelect(reportForm.querySelectorAll('select')[1], 'wrong')
    submit(reportForm)
    await flush()
    await flush()
  })
  const reportCall = api.calls.find(c => c.method === 'POST' && c.path.endsWith('/reports'))
  assert.equal(reportCall?.path, '/api/churches/2/reports')
  assert.match(document.body.textContent, /Thanks\. We'll check it/)

  // Anonymous after-visit check-in.
  const checkinForm = document.querySelector('.checkin-form')
  assert.ok(checkinForm)
  await act(async () => {
    checkinForm.querySelector('.checkin-choice').click()
  })
  await act(async () => {
    submit(checkinForm)
    await flush()
    await flush()
  })
  const checkinCall = api.calls.find(c => c.method === 'POST' && c.path.endsWith('/checkins'))
  assert.equal(checkinCall?.path, '/api/churches/2/checkins')
  assert.deepEqual(checkinCall?.body, { service_time: 'yes' })

  // Signed-in visit rating.
  const reviewForm = document.querySelector('.review-form')
  assert.ok(reviewForm)
  const star = reviewForm.querySelector('[role="group"][aria-label="overall rating"] button[aria-label="5 stars"]')
  assert.ok(star)
  await act(async () => { star.click() })
  await act(async () => {
    submit(reviewForm)
    await flush()
    await flush()
  })
  const reviewCall = api.calls.find(c => c.method === 'POST' && c.path === '/api/reviews')
  assert.equal(reviewCall?.body?.church_id, 2)

  await unmount(race.root)
})

test('a report submitted for A cannot show success on B', async () => {
  const api = createApi()
  const pending = deferred()
  api.handle('POST', '/api/churches/1/reports', () => pending.promise)
  globalThis.fetch = api.fetch

  const container = document.getElementById('root')
  let root
  const renderFor = async churchId => {
    await act(async () => {
      if (!root) root = createRoot(container)
      root.render(React.createElement(ReportWrongInfo, { churchId }))
    })
  }
  await renderFor(1)
  const form = document.querySelector('.report-form')
  await act(async () => {
    changeSelect(form.querySelector('select'), 'address')
    changeSelect(form.querySelectorAll('select')[1], 'wrong')
    submit(form)
    await flush()
  })
  assert.ok(api.calls.some(c => c.method === 'POST' && c.path === '/api/churches/1/reports'))

  await renderFor(2)
  await act(async () => {
    pending.resolve(reply({ id: 1 }, 201))
    await flush()
    await flush()
  })

  assert.doesNotMatch(document.body.textContent, /Thanks\. We'll check it/)
  assert.ok(document.querySelector('.report-form'), 'B still has its report form')

  await unmount(root)
})

test('a check-in submitted for A cannot mark B done or replace B facts', async () => {
  const api = createApi()
  const pending = deferred()
  api.handle('POST', '/api/churches/1/checkins', () => pending.promise)
  globalThis.fetch = api.fetch

  const container = document.getElementById('root')
  let root
  const renderFor = async churchId => {
    await act(async () => {
      if (!root) root = createRoot(container)
      root.render(React.createElement(VisitCheckin, { churchId }))
    })
    await settle()
  }
  await renderFor(1)
  assert.match(document.body.textContent, /Sun 9 AM Alpha/)
  const formA = document.querySelector('.checkin-form')
  await act(async () => { formA.querySelector('.checkin-choice').click() })
  await act(async () => { submit(formA) })
  assert.ok(api.calls.some(c => c.method === 'POST' && c.path === '/api/churches/1/checkins'))

  await renderFor(2)
  assert.match(document.body.textContent, /Sun 11 AM Beta/)
  await act(async () => {
    pending.resolve(reply(factsA, 201))
    await flush()
    await flush()
  })

  assert.match(document.body.textContent, /Sun 11 AM Beta/)
  assert.doesNotMatch(document.body.textContent, /Sun 9 AM Alpha/)
  assert.doesNotMatch(document.body.textContent, /Your check-in helps/)
  assert.ok(document.querySelector('.checkin-form'), 'B still has its check-in form')

  await unmount(root)
})

test('a rating submitted for A cannot show success on B', async () => {
  dom.window.localStorage.setItem('churchmap_user', JSON.stringify({ user_id: 7, name: 'Test Visitor' }))
  dom.window.localStorage.setItem('churchmap_token', 'test-token')
  const api = createApi()
  const pending = deferred()
  api.handle('POST', '/api/reviews', () => pending.promise)
  globalThis.fetch = api.fetch

  const container = document.getElementById('root')
  let root
  const renderFor = async churchId => {
    await act(async () => {
      if (!root) root = createRoot(container)
      root.render(React.createElement(
        AuthProvider,
        null,
        React.createElement(ReviewForm, { churchId, onSubmitted: async () => {} }),
      ))
    })
    await settle()
  }
  await renderFor(1)
  const formA = document.querySelector('.review-form')
  const starA = formA.querySelector('[role="group"][aria-label="overall rating"] button[aria-label="5 stars"]')
  await act(async () => { starA.click() })
  await act(async () => { submit(formA) })
  const call = api.calls.find(c => c.method === 'POST' && c.path === '/api/reviews')
  assert.equal(call?.body?.church_id, 1)

  await renderFor(2)
  await act(async () => {
    pending.resolve(reply({ id: 1 }, 201))
    await flush()
    await flush()
  })

  assert.doesNotMatch(document.body.textContent, /Thanks for rating your visit/)
  assert.equal(document.querySelector('.review-form')?.tagName, 'FORM', 'B still has its rating form')

  await unmount(root)
})

test('profiles surface fact_sources links, directions, and kids ahead of beliefs, and mark missing visit facts', async () => {
  const api = createApi()
  api.handle('GET', '/api/churches/10', () => reply({
    id: 10,
    name: 'Verified Brooklyn Chapel',
    city: 'Brooklyn',
    state: 'NY',
    address: '100 Atlantic Ave',
    service_times: 'Sundays at 10:30 AM',
    latitude: 40.68,
    longitude: -73.99,
    website: 'https://verified.example',
    website_summary: 'Founded in 1920.',
    extracted_tags: { theology_summary: 'Historic creed.' },
    verified_at: '2026-12-12T05:00:00+00:00',
    verified_source_types: ['own_site'],
    fact_sources: {
      address: { source_url: 'https://verified.example/visit', source_type: 'own_site', checked_at: '2026-12-12T05:00:00+00:00' },
      service_times: { source_url: 'https://verified.example/times', source_type: 'own_site', checked_at: '2026-12-12T05:00:00+00:00' },
    },
    kids_programs: [{
      program_type: 'during_service',
      age_bands: ['children'],
      name_stated: 'Chapel Kids',
      source_url: 'https://verified.example/kids',
      checked_at: '2026-12-12T05:00:00+00:00',
    }],
    review_count: 0,
  }))
  api.handle('GET', '/api/reviews/10', () => reply({ dimensions: {}, dimension_counts: {}, reviews: [] }))
  api.handle('GET', '/api/churches/10/similar', () => reply([]))
  api.handle('POST', '/api/churches/10/enrich', () => reply({ photos: ['https://example.test/old.jpg'], hours: ['Sunday: 9 AM'], reviews: [] }))
  api.handle('GET', '/api/churches/10/checkins', () => reply({ facts: {} }))

  const { root } = await mountDetail(api, '/church/10')
  const html = document.body.innerHTML
  assert.ok(html.includes('https://verified.example/visit'))
  assert.ok(html.includes('https://verified.example/times'))
  assert.ok(html.includes('Directions'))
  assert.ok(html.includes('Sunday: 9 AM'))
  assert.doesNotMatch(html, /detail-photo-main|example\.test\/old\.jpg/)
  assert.ok(html.includes('Chapel Kids'))
  // Kids & youth evidence renders ahead of AboutSection (history/beliefs).
  assert.ok(html.indexOf('programs-section') < html.indexOf('about-section'))
  await unmount(root)

  // Low-coverage / unmapped church marks every missing visit fact explicitly.
  api.handle('GET', '/api/churches/11', () => reply({
    id: 11,
    name: 'Unmapped Frontier Fellowship',
    city: 'Cheyenne',
    state: 'WY',
    address: '',
    service_times: null,
    latitude: null,
    longitude: null,
    website: null,
    fact_sources: {},
    kids_programs: [],
    review_count: 0,
  }))
  api.handle('GET', '/api/reviews/11', () => reply({ dimensions: {}, dimension_counts: {}, reviews: [] }))
  api.handle('GET', '/api/churches/11/similar', () => reply([]))
  api.handle('POST', '/api/churches/11/enrich', () => reply({ photos: [], hours: [], reviews: [] }))
  api.handle('GET', '/api/churches/11/checkins', () => reply({ facts: {} }))

  const second = await mountDetail(api, '/church/11')
  const text = document.body.textContent
  assert.match(text, /Street address not confirmed yet/)
  assert.match(text, /Sunday time not confirmed yet/)
  assert.match(text, /Directions unavailable — location not mapped yet\./)
  assert.doesNotMatch(text, /Get directions/)
  await unmount(second.root)
})
