import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate } from '../router'
import AboutSection from '../components/AboutSection'
import AccountButton from '../components/AccountButton'
import EditorialCollage from '../components/EditorialCollage'
import FitPreferences from '../components/FitPreferences'
import Icon from '../components/Icon'
import Seo from '../components/Seo'
import { detectLocation, getCoverage, getStats, listChurches } from '../api/client'
import {
  cityLanguageChips,
  fitReason,
  hasPriorityPreferences,
  hasWebsiteProfile,
  isStartingPoint,
  kidsProgramUnknownNote,
  pickStartingPoints,
  programHighlights,
  rankForYou,
  verifiedBadge,
  zeroMatchSentence,
} from '../churchProfile'
import { EMPTY_PREFERENCES, hasPreferences, loadPreferences, savePreferences } from '../preferences'
import { prefetchFirstPage } from '../searchScope'
import { previewKey, previewStatus as previewStatusOf, previewStep } from '../landingPreview'
import { extractCoverage } from '../directoryCounts'
import { heroNumber, readCoverage } from '../coverage'
import CoverageBand from '../components/CoverageBand'
import DenominationLabel from '../components/DenominationLabel'
import OsmDataNotice from '../components/OsmDataNotice'
import RatingSummary from '../components/RatingSummary'
import VerifiedBadge from '../components/VerifiedBadge'

const PREVIEW_LIMIT = 100
const NO_CHURCHES = []
const TOP_PICKS = 3

function parseLocation(value) {
  const match = value.trim().match(/^(.+?),\s*([A-Za-z]{2})$/)
  if (!match) return null
  return { city: match[1].trim(), state: match[2].toUpperCase() }
}

function searchParams({ city, state }) {
  return new URLSearchParams({ city, state })
}

function searchUrl(place) {
  return `/search?${searchParams(place)}`
}

const SOURCE_TYPE_LABEL = {
  own_site: 'church website',
  denomination: 'denomination page',
  fb_page: 'Facebook Page',
}

const CHECKED_DATE = new Intl.DateTimeFormat('en-US', {
  month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC',
})

function formatCheckedDate(iso) {
  if (typeof iso !== 'string') return null
  const parsed = new Date(iso)
  return Number.isNaN(parsed.getTime()) ? null : CHECKED_DATE.format(parsed)
}

function ExampleFactSource({ source, fallbackLabel = null }) {
  const date = formatCheckedDate(source?.checked_at)
  const label = SOURCE_TYPE_LABEL[source?.source_type] || fallbackLabel
  const url = source?.source_url || null
  if (!date && !label && !url) return null
  return (
    <span className="fact-source">
      {[label, date ? `checked ${date}` : null].filter(Boolean).join(' · ')}
      {url && (
        <>
          {(label || date) && ' · '}
          <a href={url} target="_blank" rel="noopener noreferrer">Source</a>
        </>
      )}
    </span>
  )
}

