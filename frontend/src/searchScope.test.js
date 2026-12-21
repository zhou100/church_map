import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { fitScore } from './churchProfile.js'
import { takeSearchPrefetch } from './api/client.js'
import {
  DEFAULT_RADIUS_MILES, EMPTY_RESULTS, NEARBY_MILES, apiRequest, failPage, loadSnapshot, mergePage, originLabel, paramsFromQuery,
  prefetchFirstPage, queryFromParams, queryKey, radiusEmptyStateCopy, resolveSort, saveSnapshot,
} from './searchScope.js'

const prefs = { languages: ['Korean'], worship: [], kids: false }
const page = (from, n, total) => Array.from({ length: n }, (_, i) => ({ id: from + i, total_count: total }))

test('a city opens as the automatic local search around its approximate center', () => {
  const query = queryFromParams(new URLSearchParams('city=Oakland&state=CA'))
  assert.equal(query.scope.kind, 'city')
  assert.equal(resolveSort(query, { languages: [], worship: [], kids: false }), 'distance')
  assert.equal(originLabel(query), 'the approximate center of Oakland')
  const search = apiRequest(query, { languages: [], worship: [], kids: false }).search
  assert.equal(search.autoRadius, true)
  assert.equal(search.radiusMiles, undefined)
  assert.equal(search.lat, undefined)
  // "Near me" carries the visitor's coordinates, so the same automatic
  // radius starts from their location instead of the city center.
  const withYou = queryFromParams(new URLSearchParams('city=Oakland&state=CA&lat=37.8&lon=-122.2'))
  assert.equal(withYou.scope.kind, 'city')
  assert.equal(originLabel(withYou), 'your approximate location')
  assert.deepEqual(
    (({ lat, lon, autoRadius }) => ({ lat, lon, autoRadius }))(apiRequest(withYou, prefs).search),
    { lat: 37.8, lon: -122.2, autoRadius: true },
  )
  const circle = queryFromParams(new URLSearchParams('city=Oakland&state=CA&lat=37.8&lon=-122.2&near=1&center=you&miles=15'))
  assert.equal(originLabel(circle), 'your approximate location')
})

test('the radius starts at 15 and only an explicit choice locks another one', () => {
  assert.equal(DEFAULT_RADIUS_MILES, 15)
  assert.deepEqual(NEARBY_MILES, [5, 10, 15, 25, 50])
  // A malformed or missing explicit distance falls back to 15, never 10.
  for (const qs of [
    'city=A&state=ZZ&near=1',
    'city=A&state=ZZ&near=1&miles=7',
    'city=A&state=ZZ&near=1&miles=15',
  ]) {
    const query = queryFromParams(new URLSearchParams(qs))
    assert.equal(query.scope.kind, 'nearby')
    assert.equal(query.scope.miles, 15, qs)
    assert.equal(apiRequest(query, prefs).search.radiusMiles, 15)
  }
  const auto = queryFromParams(new URLSearchParams('city=A&state=ZZ'))
  const locked = queryFromParams(new URLSearchParams('city=A&state=ZZ&near=1&miles=15'))
  assert.notEqual(queryKey(auto, prefs), queryKey(locked, prefs))
  // The server resolves a city center itself, so an explicit radius needs no
  // second lookup and no coordinates in the URL.
  const cityCenter = queryFromParams(new URLSearchParams('city=A&state=ZZ&near=1&center=city&miles=25'))
  assert.equal(cityCenter.scope.center, null)
  const request = apiRequest(cityCenter, prefs).search
  assert.equal(request.radiusMiles, 25)
  assert.equal(request.lat, undefined)
  assert.equal(request.city, 'A')
})

