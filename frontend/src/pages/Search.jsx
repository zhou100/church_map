import { useState, useEffect, useLayoutEffect, useRef, useMemo, useCallback, lazy, Suspense } from 'react'
import { useSearchParams } from 'react-router-dom'
import EditorialHeader from '../components/EditorialHeader'
import EditorialSection, { EditorialEdges } from '../components/EditorialSection'
import ChurchCard from '../components/ChurchCard'
import OsmDataNotice from '../components/OsmDataNotice'
import EditorialCollage from '../components/EditorialCollage'
import FitPreferences from '../components/FitPreferences'
import Icon from '../components/Icon'
import Seo from '../components/Seo'
import { detectLocation, listChurches, takeSearchPrefetch } from '../api/client'
import {
  cityLanguageChips, fitReason, hasPriorityPreferences, kidsProgramUnknownNote, zeroMatchSentence,
} from '../churchProfile'
import { EMPTY_PREFERENCES, hasPreferences, loadPreferences, savePreferences } from '../preferences'
import {
  EMPTY_RESULTS,
  DEFAULT_RADIUS_MILES,
  NEARBY_MILES,
  PAGE_SIZE,
  apiRequest,
  failPage,
  firstPage,
  loadSnapshot,
  mergePage,
  originLabel,
  paramsFromQuery,
  queryFromParams,
  queryKey,
  radiusEmptyStateCopy,
  resolveSort,
  saveSnapshot,
} from '../searchScope'

const SearchMap = lazy(() => import('../components/SearchMap'))
const ChurchDetailPanel = lazy(() => import('../components/ChurchDetailPanel'))

const DESKTOP_MAP = '(min-width: 840px)'
const CAN_HOVER = typeof window !== 'undefined' && window.matchMedia('(hover: hover)').matches