function ExampleProfileShowcase({ church }) {
  const factSources = church.fact_sources || {}
  const serviceTime = typeof church.service_times === 'string' && church.service_times.trim()
    ? church.service_times.trim()
    : null
  const street = typeof church.address === 'string' && church.address.trim()
    ? church.address.trim()
    : null
  const cityState = [church.city, church.state].filter(Boolean).join(', ')
  const fullAddress = street ? [street, cityState].filter(Boolean).join(', ') : null
  const verifiedKids = typeof church.kids_program === 'string' && church.kids_program.trim()
    ? church.kids_program.trim()
    : null
  const websiteKids = !verifiedKids ? programHighlights(church) : []
  const kidsValue = verifiedKids || (websiteKids.length ? websiteKids.join(' · ') : null)
  const kidsProgramSource = !verifiedKids && websiteKids.length
    ? church.kids_programs?.find(p => p?.source_url) || null
    : null
  const primarySource = factSources.service_times || factSources.address || factSources.kids_program || null
  const verifyUrl = primarySource?.source_url || church.website || null
  const verifyTarget = SOURCE_TYPE_LABEL[primarySource?.source_type] || 'church website'
  const badge = verifiedBadge(church)

  return (
    <section className="profile-showcase" aria-labelledby="profile-showcase-title">
      <div className="showcase-intro">
        <p className="eyebrow">A real profile</p>
        <h2 id="profile-showcase-title">{church.name}</h2>
        <p>
          {cityState}
          {church.denomination ? ` · ${church.denomination}` : ''}
        </p>
        <a href={`/church/${church.id}`}>See the full church profile <Icon name="arrow" /></a>
      </div>
      <div className="showcase-profile">
        <div className="showcase-visit">
          <p className="about-source">Sunday visit details</p>
          <dl className="showcase-facts">
            <div className="showcase-fact">
              <dt>Sunday time</dt>
              <dd>
                {serviceTime
                  ? <span className="fact-value">{serviceTime}</span>
                  : <span className="fact-unknown">Not confirmed yet</span>}
                {serviceTime && <ExampleFactSource source={factSources.service_times} />}
              </dd>
            </div>
            <div className="showcase-fact">
              <dt>Address</dt>
              <dd>
                {fullAddress
                  ? <span className="fact-value">{fullAddress}</span>
                  : (
                    <span className="fact-unknown">
                      Street address not confirmed yet{cityState ? ` (${cityState})` : ''}
                    </span>
                  )}
                {fullAddress && <ExampleFactSource source={factSources.address} />}
              </dd>
            </div>
            <div className="showcase-fact">
              <dt>Kids</dt>
              <dd>
                {kidsValue
                  ? <span className="fact-value">{kidsValue}</span>
                  : <span className="fact-unknown">Not listed yet</span>}
                {verifiedKids && <ExampleFactSource source={factSources.kids_program} />}
                {!verifiedKids && websiteKids.length > 0 && (
                  <ExampleFactSource
                    source={kidsProgramSource ? { source_url: kidsProgramSource.source_url, checked_at: kidsProgramSource.checked_at } : null}
                    fallbackLabel="from website"
                  />
                )}
              </dd>
            </div>
            <div className="showcase-fact">
              <dt>Visitor ratings</dt>
              <dd>
                {church.review_count > 0
                  ? <RatingSummary church={church} />
                  : <span className="fact-unknown">No visitor ratings yet</span>}
              </dd>
            </div>
          </dl>
          <div className="showcase-source">
            {badge && <VerifiedBadge church={church} linked />}
            {verifyUrl ? (
              <a
                className="showcase-verify-link"
                href={verifyUrl}
                target="_blank"
                rel="noopener noreferrer"
              >
                {`Verify on ${verifyTarget}`} <Icon name="arrow" size={13} />
              </a>
            ) : (
              <span className="fact-unknown">No source link available yet</span>
            )}
          </div>
        </div>
        <AboutSection
          summary={church.website_summary}
          tags={church.extracted_tags}
        />
      </div>
    </section>
  )
}

