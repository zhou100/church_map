import { hasPreferences, kidsNeed } from './preferences.js'
import { SEARCH_PAGE, listChurches, prefetchSearch } from './api/client.js'

// What Search is showing and how it pages. One query is a scope (the local
// area around a city or visitor, a circle the visitor locked, or a name), a
// sort and, for "For you", the preferences. A location scope already crosses
// city lines; pages only ever append inside that query. The server chooses
// the default 15/25-mile circle once per query, so every page stays in it.
//
// `sort` stays null until the visitor picks one. While it is null, a city or
// circle ranks "For you" whenever preferences are saved and nearest-first
// otherwise, and a name search keeps its best-match order. A pick is kept in
// the URL, so it survives a reload and Back.

export const PAGE_SIZE = SEARCH_PAGE
// URL and API names: `nearest` is the API's distance order.
const SORT_PARAM = { forYou: 'for_you', distance: 'nearest', relevance: 'relevance' }
const SORT_FROM_PARAM = { for_you: 'forYou', nearest: 'distance', relevance: 'relevance' }
// The default local search is 15 miles around the chosen city; five full
// matches keep it, fewer widen once to 25. A radius the visitor picks is
// locked. 15 is a real choice too, not only the automatic start.
export const DEFAULT_RADIUS_MILES = 15
export const WIDEN_RADIUS_MILES = 25
export const NEARBY_MILES = [5, 10, 15, 25, 50]
const SNAPSHOT_KEY = 'churchmap_search_snapshot'
const SNAPSHOT_TTL_MS = 30 * 60 * 1000

function coord(params, latKey, lonKey) {
  const lat = Number(params.get(latKey)), lon = Number(params.get(lonKey))
  return params.get(latKey) !== null && params.get(lonKey) !== null
    && Number.isFinite(lat) && Number.isFinite(lon) && Math.abs(lat) <= 90 && Math.abs(lon) <= 180
    ? { lat, lon } : null
}

// URL → query. `you` is the visitor's approximate (IP-based) location when
// they asked for it; a city typed by hand is measured from its approximate
// center. A city scope is the automatic 15/25-mile local search, so one URL
// per city stays cacheable; `near=1` is a radius the visitor locked.
export function queryFromParams(params) {
  const sort = SORT_FROM_PARAM[params.get('sort')] ?? null
  const name = params.get('name')?.trim()
  if (name) return { scope: { kind: 'name', name }, sort: sort === 'distance' ? null : sort, you: null }
  const city = params.get('city')?.trim(), state = params.get('state')?.trim()
  if (!city || !state) return null
  const you = coord(params, 'lat', 'lon')
  const miles = Number(params.get('miles'))
  if (params.get('near') === '1') {
    const centerSource = params.get('center') === 'you' ? 'you' : 'city'
    const center = centerSource === 'you' ? you : coord(params, 'clat', 'clon')
    if (centerSource === 'you' && !center) {
      return { scope: { kind: 'city', city, state, centerSource: 'city' }, sort, you }
    }
    return {
      scope: {
        kind: 'nearby', city, state, center,
        centerSource,
        miles: NEARBY_MILES.includes(miles) ? miles : DEFAULT_RADIUS_MILES,
      },
      sort: sort === 'relevance' ? null : sort, you,
    }
  }
  return {
    scope: { kind: 'city', city, state, centerSource: you ? 'you' : 'city' },
    sort: sort === 'relevance' ? null : sort, you,
  }
}

export function paramsFromQuery({ scope, sort, you }) {
  const params = new URLSearchParams()
  if (scope.kind === 'name') {
    params.set('name', scope.name)
  } else {
    params.set('city', scope.city)
    params.set('state', scope.state)
    if (you) {
      params.set('lat', String(you.lat))
      params.set('lon', String(you.lon))
    }
    if (scope.kind === 'nearby') {
      params.set('near', '1')
      if (scope.center) {
        params.set('clat', String(scope.center.lat))
        params.set('clon', String(scope.center.lon))
      }
      params.set('center', scope.centerSource)
      params.set('miles', String(scope.miles))
    }
  }
  if (sort) params.set('sort', SORT_PARAM[sort])
  return params
}

export function resolveSort(query, prefs) {
  if (query.sort) return query.sort
  if (query.scope.kind === 'name') return 'relevance'
  return hasPreferences(prefs) ? 'forYou' : 'distance'
}