export default function Search() {
  const pageScroll = useRef(null)
  const searchScroll = useRef(null)
  const [searchParams, setSearchParams] = useSearchParams()
  const [city, setCity] = useState(searchParams.get('city') || '')
  const [state, setState] = useState(searchParams.get('state') || '')
  const [churchName, setChurchName] = useState(searchParams.get('name') || '')
  const [searchMode, setSearchMode] = useState(searchParams.get('name') ? 'name' : 'location')
  const [query, setQuery] = useState(null)
  const [results, setResults] = useState(EMPTY_RESULTS)
  const [attempt, setAttempt] = useState(0)
  const [prefs, setPrefs] = useState(EMPTY_PREFERENCES)
  const [prefsReady, setPrefsReady] = useState(false)
  const [scopeMeta, setScopeMeta] = useState(null)
  const [scopeError, setScopeError] = useState(null)
  const [locating, setLocating] = useState(false)
  const [mobileView, setMobileView] = useState('list')
  const [hoveredId, setHoveredId] = useState(null)
  const [selectedChurchId, setSelectedChurchId] = useState(null)
  const [wideLayout, setWideLayout] = useState(
    () => typeof window !== 'undefined' && window.matchMedia(DESKTOP_MAP).matches,
  )
  const [mapActivated, setMapActivated] = useState(wideLayout)
  const listPanel = useRef(null)
  const sentinel = useRef(null)
  const controller = useRef(null)
  const activeKey = useRef(null)
  const loadingMore = useRef(false)
  const scrollAtLoad = useRef(0)
  const listScroll = useRef(0)
  const restoreScroll = useRef(null)
  const restoreAllowed = useRef(true)
  // Bumped by every query the visitor starts. A slow center or location
  // lookup that began before it must not apply its result afterwards.
  const scopeOp = useRef(0)

  const key = query && queryKey(query, prefs)
  const sort = query && resolveSort(query, prefs)

  // One list per query key: a new scope, sort or (For you) preference set
  // abandons the old request and starts again at page one.
  useEffect(() => {
    if (!query || !prefsReady) return
    controller.current?.abort()
    const ctrl = new AbortController()
    controller.current = ctrl
    activeKey.current = key
    loadingMore.current = false
    scrollAtLoad.current = 0
    setSearchParams(paramsFromQuery(query), { replace: true })
    if (query.scope.kind !== 'name') {
      try { localStorage.setItem('churchmap_last_search', JSON.stringify({ city: query.scope.city, state: query.scope.state })) } catch { /* Optional. */ }
    }
    // Only on arrival (e.g. Back from a church page); a search the visitor
    // starts here always asks the server again.
    const snapshot = restoreAllowed.current && loadSnapshot(key)
    restoreAllowed.current = false
    if (snapshot) {
      setResults({ ...EMPTY_RESULTS, key, rows: snapshot.rows, total: snapshot.total, nextOffset: snapshot.nextOffset, hasMore: snapshot.hasMore })
      setScopeMeta(snapshot.scopeMeta ?? null)
      restoreScroll.current = snapshot.scrollTop || 0
      return () => ctrl.abort()
    }
    // The previous rows stay on screen (dimmed) until page one arrives, so a
    // chip or sort change doesn't tear down the list under the visitor.
    setResults(prev => ({ ...EMPTY_RESULTS, key, rows: prev.rows, status: 'loading' }))
    setScopeMeta(null)
    fetchPage(query, prefs, key, 0, ctrl)
    return () => ctrl.abort()
  }, [key, prefsReady, attempt]) // eslint-disable-line react-hooks/exhaustive-deps

  async function fetchPage(forQuery, forPrefs, forKey, offset, ctrl, pinnedRadius = null) {
    const { search, options } = apiRequest(forQuery, forPrefs, { pinnedRadius })
    const pageOptions = { ...options, limit: PAGE_SIZE, offset, signal: ctrl.signal }
    try {
      // Landing (or the entry script) may already have asked for page one.
      const page = offset === 0
        ? await firstPage(takeSearchPrefetch(forKey), search, pageOptions)
        : await listChurches(search, pageOptions)
      if (ctrl.signal.aborted || activeKey.current !== forKey) return
      if (offset === 0) setScopeMeta(page.searchScope ?? null)
      setResults(prev => mergePage(prev, page, { offset }))
    } catch (err) {
      if (ctrl.signal.aborted || activeKey.current !== forKey) return
      setResults(prev => failPage(prev, err.message, { offset }))
    } finally {
      if (activeKey.current === forKey) {
        loadingMore.current = false
        scrollAtLoad.current = listPanel.current?.scrollTop ?? 0
      }
    }
  }

  function loadMore() {
    if (loadingMore.current || !results.hasMore || !['idle', 'moreError'].includes(results.status)) return
    loadingMore.current = true
    setResults(prev => ({ ...prev, status: 'more', error: null }))
    fetchPage(query, prefs, key, results.nextOffset, controller.current, scopeMeta?.radiusMiles ?? null)
  }

  // Scrolling near the end loads one more page, but only once the visitor has
  // moved down the list since the last load: a tall screen, a layout shift
  // or scroll anchoring never walks the pages on its own. A failed page
  // waits for an explicit retry.
  useEffect(() => {
    const target = sentinel.current, root = listPanel.current
    if (!target || !root || typeof IntersectionObserver !== 'function') return undefined
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting) && results.status === 'idle'
        && root.scrollTop - scrollAtLoad.current > 240) loadMore()
    }, { root, rootMargin: '0px 0px 320px 0px' })
    observer.observe(target)
    return () => observer.disconnect()
  })

  // Remember the list, so returning from a church page restores it: on each
  // new page, on pagehide, and when an in-app link leaves Search. Never while
  // a new query is loading, when the rows on screen belong to the old one.
  const persistRef = useRef(null)
  persistRef.current = results.rows && results.key === key && ['idle', 'more', 'moreError'].includes(results.status)
    ? {
      key, rows: results.rows, total: results.total, nextOffset: results.nextOffset,
      hasMore: results.hasMore, scopeMeta,
    }
    : null
  function persist() {
    if (persistRef.current) saveSnapshot({ ...persistRef.current, scrollTop: listScroll.current })
  }
  useEffect(persist, [results, key])
  useEffect(() => {
    window.addEventListener('pagehide', persist)
    return () => { window.removeEventListener('pagehide', persist); persist() }
  }, [])

  function handleListScroll(event) {
    if (selectedChurchId) return
    listScroll.current = event.currentTarget.scrollTop
  }

  // Back from the in-panel detail, or from a church page: same scroll spot.
  useLayoutEffect(() => {
    if (selectedChurchId || restoreScroll.current == null || !results.rows || !listPanel.current) return
    listPanel.current.scrollTop = restoreScroll.current
    listScroll.current = restoreScroll.current
    scrollAtLoad.current = listPanel.current.scrollTop
    restoreScroll.current = null
  })

  useEffect(() => {
    const mq = window.matchMedia(DESKTOP_MAP)
    const onChange = () => setWideLayout(mq.matches)
    mq.addEventListener('change', onChange)
    return () => mq.removeEventListener('change', onChange)
  }, [])

  // On a phone the list is the default, so Leaflet stays unloaded until the
  // visitor asks for the map (or the viewport already shows it).
  useEffect(() => {
    if (mobileView === 'map' || wideLayout) setMapActivated(true)
  }, [mobileView, wideLayout])

  useEffect(() => {
    setPrefs(loadPreferences())
    setPrefsReady(true)
    const initial = queryFromParams(searchParams)
    if (initial) setQuery(initial)
    return () => controller.current?.abort()
  }, []) // eslint-disable-line react-hooks/exhaustive-deps

  function startQuery(next) {
    scopeOp.current++
    setSelectedChurchId(null)
    setScopeError(null)
    setMobileView('list')
    setScopeMeta(null)
    restoreScroll.current = 0
    setQuery(next)
    setAttempt(n => n + 1)
  }

  // While the visitor hasn't picked a sort, saved preferences turn "For
  // you" on (and clearing them turns it off) through resolveSort.
  function updatePrefs(next) {
    setPrefs(next)
    savePreferences(next)
  }

  function handleLocationSearch(e) {
    e.preventDefault()
    if (!city.trim() || !state.trim()) return
    startQuery({ scope: { kind: 'city', city: city.trim(), state: state.trim(), centerSource: 'city' }, sort: null, you: null })
  }

  function handleNameSearch(e) {
    e.preventDefault()
    if (churchName.trim().length < 2) return
    startQuery({ scope: { kind: 'name', name: churchName.trim() }, sort: null, you: null })
  }

  function tryDemo() {
    setCity('Brooklyn')
    setState('NY')
    setSearchMode('location')
    startQuery({ scope: { kind: 'city', city: 'Brooklyn', state: 'NY', centerSource: 'city' }, sort: null, you: null })
  }

  async function handleNearMe() {
    const op = ++scopeOp.current
    setLocating(true)
    setScopeError(null)
    try {
      const location = await detectLocation()
      if (op !== scopeOp.current) return
      setCity(location.city)
      setState(location.state)
      setSearchMode('location')
      const you = Number.isFinite(location.lat) && Number.isFinite(location.lon) ? { lat: location.lat, lon: location.lon } : null
      startQuery({ scope: { kind: 'city', city: location.city, state: location.state, centerSource: you ? 'you' : 'city' }, sort: null, you })
    } catch (err) {
      if (op === scopeOp.current) setScopeError(`${err.message}. Type a city instead.`)
    } finally {
      setLocating(false)
    }
  }

  // Every located search starts at 15 miles (or 25 when too few full
  // matches). Picking a distance locks it; Automatic returns to the
  // server-chosen circle, and the city center is resolved there so the
  // first request does not need a second lookup.
  function chooseRadius(miles) {
    const you = query.you
    startQuery({
      ...query,
      scope: {
        kind: 'nearby', city: query.scope.city, state: query.scope.state,
        center: you, centerSource: you ? 'you' : 'city', miles,
      },
    })
  }

  function chooseAuto() {
    startQuery({
      ...query,
      scope: {
        kind: 'city', city: query.scope.city, state: query.scope.state,
        centerSource: query.you ? 'you' : 'city',
      },
    })
  }

  function chooseSort(next) {
    if (next !== sort) startQuery({ ...query, sort: next })
  }

  function resetFilters() {
    if (hasPreferences(prefs)) updatePrefs(EMPTY_PREFERENCES)
    if (!query) return
    if (query.scope.kind === 'nearby') {
      startQuery({
        ...query,
        scope: {
          kind: 'city', city: query.scope.city, state: query.scope.state,
          centerSource: query.you ? 'you' : 'city',
        },
        sort: null,
      })
    } else if (query.sort != null) {
      startQuery({ ...query, sort: null })
    }
  }

  // Stable for the memoized cards; the ref tells it whether the list (not
  // another church's detail) is what Back should return to.
  const selectedRef = useRef(null)
  selectedRef.current = selectedChurchId
  const handleSelectChurch = useCallback((id) => {
    if (!selectedRef.current) {
      restoreScroll.current = listScroll.current
      searchScroll.current = pageScroll.current?.scrollTop ?? 0
    }
    setSelectedChurchId(id)
    setHoveredId(id)
    setMobileView('list')
  }, [])

  useLayoutEffect(() => {
    const page = pageScroll.current
    const previous = searchScroll.current
    if (!page || previous == null) return undefined
    if (selectedChurchId) {
      page.scrollTop = 0
      return undefined
    }
    // Restore the outer masthead scroll after the results pane has its height.
    // The list's own scroll is restored separately by the layout effect above.
    const frame = requestAnimationFrame(() => {
      page.scrollTop = previous
      searchScroll.current = null
    })
    return () => cancelAnimationFrame(frame)
  }, [selectedChurchId])

  // Rows of the previous query stay visible until the new page one lands;
  // only settled rows count for paging, empty states and fitting the map.
  const rows = results.rows
  const settled = Boolean(rows) && results.key === key && !['loading', 'error'].includes(results.status)
  const scope = query?.scope
  const isLocation = scope && scope.kind !== 'name'
  const forYou = sort === 'forYou'
  const mappable = useMemo(() => (rows || []).filter(c => c.latitude && c.longitude), [rows])
  const selectedChurch = selectedChurchId ? (rows || []).find(c => c.id === selectedChurchId) ?? null : null
  const loading = results.status === 'loading' || (Boolean(query) && results.key !== key)
  const hasResults = Boolean(rows)
  const autoRadius = scope?.kind === 'city'
  const radiusMiles = scope?.kind === 'nearby'
    ? (scopeMeta?.radiusMiles ?? scope.miles)
    : autoRadius ? (scopeMeta ? scopeMeta.radiusMiles : DEFAULT_RADIUS_MILES) : null
  const circleOrigin = scopeMeta?.origin ?? (scope?.kind === 'nearby' ? scope.center : null)
  const circle = radiusMiles != null && circleOrigin ? { center: circleOrigin, miles: radiusMiles } : null
  const unmappedCount = scopeMeta?.unmappedCount ?? 0
  const radiusEmptyCopy = radiusMiles != null ? radiusEmptyStateCopy(query, radiusMiles) : null
  const scopeName = scope?.kind === 'name' ? `names matching “${scope.name}”`
    : radiusMiles != null
      ? `within ${radiusMiles} mi of ${originLabel(query)}`
        + (unmappedCount ? ` · ${unmappedCount} in ${scope.city} without a location` : '')
      : scope ? `churches listed in ${scope.city}, ${scope.state}` : ''
  const otherSort = scope?.kind === 'name' ? { key: 'relevance', label: 'Best match' } : { key: 'distance', label: 'Nearest' }
  const hasActiveFilters = hasPreferences(prefs) || scope?.kind === 'nearby' || query?.sort != null
  // "For you": the server ranked the whole scope, so if the first rows hold
  // no match, nothing later does either. Nearest first: until the last page,
  // the sentence speaks only of the churches nearest the origin. Never show
  // "good places to start" when there are zero results at all.
  const zeroMatch = settled && rows.length > 0 && isLocation && (forYou || scope.kind === 'city')
    ? zeroMatchSentence(rows, prefs, {
      city: radiusMiles != null ? `this ${radiusMiles}-mile area` : scope.city,
      limit: results.hasMore ? rows.length : rows.length + 1,
      ranked: forYou && hasPriorityPreferences(prefs),
      nearestFirst: !forYou,
    })
    : null

  return (
    <div className={`search-page${selectedChurchId ? ' showing-profile' : ''}`} ref={pageScroll}>
      <Seo
        title={scope?.kind === 'name'
          ? `${scope.name} church search`
          : scope ? `Churches in ${scope.city}, ${scope.state}` : 'Search churches'}
        description="Find churches by city or name, then see what their own websites say and community ratings where available."
        canonicalPath={`/search${searchParams.toString() ? `?${searchParams}` : ''}`}
      />
      <EditorialHeader />
      <div className="search-top editorial-peach">
        <EditorialSection label="Search" />
        <EditorialEdges />
        <div className="search-masthead">
          <h1>{scope?.city ? <><span>Churches near</span>{scope.city}</> : 'Search churches'}</h1>
          <EditorialCollage slot="results" />
        </div>

        <div className="search-hero-controls">
          <div>
            {searchMode === 'location' ? (
              <form onSubmit={handleLocationSearch} className="search-controls">
                <p className="editorial-form-label">Where are you looking?</p>
                <div className="search-form">
                  <input
                    value={city} onChange={e => setCity(e.target.value)}
                    placeholder="City" aria-label="City"
                  />
                  <input
                    value={state} onChange={e => setState(e.target.value)}
                    placeholder="State (e.g. NY)" aria-label="State" className="state-input"
                  />
                  <button type="submit" className="search-btn" disabled={loading || !city.trim() || !state.trim()}>
                    {loading ? 'Searching…' : 'Show churches →'}
                  </button>
                </div>
                <div className="demo-hint">
                  <button type="button" className="near-me-btn" onClick={handleNearMe} disabled={locating || loading}>
                    <Icon name="pin" size={14} /> {locating ? 'Finding your city…' : 'Near me'}
                  </button>
                  <span>or try </span>
                  <button type="button" onClick={tryDemo}>Brooklyn, NY <Icon name="arrow" size={13} /></button>
                </div>
              </form>
            ) : (
              <form onSubmit={handleNameSearch} className="search-controls">
                <p className="editorial-form-label">Which church?</p>
                <div className="search-form church-name-form">
                  <input
                    value={churchName}
                    onChange={e => setChurchName(e.target.value)}
                    placeholder="Church name (e.g. Grace Community)"
                    aria-label="Church name"
                    minLength={2}
                    autoFocus
                  />
                  <button type="submit" className="search-btn" disabled={loading || churchName.trim().length < 2}>
                    {loading ? 'Searching…' : 'Find church'}
                  </button>
                </div>
                <p className="search-help">Searches church names across all cities.</p>
              </form>
            )}

            <div className="search-mode-tabs" role="tablist" aria-label="Search by">
              <button
                type="button"
                role="tab"
                aria-selected={searchMode === 'location'}
                className={searchMode === 'location' ? 'search-mode-active' : ''}
                onClick={() => setSearchMode('location')}
              >
                By location
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={searchMode === 'name'}
                className={searchMode === 'name' ? 'search-mode-active' : ''}
                onClick={() => setSearchMode('name')}
              >
                By church name
              </button>
            </div>

          </div>
          <FitPreferences
            className="search-fit"
            openOnDesktop
            prefs={prefs}
            onChange={updatePrefs}
            languageChips={cityLanguageChips(rows ?? [], prefs.languages)}
          />
        </div>
        <EditorialSection footer label="Results">{scope?.state}</EditorialSection>
        <div className="search-quiet-controls">
          {isLocation && (
            <div className="scope-bar" role="group" aria-label="Search area">
              <p className="scope-current">
                <Icon name="pin" size={14} />
                <span>Showing <strong>{scopeName}</strong></span>
              </p>
              {scopeMeta?.widened && radiusMiles != null && (
                <p className="scope-explain" role="status">
                  Only {scopeMeta.fullMatchCount} full {scopeMeta.fullMatchCount === 1 ? 'match' : 'matches'}{' '}
                  {unmappedCount
                    ? 'in the default area'
                    : `within ${scopeMeta.defaultRadiusMiles ?? DEFAULT_RADIUS_MILES} mi`}. Showing results within {radiusMiles} mi.{' '}
                  <button
                    type="button"
                    className="link-btn"
                    onClick={() => chooseRadius(scopeMeta.defaultRadiusMiles ?? DEFAULT_RADIUS_MILES)}
                  >
                    Back to {scopeMeta.defaultRadiusMiles ?? DEFAULT_RADIUS_MILES} mi
                  </button>
                </p>
              )}
              <label className="distance-control">
                Distance
                <select
                  value={autoRadius ? 'auto' : scope.miles}
                  onChange={event => event.target.value === 'auto'
                    ? chooseAuto()
                    : chooseRadius(Number(event.target.value))}
                >
                  <option value="auto">Automatic{autoRadius && radiusMiles != null ? ` · ${radiusMiles} mi` : ''}</option>
                  {NEARBY_MILES.map(miles => <option key={miles} value={miles}>{miles} mi</option>)}
                </select>
              </label>
            </div>
          )}
          {scopeError && <p className="error-msg" role="alert">{scopeError}</p>}
          {results.status === 'error' && (
            <p className="error-msg">{results.error} <button type="button" className="retry-btn" onClick={() => setAttempt(n => n + 1)}>Try again</button></p>
          )}
          {loading && !hasResults && <p className="loading">Finding churches…</p>}

          {hasResults && (
            <div className="mobile-view-toggle" role="group" aria-label="Results view">
              <button
                type="button"
                className={mobileView === 'list' ? 'mobile-view-active' : ''}
                aria-pressed={mobileView === 'list'}
                onClick={() => setMobileView('list')}
              >
                <Icon name="reviews" size={15} /> List
              </button>
              <button
                type="button"
                className={mobileView === 'map' ? 'mobile-view-active' : ''}
                aria-pressed={mobileView === 'map'}
                onClick={() => setMobileView('map')}
              >
                <Icon name="pin" size={15} /> Map
              </button>
            </div>
          )}
        </div>
      </div>

      {hasResults && (
        <div className={`results-pane mobile-view-${mobileView}`}>
          {/* ── List / Detail panel ── */}
          <div className={`list-panel${loading ? ' list-updating' : ''}`} ref={listPanel}
            onScroll={handleListScroll} aria-busy={loading}>
            {selectedChurchId ? (
              <Suspense fallback={<div className="loading" style={{ padding: '2rem 0' }}>Loading…</div>}>
                <ChurchDetailPanel
                  churchId={selectedChurchId}
                  prefs={prefs}
                  onBack={() => { setSelectedChurchId(null); setHoveredId(null) }}
                  onSelect={handleSelectChurch}
                />
              </Suspense>
            ) : (
              <>
                <div className="results-summary">
                  <span aria-live="polite">
                    {loading ? 'Updating…' : results.total != null
                      ? `Showing ${rows.length} of ${results.total}`
                      : `Showing ${rows.length}${results.hasMore ? ', more available' : ''}`}
                    {' · '}
                    {forYou ? (hasPreferences(prefs) ? 'Best matches for your preferences first' : 'Best-documented first')
                      : isLocation ? `Nearest to ${originLabel(query)} first` : 'Best name match first'}
                  </span>
                  {/* "For you" turns itself on when preferences are saved; this
                      keeps the other order one tap away, and the pick sticks. */}
                  {(hasPreferences(prefs) || forYou) && (
                    <div className="sort-switch" role="group" aria-label="Sort">
                      {[{ key: 'forYou', label: 'For you' }, otherSort].map(option => (
                        <button key={option.key} type="button" aria-pressed={sort === option.key}
                          className={`sort-pill${sort === option.key ? ' sort-active' : ''}`}
                          onClick={() => chooseSort(option.key)}>
                          {option.label}
                        </button>
                      ))}
                    </div>
                  )}
                </div>
                {zeroMatch && (
                  <p className="search-fit-nomatch">
                    {zeroMatch}{' '}
                    <button type="button" className="link-btn" onClick={() => updatePrefs(EMPTY_PREFERENCES)}>
                      Reset filters
                    </button>
                  </p>
                )}
                {/* Above the list, fixed height: credits the OSM-derived cards
                    without depending on reaching the end of an infinite list. */}
                <OsmDataNotice />

                {settled && rows.length === 0 ? (
                  <div className="empty-state">
                    {scope.kind === 'name'
                      ? <><p>No churches found matching “{scope.name}”.</p><p>Try a shorter or different name.</p></>
                      : radiusEmptyCopy
                        ? <><p>{radiusEmptyCopy.headline}</p><p>{radiusEmptyCopy.detail}</p></>
                        : <><p>No churches are listed in {scope.city}, {scope.state}.</p><p>Check the spelling, or search a nearby city.</p></>}
                    <div className="empty-state-actions">
                      {hasActiveFilters && (
                        <button type="button" className="empty-reset-btn" onClick={resetFilters}>
                          Reset filters
                        </button>
                      )}
                      {scope.kind !== 'nearby' && (
                        <button type="button" className="link-btn" onClick={tryDemo}>
                          Try Brooklyn, NY
                        </button>
                      )}
                    </div>
                  </div>
                ) : (
                  <>
                    {/* Stale rows while a new query loads are shown but not paged. */}
                    <div className="church-list">
                      {rows.map((c, index) => (
                        <div
                          key={c.id}
                          className={`card-wrapper${hoveredId === c.id ? ' card-wrapper-active' : ''}`}
                          {...(CAN_HOVER ? {
                            onMouseEnter: () => setHoveredId(c.id),
                            onMouseLeave: () => setHoveredId(null),
                          } : {})}
                        >
                          <ChurchCard
                            church={c}
                            position={index + 1}
                            showDistance={isLocation}
                            showLocation={isLocation}
                            fitReason={fitReason(c, prefs)}
                            kidsUnknown={kidsProgramUnknownNote(c, prefs)}
                            onSelect={handleSelectChurch}
                          />
                        </div>
                      ))}
                    </div>
                    <div ref={loading ? null : sentinel} className="list-sentinel" aria-hidden="true" />
                    {results.status === 'moreError' && (
                      <p className="error-msg load-more-error" role="alert">
                        Couldn’t load more: {results.error}. The {rows.length} churches above are still here.
                      </p>
                    )}
                    {results.hasMore && !loading && (
                      <div className="load-more-row">
                        {/* aria-disabled, not disabled: a disabled button drops
                            keyboard focus to <body> mid-load. */}
                        <button type="button" className="load-more-btn" onClick={loadMore}
                          aria-disabled={results.status === 'more'}>
                          {results.status === 'more' ? 'Loading…'
                            : results.status === 'moreError' ? 'Try again'
                              : `Load ${results.total != null ? Math.min(PAGE_SIZE, results.total - rows.length) : PAGE_SIZE} more`}
                        </button>
                      </div>
                    )}
                    {!results.hasMore && !loading && isLocation && (
                      <p className="list-end">
                        {radiusMiles != null
                          ? `That’s every listed church within ${radiusMiles} mi${
                            unmappedCount ? `, plus ${unmappedCount} in ${scope.city} without a location` : ''
                          }.`
                          : `That’s every church listed in ${scope.city}.`}
                      </p>
                    )}
                  </>
                )}
              </>
            )}
          </div>

          {mapActivated && (
            <div className="map-panel">
              <p className="map-loaded-note">
                Map: {mappable.length} loaded {mappable.length === 1 ? 'church' : 'churches'}
                {rows.length > mappable.length && ` · ${rows.length - mappable.length} without a location`}
              </p>
              <Suspense fallback={null}>
                <SearchMap
                  mappable={mappable}
                  selectedChurch={selectedChurch}
                  hoveredId={hoveredId}
                  selectedChurchId={selectedChurchId}
                  onSelect={handleSelectChurch}
                  onHover={setHoveredId}
                  hoverEnabled={CAN_HOVER}
                  mobileView={mobileView}
                  fitKey={settled ? key : null}
                  circle={circle}
                />
              </Suspense>
            </div>
          )}
        </div>
      )}
    </div>
  )
}