test('For you turns on by itself with saved preferences; a chosen sort sticks', () => {
  const none = { languages: [], worship: [], kids: false }
  const auto = queryFromParams(new URLSearchParams('city=Oakland&state=CA'))
  assert.equal(resolveSort(auto, prefs), 'forYou')
  assert.equal(apiRequest(auto, prefs).options.sort, 'for_you')
  assert.equal(resolveSort(auto, none), 'distance')
  // The visitor picked Nearest: saved preferences no longer override it.
  const chosen = queryFromParams(new URLSearchParams('city=Oakland&state=CA&sort=nearest'))
  assert.equal(resolveSort(chosen, prefs), 'distance')
  // Nearest still orders by distance, but the automatic radius count uses
  // the same selected preferences as For you so toggling sort can't move it.
  assert.deepEqual(apiRequest(chosen, prefs).options.prefs, prefs)
  assert.equal(apiRequest(chosen, { languages: [], worship: [], kids: false }).options.prefs, null)
  // A name search keeps best match unless For you is picked.
  assert.equal(resolveSort(queryFromParams(new URLSearchParams('name=Grace')), prefs), 'relevance')
  // Auto and an explicit pick of the same order are the same list.
  assert.equal(queryKey(auto, prefs), queryKey({ ...auto, sort: 'forYou' }, prefs))
})

test('the prefetched first page is the exact request Search makes', async t => {
  const urls = []
  t.mock.method(globalThis, 'fetch', async url => { urls.push(url); return { ok: true, json: async () => [] } })
  globalThis.window = {}
  t.after(() => { delete globalThis.window })
  const params = new URLSearchParams('city=Oakland&state=CA')
  prefetchFirstPage(params, prefs)
  const query = queryFromParams(params)
  assert.ok(takeSearchPrefetch(queryKey(query, prefs)))
  assert.equal(new URL(urls[0], 'https://x').searchParams.get('sort'), 'for_you')
  assert.equal(new URL(urls[0], 'https://x').searchParams.get('prefer_language'), 'Korean')
  // Different preferences are a different list; that prefetch is not reused.
  prefetchFirstPage(params, prefs)
  assert.equal(takeSearchPrefetch(queryKey(query, { ...prefs, kids: true })), null)
})

test('scope, center, distance and sort survive the URL', () => {
  for (const qs of [
    'city=Oakland&state=CA',
    'city=Oakland&state=CA&sort=nearest',
    'city=Oakland&state=CA&lat=37.8&lon=-122.2&sort=for_you',
    'city=Oakland&state=CA&near=1&clat=37.8&clon=-122.27&center=city&miles=25',
    'city=Oakland&state=CA&near=1&center=city&miles=15',
    'name=Grace&sort=for_you',
  ]) {
    assert.equal(paramsFromQuery(queryFromParams(new URLSearchParams(qs))).toString(), new URLSearchParams(qs).toString())
  }
  // A malformed city-center circle has no coordinates; the server falls back
  // to the city's approximate center. A "you" circle without coordinates
  // falls back to the automatic local search.
  assert.equal(queryFromParams(new URLSearchParams('city=A&state=ZZ&near=1&clat=nan')).scope.center, null)
  assert.equal(queryFromParams(new URLSearchParams('city=A&state=ZZ&near=1&center=you')).scope.kind, 'city')
  assert.equal(queryFromParams(new URLSearchParams('city=A&state=ZZ&near=1&clat=1&clon=2&miles=7')).scope.miles, 15)
})

test('preferences change a location list but not a name list', () => {
  // Location: the automatic 15/25-mile choice counts full matches, so a
  // preference edit is a different list even while Nearest orders it.
  const query = queryFromParams(new URLSearchParams('city=A&state=ZZ&sort=nearest'))
  assert.notEqual(queryKey(query, prefs), queryKey(query, { ...prefs, kids: true }))
  const forYou = { ...query, sort: 'forYou' }
  assert.notEqual(queryKey(forYou, prefs), queryKey(forYou, { ...prefs, kids: true }))
  assert.equal(queryKey(forYou, prefs), queryKey(forYou, { ...prefs, languages: ['korean'] }))
  // A name search has no radius, so preferences don't change its list.
  const name = queryFromParams(new URLSearchParams('name=Grace&sort=nearest'))
  assert.equal(queryKey(name, prefs), queryKey(name, { ...prefs, kids: true }))
})

test('later pages pin the radius page one chose', () => {
  const query = queryFromParams(new URLSearchParams('city=A&state=ZZ'))
  const first = apiRequest(query, prefs).search
  assert.equal(first.autoRadiusMiles, undefined)
  const later = apiRequest(query, prefs, { pinnedRadius: 25 }).search
  assert.equal(later.autoRadius, true)
  assert.equal(later.autoRadiusMiles, 25)
})