// Arguments for listChurches. The server ranks the whole scope before paging.
// `pinnedRadius` is the circle page one already chose; later pages send it so
// publishing between requests cannot move the circle under the visitor.
export function apiRequest(query, prefs, { pinnedRadius = null } = {}) {
  const { scope } = query
  const sort = resolveSort(query, prefs)
  const apiSort = sort === 'forYou' ? 'for_you' : scope.kind === 'name' ? undefined : 'nearest'
  const origin = scope.kind === 'nearby' ? scope.center
    : scope.kind === 'city' && scope.centerSource === 'you' ? query.you : null
  const search = scope.kind === 'name' ? { type: 'name', name: scope.name }
    : {
      type: 'location', city: scope.city, state: scope.state,
      ...(scope.kind === 'nearby' ? { radiusMiles: scope.miles } : { autoRadius: true }),
      ...(scope.kind === 'city' && pinnedRadius != null ? { autoRadiusMiles: pinnedRadius } : {}),
      ...(origin ? { lat: origin.lat, lon: origin.lon } : {}),
    }
  // Nearest still ignores preferences for its order, but the automatic radius
  // count uses them on both sorts. Sending them only for For you would make
  // toggling the sort move the circle.
  const wantsPrefs = sort === 'forYou' || (scope.kind !== 'name' && hasPreferences(prefs))
  return {
    search,
    options: {
      sort: apiSort,
      prefs: wantsPrefs ? prefs : null,
    },
  }
}

function prefsKey(prefs) {
  return JSON.stringify([
    [...prefs.languages].map(language => language.toLowerCase()).sort(),
    [...prefs.worship].sort(),
    kidsNeed(prefs.kids),
  ])
}

// Identifies one result list: the scope and the sort in effect, plus the
// preferences while "For you" ranks.
export function queryKey(query, prefs) {
  const sort = resolveSort(query, prefs)
  const prefsAffectList = hasPreferences(prefs) && (sort === 'forYou' || query.scope.kind !== 'name')
  return `${paramsFromQuery({ ...query, sort })}${prefsAffectList ? `|${prefsKey(prefs)}` : ''}`
}

// Where distances are measured from, in words.
export function originLabel(query) {
  if (!query || query.scope.kind === 'name') return null
  const fromYou = query.scope.centerSource === 'you'
  return fromYou ? 'your approximate location' : `the approximate center of ${query.scope.city}`
}

// Empty-state copy for a distance search. A city-bound radius search already
// includes listings in that city without coordinates (repository.list_scoped);
// only a radius search without a city cannot match unmapped listings.
export function radiusEmptyStateCopy(query, radiusMiles) {
  const origin = originLabel(query)
  const city = query?.scope?.city?.trim()
  const state = query?.scope?.state?.trim()
  if (city && state) {
    return {
      headline: `No churches found within ${radiusMiles} miles of ${origin}.`,
      detail: `Try a larger distance. Listings without coordinates are included for ${city}, but not for nearby cities.`,
    }
  }
  return {
    headline: `No mapped churches within ${radiusMiles} miles of ${origin}.`,
    detail: 'Try a larger distance. Without a city, listings without coordinates cannot appear in a distance search.',
  }
}

export const EMPTY_RESULTS = Object.freeze({
  key: null, rows: null, total: null, nextOffset: 0, hasMore: false, status: 'idle', error: null,
})

// Fold one page into the loaded list. Rows already loaded are not repeated if
// the data shifted between requests; the next offset follows the server.
export function mergePage(prev, page, { offset, pageSize = PAGE_SIZE }) {
  const base = offset === 0 ? [] : prev.rows || []
  const seen = new Set(base.map(row => row.id))
  const rows = [...base, ...page.filter(row => !seen.has(row.id) && seen.add(row.id))]
  const total = page.length && page[0].total_count != null ? page[0].total_count
    : offset === 0 ? (page.length < pageSize ? page.length : null) : prev.total
  const nextOffset = offset + page.length
  return {
    ...prev, rows, total, nextOffset, status: 'idle', error: null,
    hasMore: page.length === pageSize && (total == null || nextOffset < total),
  }
}

// A failed next page keeps every loaded row and offers a retry.
export function failPage(prev, error, { offset }) {
  return offset === 0
    ? { ...prev, rows: null, status: 'error', error }
    : { ...prev, status: 'moreError', error }
}

// Coming back from a church page restores the same list and scroll position
// instead of re-reading page one. Storage may be unavailable; then the
// search simply runs again.
export function saveSnapshot(snapshot, storage) {
  try {
    (storage ?? globalThis.sessionStorage).setItem(SNAPSHOT_KEY, JSON.stringify({ ...snapshot, savedAt: Date.now() }))
  } catch { /* Optional. */ }
}

export function loadSnapshot(key, storage, now = Date.now()) {
  try {
    const snapshot = JSON.parse((storage ?? globalThis.sessionStorage).getItem(SNAPSHOT_KEY))
    if (!snapshot || snapshot.key !== key || !Array.isArray(snapshot.rows)) return null
    if (!(now - snapshot.savedAt < SNAPSHOT_TTL_MS)) return null
    return snapshot
  } catch {
    return null
  }
}

// Start page one of the search a URL describes, before Search itself loads,
// unless Search will restore it from a snapshot instead.
export function prefetchFirstPage(params, prefs) {
  const query = queryFromParams(params)
  if (!query) return
  const key = queryKey(query, prefs)
  if (loadSnapshot(key)) return
  const { search, options } = apiRequest(query, prefs)
  prefetchSearch(key, search, options)
}

// Page one of a query: the prefetched request when it is the same one.
export function firstPage(prefetched, search, options) {
  return (prefetched || Promise.reject(new Error('none')))
    .catch(() => listChurches(search, { ...options, offset: 0 }))
}
