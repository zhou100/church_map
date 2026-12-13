import assert from 'node:assert/strict'
import { test } from 'node:test'
import { detectLocation, listChurches } from './client.js'
import { zeroMatchSentence } from '../churchProfile.js'
import { apiRequest, queryFromParams } from '../searchScope.js'

const prefs = { languages: ['Vietnamese'], worship: [], kids: ['during_service', 'youth_group'] }

function capture(t, page = []) {
  const urls = []
  t.mock.method(globalThis, 'fetch', async url => {
    urls.push(new URL(url, 'https://test.local').searchParams)
    return { ok: true, json: async () => page }
  })
  return urls
}

test('a city search asks for one automatic local page, never every page', async t => {
  const urls = capture(t, Array.from({ length: 20 }, (_, id) => ({ id })))
  const query = queryFromParams(new URLSearchParams('city=San Francisco&state=CA'))
  const { search, options } = apiRequest(query, { languages: [], worship: [], kids: false })
  const rows = await listChurches(search, { ...options, limit: 20 })
  assert.equal(rows.length, 20)
  assert.equal(urls.length, 1)
  assert.equal(urls[0].get('city'), 'San Francisco')
  assert.equal(urls[0].get('sort'), 'nearest')
  // The automatic local area (15 mi, widened once to 25) is the scope.
  assert.equal(urls[0].get('auto_radius'), '1')
  for (const key of ['radius_miles', 'lat', 'lon', 'prefer_language']) assert.equal(urls[0].has(key), false)
})

test('an old saved kids: true asks for every kids option', async t => {
  const urls = capture(t)
  const query = { ...queryFromParams(new URLSearchParams('city=Fresno&state=CA')), sort: 'forYou' }
  const { search, options } = apiRequest(query, { languages: [], worship: [], kids: true })
  await listChurches(search, { ...options, limit: 20 })
  assert.deepEqual(urls[0].getAll('prefer_kids_need'), ['during_service', 'kids_ministry', 'youth_group'])
  assert.equal(urls[0].has('prefer_kids_band'), false)
  assert.equal(urls[0].has('prefer_weekday_care'), false)
})

test('old saved bands and weekday_care map to prefer_kids_need', async t => {
  const urls = capture(t)
  const query = { ...queryFromParams(new URLSearchParams('city=Fresno&state=CA')), sort: 'forYou' }
  const { search, options } = apiRequest(query, {
    languages: [],
    worship: [],
    kids: { bands: ['youth'], weekday_care: true },
  })
  await listChurches(search, { ...options, limit: 20 })
  assert.deepEqual(urls[0].getAll('prefer_kids_need'), ['kids_ministry', 'youth_group'])
})

test('For you sends preferences so the server ranks the whole city before page one', async t => {
  const urls = capture(t)
  const query = { ...queryFromParams(new URLSearchParams('city=San Francisco&state=CA&lat=37.7&lon=-122.4')), sort: 'forYou' }
  const { search, options } = apiRequest(query, prefs)
  await listChurches(search, { ...options, limit: 20, offset: 40 })
  assert.equal(urls[0].get('sort'), 'for_you')
  assert.deepEqual(urls[0].getAll('prefer_language'), ['Vietnamese'])
  assert.deepEqual(urls[0].getAll('prefer_kids_need'), ['during_service', 'youth_group'])
  assert.equal(urls[0].has('prefer_kids_band'), false)
  assert.equal(urls[0].has('prefer_weekday_care'), false)
  assert.equal(urls[0].has('prefer_kids'), false)
  assert.equal(urls[0].get('offset'), '40')
  // "Near me" starts the automatic radius from the visitor's coordinates.
  assert.equal(urls[0].get('auto_radius'), '1')
  assert.equal(urls[0].get('lat'), '37.7')
  assert.equal(urls[0].get('lon'), '-122.4')
  assert.equal(urls[0].has('radius_miles'), false)
})