export default function Landing({ exampleChurch, initialStats = null, initialCoverage = null }) {
  const navigate = useNavigate()
  const [location, setLocation] = useState('')
  const [locationError, setLocationError] = useState('')
  const [locating, setLocating] = useState(false)
  const [coverage, setCoverage] = useState(() => extractCoverage(initialStats))
  const [visitReady, setVisitReady] = useState(
    () => heroNumber(readCoverage(initialCoverage)).visitReady,
  )
  // The map renders client-side only (see LandingMap); the prerendered page
  // and the first hydration pass both show the placeholder.
  const [LandingMap, setLandingMap] = useState(null)
  const [preview, setPreview] = useState(null)
  const [previewChurches, setPreviewChurches] = useState(null)
  const [hoveredId, setHoveredId] = useState(null)
  // Read after hydration (below), never during render: `/` is prerendered
  // and the first paint must match it.
  const [prefs, setPrefs] = useState(EMPTY_PREFERENCES)
  const userEdited = useRef(false)
  const [mapRequested, setMapRequested] = useState(false)
  // What the rows were ranked for, the request in flight and the last
  // failure, each as a previewKey (city + preferences); see landingPreview.
  const [loadedKey, setLoadedKey] = useState(undefined)
  const [pendingKey, setPendingKey] = useState(undefined)
  const [failedKey, setFailedKey] = useState(undefined)
  const inflight = useRef(null)
  const wantKey = preview ? previewKey(preview, prefs) : null
  const latestWant = useRef(wantKey)
  latestWant.current = wantKey

  // Search's first page, with the sort and preferences Search will use.
  function prefetchSearch(place) {
    prefetchFirstPage(searchParams(place), prefs)
  }

  function goToSearch(place) {
    prefetchSearch(place)
    navigate(searchUrl(place))
  }

  function choosePlace(place) {
    setPreview(place)
    if (!userEdited.current) setLocation(`${place.city}, ${place.state}`)
  }

  // One page only. With preferences, the API ranks every church in the city
  // by the same evidence fitScore counts, then by how much a newcomer can
  // learn; without them, by that second measure alone. Runs whenever the
  // city, the preferences, or a request's outcome changes, so a dropped
  // answer is always followed by the request the page now wants.
  useEffect(() => {
    const step = previewStep({ want: wantKey, loaded: loadedKey, pending: pendingKey, failed: failedKey })
    if (step.type === 'cancel') {
      inflight.current?.abort()
      inflight.current = null
      setPendingKey(undefined)
      return undefined
    }
    if (step.type !== 'request') return undefined
    const place = preview, requestPrefs = prefs
    const timer = setTimeout(() => {
      inflight.current?.abort()
      const ctrl = new AbortController()
      inflight.current = ctrl
      setPendingKey(step.key)
      const ranked = hasPreferences(requestPrefs)
      listChurches(
        { type: 'location', city: place.city, state: place.state, autoRadius: true },
        { limit: PREVIEW_LIMIT, sort: ranked ? 'for_you' : 'starting_point', prefs: ranked ? requestPrefs : null, signal: ctrl.signal },
      )
        .then(data => {
          if (ctrl.signal.aborted || step.key !== latestWant.current) return
          setPreviewChurches(data)
          setLoadedKey(step.key)
        })
        .catch(() => { if (!ctrl.signal.aborted) setFailedKey(step.key) })
        .finally(() => {
          if (inflight.current !== ctrl) return
          inflight.current = null
          setPendingKey(undefined)
        })
    }, step.delay)
    return () => clearTimeout(timer)
  }, [wantKey, loadedKey, pendingKey, failedKey]) // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => () => inflight.current?.abort(), [])

  useEffect(() => {
    const legacyParams = new URLSearchParams(window.location.search)
    if (legacyParams.has('name')) {
      navigate(`/search?${legacyParams}`, { replace: true })
      return
    }
    if (legacyParams.has('city') && legacyParams.has('state')) {
      prefetchFirstPage(legacyParams, loadPreferences())
      navigate(`/search?${legacyParams}`, { replace: true })
      return
    }

    getStats()
      .then(data => {
        const next = extractCoverage(data)
        setCoverage(next)
      })
      .catch(() => setCoverage(null))

    getCoverage()
      .then(data => {
        setVisitReady(heroNumber(readCoverage(data)).visitReady)
      })
      .catch(() => setVisitReady(null))

    setPrefs(loadPreferences())

    // Someone coming back sees the city they were last looking at; a first
    // visit starts wherever the IP lookup places them.
    let stored = null
    try {
      stored = JSON.parse(localStorage.getItem('churchmap_last_search'))
    } catch {
      localStorage.removeItem('churchmap_last_search')
    }
    if (stored?.city && stored?.state) {
      choosePlace({ city: stored.city, state: stored.state })
    } else {
      detectLocation()
        .then(data => choosePlace({ city: data.city, state: data.state }))
        .catch(() => {})
    }
  }, [navigate])

  useEffect(() => {
    if (!mapRequested) return
    import('../components/LandingMap')
      .then(module => setLandingMap(() => module.default))
      .catch(() => {})
  }, [mapRequested])

  function handleSubmit(event) {
    event.preventDefault()
    const parsed = parseLocation(location)
    if (!parsed) {
      setLocationError('Enter a city and two-letter state, like Brooklyn, NY.')
      return
    }
    goToSearch(parsed)
  }

  async function handleUseLocation() {
    if (locating) return
    setLocating(true)
    setLocationError('')
    try {
      const data = await detectLocation()
      goToSearch(data)
    } catch (err) {
      setLocationError(`${err.message}. Type a city instead.`)
      setLocating(false)
    }
  }

  function updatePrefs(next) {
    setPrefs(next)
    savePreferences(next)
    // A visitor's change is a fresh ask, even for a set that failed before.
    setFailedKey(undefined)
  }

  const rows = previewChurches || NO_CHURCHES
  const previewStatus = previewStatusOf({ want: wantKey, loaded: loadedKey, failed: failedKey, rows })
  const topPicks = pickStartingPoints(rankForYou(rows, prefs), TOP_PICKS)
  const zeroMatch = preview && zeroMatchSentence(rows, prefs, {
    city: preview.city,
    limit: PREVIEW_LIMIT,
    eligible: isStartingPoint,
    ranked: hasPriorityPreferences(prefs) && loadedKey === wantKey,
  })
  const forYou = hasPreferences(prefs) && !zeroMatch

  return (
    <div className="landing-page">
      <Seo
        title="ChurchMap — Know Before You Walk In"
        description="Church discovery grounded in what churches say on their own websites, with community ratings where they exist."
      />

      <nav className="landing-nav" aria-label="Main navigation">
        <a className="landing-wordmark" href="/">ChurchMap</a>
        <div>
          <a href="#methodology">How it works</a>
          <Link className="nav-search-link" to="/search">Search churches</Link>
          <AccountButton />
        </div>
      </nav>

      <main>
        <section className="map-hero" aria-labelledby="map-hero-title">
          <p className="editorial-kicker">Know before you walk in</p>
          <EditorialCollage wordmark />
          <div className="map-hero-card">
            <h1 id="map-hero-title">Find churches<br />near you</h1>
            <p className="map-hero-copy">
              Search nearby cities in one go, then compare Sunday times, kids
              programs and location where we have them, with sources and
              unknowns marked.
            </p>
            <form className="landing-search" onSubmit={handleSubmit}>
              <label htmlFor="landing-location">Where are you looking?</label>
              <div className="landing-search-row">
                <Icon name="pin" size={20} />
                <input
                  id="landing-location"
                  value={location}
                  onChange={event => {
                    userEdited.current = true
                    setLocation(event.target.value)
                    setLocationError('')
                  }}
                  placeholder="City, ST"
                  autoComplete="address-level2"
                  list="landing-city-suggestions"
                />
                <datalist id="landing-city-suggestions">
                  {preview && searchUrl(preview) !== searchUrl({ city: 'Brooklyn', state: 'NY' }) && (
                    <option value={`${preview.city}, ${preview.state}`} />
                  )}
                  <option value="Brooklyn, NY" />
                </datalist>
                <button type="submit">Show churches <Icon name="arrow" /></button>
              </div>
              {locationError && <p className="landing-form-error" role="alert">{locationError}</p>}
            </form>
            <div className="map-hero-shortcuts">
              <button
                type="button"
                onClick={handleUseLocation}
                aria-busy={locating}
                aria-disabled={locating}
              >
                <Icon name="pin" size={14} /> {locating ? 'Finding your city…' : 'Use my location'}
              </button>
              <Link to="/search?city=Brooklyn&state=NY" onClick={() => prefetchSearch({ city: 'Brooklyn', state: 'NY' })}>or try Brooklyn, NY <Icon name="arrow" size={13} /></Link>
            </div>

            {/* Above the picks and independent of them: a re-rank below can't
                move a chip under the cursor, and nothing here submits. */}
            <FitPreferences
              openOnDesktop
              prefs={prefs}
              onChange={updatePrefs}
              languageChips={cityLanguageChips(rows, prefs.languages)}
            />

            {previewStatus === 'error' && (
              <p className="map-hero-status" role="status">Nearby picks are unavailable. You can still search a city.</p>
            )}
            {preview && previewStatus === 'loading' && (
              <p className="map-hero-status">Finding churches near {preview.city}, {preview.state}…</p>
            )}
            {preview && previewStatus === 'empty' && (
              <p className="map-hero-status">
                We don&apos;t have churches in {preview.city}, {preview.state} yet. Try a nearby city.
              </p>
            )}
            {preview && previewStatus === 'ready' && (
              <div className="map-hero-picks map-hero-picks-compact">
                {topPicks.length > 0 && (
                  <p className="eyebrow">Start here in {preview.city}{forYou && ' — for you'}</p>
                )}
                {topPicks.length > 0 && zeroMatch && <p className="map-hero-nomatch">{zeroMatch}</p>}
                <ul>
                  {topPicks.map(church => (
                    <li key={church.id}>
                      <a
                        href={`/church/${church.id}`}
                        className={hoveredId === church.id ? 'pick-active' : ''}
                        onMouseEnter={() => setHoveredId(church.id)}
                        onMouseLeave={() => setHoveredId(null)}
                        onFocus={() => setHoveredId(church.id)}
                        onBlur={() => setHoveredId(null)}
                      >
                        <strong>{church.name}</strong>
                        <span>
                          <DenominationLabel church={church} fallback="Church" />
                          {hasWebsiteProfile(church) && <> · <Icon name="check" size={12} /> Website read</>}
                        </span>
                        {fitReason(church, prefs) ? (
                          <span className="pick-fit">
                            <Icon name="check" size={12} />
                            {fitReason(church, prefs)}
                          </span>
                        ) : kidsProgramUnknownNote(church, prefs) ? (
                          <span className="pick-unknown">{kidsProgramUnknownNote(church, prefs)}</span>
                        ) : null}
                      </a>
                    </li>
                  ))}
                </ul>
                <Link className="map-hero-all" to={searchUrl(preview)} onClick={() => prefetchSearch(preview)}>
                  See listed churches near {preview.city} <Icon name="arrow" />
                </Link>
              </div>
            )}
          </div>
        </section>

        <details className="landing-map-disclosure" onToggle={event => {
          if (event.currentTarget.open) setMapRequested(true)
        }}>
          <summary>Explore the nearby map</summary>
          <div className="landing-preview-map">
            {LandingMap ? (
              <LandingMap churches={rows} hoveredId={hoveredId} onHover={setHoveredId} />
            ) : <p className="loading" role="status">Loading the map?</p>}
          </div>
        </details>

        {exampleChurch && <ExampleProfileShowcase church={exampleChurch} />}

        <section className="how-it-works" id="methodology" aria-labelledby="how-title">
          <p className="eyebrow">How ChurchMap works</p>
          <h2 id="how-title">A clearer first visit starts with better context.</h2>
          <div className="steps-grid">
            <article>
              <span>01</span>
              <h3>Search a city</h3>
              <p>Start with the churches near you, whether or not they have reviews.</p>
            </article>
            <article>
              <span>02</span>
              <h3>Read what we found</h3>
              <p>We summarize each church&apos;s own website and validate extracted claims against source snippets.</p>
            </article>
            <article>
              <span>03</span>
              <h3>Add lived experience</h3>
              <p>Where community ratings exist, they sit beside the church&apos;s own account, never disguised as the same source.</p>
            </article>
          </div>
        </section>

        <CoverageBand coverage={coverage} visitReady={visitReady} />

        <section className="dimensions-invitation" id="about" aria-labelledby="dimensions-title">
          <div>
            <p className="eyebrow">The part only people can tell us</p>
            <h2 id="dimensions-title">A website can describe a church. A community can describe the experience.</h2>
            <p>
              ChurchMap reviews ask about six useful dimensions instead of one generic score.
              Most churches are still waiting for their first review. Your experience can make the next visit less uncertain.
            </p>
            <Link className="primary-link" to="/search">Find a church to review <Icon name="arrow" /></Link>
          </div>
        </section>
      </main>

      <footer className="landing-footer">
        <div>
          <a className="landing-wordmark" href="/">ChurchMap</a>
          <p>Church data from IRS 990 records, OpenStreetMap, Google Places, and church websites.</p>
          <OsmDataNotice />
        </div>
        <div className="footer-links">
          <a href="/#about">About</a>
          <a href="/#methodology">Methodology</a>
          <a href="/status">Status</a>
          <a href="https://github.com/zhou100/church_map/issues">Contact</a>
          <a href="/privacy">Privacy</a>
        </div>
      </footer>
    </div>
  )
}