test('pages append in order without repeats and stop at the total', () => {
  let state = mergePage({ ...EMPTY_RESULTS, status: 'loading' }, page(1, 20, 45), { offset: 0 })
  assert.deepEqual([state.rows.length, state.total, state.hasMore, state.nextOffset], [20, 45, true, 20])
  // A row that shifted onto page two is not shown twice.
  state = mergePage(state, [{ id: 20, total_count: 45 }, ...page(21, 19, 45)], { offset: 20 })
  assert.deepEqual([state.rows.length, state.nextOffset, state.hasMore], [39, 40, true])
  state = mergePage(state, page(40, 5, 45), { offset: 40 })
  assert.deepEqual([state.rows.length, state.hasMore], [44, false])
  assert.equal(new Set(state.rows.map(row => row.id)).size, state.rows.length)
})

test('a failed next page keeps the loaded rows; a failed first page shows none', () => {
  const loaded = mergePage(EMPTY_RESULTS, page(1, 20, 60), { offset: 0 })
  const failed = failPage({ ...loaded, status: 'more' }, 'Service unavailable', { offset: 20 })
  assert.equal(failed.rows.length, 20)
  assert.equal(failed.status, 'moreError')
  assert.equal(failed.hasMore, true)
  assert.equal(failPage(loaded, 'x', { offset: 0 }).rows, null)
})

test('an empty or short first page has an exact total', () => {
  assert.deepEqual(mergePage(EMPTY_RESULTS, [], { offset: 0 }).total, 0)
  assert.equal(mergePage(EMPTY_RESULTS, [{ id: 1 }], { offset: 0 }).hasMore, false)
})

test('returning restores only the same query, and not a stale one', () => {
  const store = new Map()
  const storage = { getItem: k => store.get(k) ?? null, setItem: (k, v) => store.set(k, v) }
  saveSnapshot({ key: 'a', rows: [{ id: 1 }], scrollTop: 640 }, storage)
  assert.equal(loadSnapshot('a', storage).scrollTop, 640)
  assert.equal(loadSnapshot('b', storage), null)
  assert.equal(loadSnapshot('a', storage, Date.now() + 31 * 60 * 1000), null)
  assert.equal(loadSnapshot('a', { getItem: () => { throw new Error('blocked') } }), null)
})

test('fitScore counts the same evidence as the server For you ranking', () => {
  const { prefs: parityPrefs, cases } = JSON.parse(readFileSync(new URL('./fitParityCases.json', import.meta.url)))
  for (const c of cases) {
    // As the list API returns it: verified languages split, review tags derived.
    const reviews = c.reviews || []
    const row = {
      ...c,
      service_languages: (c.service_languages || '').split(';').map(s => s.trim()).filter(Boolean),
      tags: reviews.length >= 3 && reviews.reduce((a, b) => a + b, 0) / reviews.length > 4 ? ['Kids programs'] : [],
    }
    assert.equal(fitScore(row, c.prefs ?? parityPrefs), c.score, c.name)
  }
})

test('radiusEmptyStateCopy distinguishes city-bound from uncity-bound distance searches', () => {
  const cityQuery = queryFromParams(new URLSearchParams('city=Sparse&state=WY&near=1&center=city&miles=5'))
  const cityCopy = radiusEmptyStateCopy(cityQuery, 5)
  assert.equal(cityCopy.headline, 'No churches found within 5 miles of the approximate center of Sparse.')
  assert.match(cityCopy.detail, /included for Sparse/i)
  assert.doesNotMatch(cityCopy.detail, /cannot appear in a distance search/i)

  const noCityQuery = { scope: { kind: 'nearby', city: '', state: '', centerSource: 'you', miles: 5 }, sort: null, you: { lat: 41.1, lon: -104.8 } }
  const noCityCopy = radiusEmptyStateCopy(noCityQuery, 5)
  assert.equal(noCityCopy.headline, 'No mapped churches within 5 miles of your approximate location.')
  assert.match(noCityCopy.detail, /without a city/i)
  assert.match(noCityCopy.detail, /cannot appear in a distance search/i)
})