test('a nearby search keeps its chosen center and distance on every page', async t => {
  const urls = capture(t)
  const query = queryFromParams(new URLSearchParams('city=San Mateo&state=CA&near=1&clat=37.56&clon=-122.32&center=city&miles=25&sort=nearest'))
  for (const offset of [0, 20]) {
    const { search, options } = apiRequest(query, prefs)
    await listChurches(search, { ...options, limit: 20, offset })
  }
  for (const params of urls) {
    assert.equal(params.get('lat'), '37.56')
    assert.equal(params.get('lon'), '-122.32')
    assert.equal(params.get('radius_miles'), '25')
    assert.equal(params.has('city'), false)
    assert.equal(params.has('prefer_language'), false)
  }
})

test('a request can be abandoned when the visitor changes scope or sort', async t => {
  let seen
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    seen = options.signal
    return { ok: true, json: async () => [] }
  })
  const ctrl = new AbortController()
  await listChurches({ type: 'location', city: 'A', state: 'ZZ' }, { signal: ctrl.signal })
  assert.equal(seen, ctrl.signal)
})

test('a scoped page carries the effective circle and origin from the API', async t => {
  t.mock.method(globalThis, 'fetch', async () => ({
    ok: true,
    json: async () => [{ id: 1 }],
    headers: new Headers({
      'x-search-scope': 'auto',
      'x-search-radius-miles': '25.0',
      'x-search-widened': '1',
      'x-search-default-radius-miles': '15.0',
      'x-search-full-matches': '3',
      'x-search-min-full-matches': '5',
      'x-search-unmapped-count': '2',
      'x-search-origin-lat': '37.8',
      'x-search-origin-lon': '-122.2',
    }),
  }))
  const rows = await listChurches(
    { type: 'location', city: 'Oakland', state: 'CA', autoRadius: true },
    { limit: 20 },
  )
  assert.equal(rows.length, 1)
  assert.deepEqual(rows.searchScope, {
    auto: true,
    radiusMiles: 25,
    widened: true,
    defaultRadiusMiles: 15,
    fullMatchCount: 3,
    minFullMatches: 5,
    unmappedCount: 2,
    origin: { lat: 37.8, lon: -122.2 },
  })
})

test('later pages send the radius page one chose', async t => {
  const urls = capture(t)
  const query = queryFromParams(new URLSearchParams('city=Oakland&state=CA'))
  const { search, options } = apiRequest(query, prefs, { pinnedRadius: 25 })
  await listChurches(search, { ...options, limit: 20, offset: 20 })
  assert.equal(urls[0].get('auto_radius'), '1')
  assert.equal(urls[0].get('auto_radius_miles'), '25')
})

test('an explicit radius around a city center sends the city, not stale coordinates', async t => {
  const urls = capture(t)
  const query = queryFromParams(new URLSearchParams('city=Oakland&state=CA&near=1&center=city&miles=15'))
  const { search, options } = apiRequest(query, prefs)
  await listChurches(search, { ...options, limit: 20 })
  assert.equal(urls[0].get('city'), 'Oakland')
  assert.equal(urls[0].get('radius_miles'), '15')
  for (const key of ['lat', 'lon', 'auto_radius']) assert.equal(urls[0].has(key), false)
})

test('a denied location lookup says so instead of exposing a raw fetch error', async t => {
  t.mock.method(globalThis, 'fetch', async () => { throw new TypeError('Failed to fetch') })
  await assert.rejects(detectLocation, /Could not detect your location/)
})

test('no match on page one of a server-ranked list is not "more may match"', () => {
  const rows = Array.from({ length: 20 }, (_, id) => ({ id, website_summary: 'A church.' }))
  const ranked = zeroMatchSentence(rows, prefs, { city: 'San Francisco', limit: 20, ranked: true })
  assert.doesNotMatch(ranked, /may match|loaded/)
  assert.doesNotMatch(ranked, /\d+ churches/)
  assert.match(zeroMatchSentence(rows, prefs, { city: 'San Francisco', limit: 20 }), /loaded/)
})

test('name-derived language cannot satisfy a service-language preference', () => {
  const rows = [{ id: 1, language: 'Vietnamese', cultural_background: 'Vietnamese', website_summary: 'x' }]
  assert.match(zeroMatchSentence(rows, prefs, { city: 'X', limit: 2 }), /None|doesn't mention/)
})
