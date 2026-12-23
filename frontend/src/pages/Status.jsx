import EditorialHeader from '../components/EditorialHeader'
import EditorialSection, { EditorialEdges } from '../components/EditorialSection'
import { useEffect, useState } from 'react'
import Icon from '../components/Icon'
import Seo from '../components/Seo'
import { getCoverage, getStats } from '../api/client'
import {
  formatCount,
  formatUtcTimestamp,
  pipelineHealth,
  pipelineStages,
  statusCounts,
} from '../directoryCounts'
import {
  ACCURACY_RULES,
  buildCoverageSeo,
  callFirstFunnelRow,
  changeText,
  formatPct,
  freshness,
  funnelSteps,
  heroNumber,
  languageRows,
  metroRows,
  readCoverage,
  sortMetros,
} from '../coverage'

const UNKNOWN = 'Unknown'
const LANGUAGES_SHOWN = 12

function countText(value) {
  return value === null ? UNKNOWN : formatCount(value)
}

function healthClass(ok) {
  if (ok === null) return 'status-unknown'
  return ok ? 'status-good' : 'status-warning'
}

function healthIcon(ok) {
  if (ok === null) return null
  return ok ? 'check' : 'clock'
}

function healthLabel(ok) {
  if (ok === null) return UNKNOWN
  return ok ? 'Healthy' : 'Delayed'
}

function stageClass(stale) {
  if (stale === null) return 'stage-unknown'
  return stale ? 'stage-delayed' : 'stage-ok'
}

function stageLabel(stale) {
  if (stale === null) return UNKNOWN
  return stale ? 'Delayed' : 'On schedule'
}

function Hero({ coverage }) {
  const { visitReady, callFirst, change } = heroNumber(coverage)
  return (
    <section className="coverage-hero" aria-labelledby="coverage-hero-label">
      <strong className="coverage-hero-number">{countText(visitReady)}</strong>
      <p id="coverage-hero-label" className="coverage-hero-label">
        US churches verified. You can plan a visit from them.
      </p>
      <p className={`coverage-hero-change coverage-change-${change.status}`}>{changeText(change)}</p>
      {callFirst > 0 && (
        <div className="coverage-call-first">
          <strong className="coverage-call-first-number">{formatCount(callFirst)}</strong>
          <span className="coverage-call-first-label">Call or check the website before visiting</span>
        </div>
      )}
    </section>
  )
}

function Funnel({ coverage }) {
  const steps = funnelSteps(coverage)
  const callFirstRow = callFirstFunnelRow(coverage)
  return (
    <section className="coverage-section" aria-labelledby="funnel-title">
      <h2 id="funnel-title">From listing to visit</h2>
      <ol className="funnel">
        {steps.map(step => (
          <li key={step.key} className="funnel-step">
            <div className="funnel-head">
              <span className="funnel-label">{step.label}</span>
              <span className="funnel-count">{countText(step.count)}</span>
            </div>
            <div className="funnel-bar" aria-hidden="true">
              <span style={{ width: `${Math.max(step.pctOfAll ?? 0, step.count ? 0.4 : 0)}%` }} />
            </div>
            <p className="funnel-detail">
              {step.pctOfAll !== null && step.key !== 'records' && (
                <>{formatPct(step.pctOfAll)} of all listings. </>
              )}
              {step.detail}
            </p>
          </li>
        ))}
      </ol>
      {callFirstRow && (
        <div className="funnel-separate">
          <div className="funnel-head">
            <span className="funnel-label">{callFirstRow.label}</span>
            <span className="funnel-count">{countText(callFirstRow.count)}</span>
          </div>
          <div className="funnel-bar funnel-bar-call-first" aria-hidden="true">
            <span style={{ width: `${Math.max(callFirstRow.pctOfAll ?? 0, 0.4)}%` }} />
          </div>
          <p className="funnel-detail">
            {callFirstRow.pctOfAll !== null && <>{formatPct(callFirstRow.pctOfAll)} of all listings. </>}
            {callFirstRow.detail}
          </p>
        </div>
      )}
    </section>
  )
}

const METRO_COLUMNS = [
  { key: 'rank', label: 'Rank', first: 'ascending' },
  { key: 'name', label: 'Metro area', first: 'ascending' },
  { key: 'in_scope', label: 'Churches listed', first: 'descending' },
  { key: 'share', label: 'Visit ready', first: 'descending' },
]

function Metros({ coverage }) {
  const [sort, setSort] = useState({ key: 'rank', direction: 'ascending' })
  const rows = sortMetros(metroRows(coverage), sort.key, sort.direction)
  if (!rows.length) return null

  function sortBy(column) {
    setSort(current => (current.key === column.key
      ? { key: column.key, direction: current.direction === 'ascending' ? 'descending' : 'ascending' }
      : { key: column.key, direction: column.first }))
  }

  return (
    <section className="coverage-section" aria-labelledby="metros-title">
      <h2 id="metros-title">The 20 largest metro areas</h2>
      <p className="coverage-note">Share of listed churches in each metro that are visit ready.</p>
      <div className="coverage-table-wrap">
        <table className="coverage-table">
          <thead>
            <tr>
              {METRO_COLUMNS.map(column => (
                <th
                  key={column.key}
                  scope="col"
                  aria-sort={sort.key === column.key ? sort.direction : 'none'}
                  className={column.key === 'name' ? '' : `numeric${column.key === 'rank' ? ' col-rank' : ''}`}
                >
                  <button type="button" className="sort-button" onClick={() => sortBy(column)}>
                    {column.label}
                    <span className="sort-mark" aria-hidden="true">
                      {sort.key === column.key ? (sort.direction === 'ascending' ? '▲' : '▼') : ''}
                    </span>
                  </button>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map(row => (
              <tr key={row.slug}>
                <td className="numeric col-rank">{row.rank}</td>
                <th scope="row">{row.name}</th>
                <td className="numeric">{countText(row.inScope)}</td>
                <td className="numeric">
                  {row.share === null ? UNKNOWN : (
                    <>
                      {formatPct(row.share)}
                      <span className="coverage-muted"> ({formatCount(row.visitReady)})</span>
                    </>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  )
}

function LanguageTable({ rows }) {
  return (
    <div className="coverage-table-wrap">
      <table className="coverage-table">
        <thead>
          <tr>
            <th scope="col">Language</th>
            <th scope="col" className="numeric">Congregations</th>
            <th scope="col" className="numeric">Service times shown</th>
            <th scope="col" className="numeric">Visit ready</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(row => (
            <tr key={row.language}>
              <th scope="row">{row.language}</th>
              <td className="numeric">{countText(row.congregations)}</td>
              <td className="numeric">{countText(row.withServiceTimes)}</td>
              <td className="numeric">{countText(row.ready)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function Languages({ coverage }) {
  const rows = languageRows(coverage)
  if (!rows.length) return null
  const rest = rows.slice(LANGUAGES_SHOWN)
  return (
    <section className="coverage-section" aria-labelledby="languages-title">
      <h2 id="languages-title">Services by language</h2>
      <p className="coverage-note">
        Languages as congregations state them. A church offering two languages counts under each.
      </p>
      <LanguageTable rows={rows.slice(0, LANGUAGES_SHOWN)} />
      {rest.length > 0 && (
        <details className="coverage-more">
          <summary>Show {rest.length} more languages</summary>
          <LanguageTable rows={rest} />
        </details>
      )}
    </section>
  )
}

function AccuracyRules() {
  return (
    <section id="how-we-check" className="coverage-section" aria-labelledby="rules-title">
      <h2 id="rules-title">How we keep it accurate</h2>
      <ul className="coverage-rules">
        {ACCURACY_RULES.map(rule => (
          <li key={rule.check}>
            <Icon name="check" size={15} />
            <span>{rule.text}</span>
          </li>
        ))}
      </ul>
      <p className="coverage-note">
        Checked automatically on every weekly build. Verified profiles show their source and date.
      </p>
    </section>
  )
}

function CoverageSections({ coverage, status }) {
  if (!coverage) {
    if (status === 'none') {
      return <p className="coverage-empty">No analytics run has been accepted yet, so visit-ready numbers are not available.</p>
    }
    if (status === 'unavailable') {
      return <p className="coverage-empty">Visit-ready numbers are unavailable right now. Directory counts are below.</p>
    }
    return <p className="loading">Loading the latest analytics run…</p>
  }
  return (
    <>
      <Hero coverage={coverage} />
      {status === 'stale' && (
        <p className="status-refresh-note">
          Showing the analytics run recorded when this page was built; the live refresh failed.
        </p>
      )}
      <Funnel coverage={coverage} />
      <Metros coverage={coverage} />
      <Languages coverage={coverage} />
    </>
  )
}

export default function Status({ initialStats = null, initialCoverage = null }) {
  const [stats, setStats] = useState(initialStats)
  const [error, setError] = useState('')
  const [coverage, setCoverage] = useState(() => readCoverage(initialCoverage))
  // loading | ok | none (no accepted run) | unavailable | stale (refresh failed, build-time copy shown)
  const [coverageStatus, setCoverageStatus] = useState(() => (
    readCoverage(initialCoverage) ? 'ok' : 'loading'
  ))

  useEffect(() => {
    getStats()
      .then(data => {
        setStats(data)
        setError('')
      })
      .catch(err => setError(err.message || 'Coverage is temporarily unavailable'))
  }, [])

  useEffect(() => {
    let current = true
    getCoverage()
      .then(data => {
        if (!current) return
        const next = readCoverage(data)
        if (next) {
          setCoverage(next)
          setCoverageStatus('ok')
        } else {
          setCoverageStatus(previous => (previous === 'ok' ? 'stale' : 'unavailable'))
        }
      })
      .catch(err => {
        if (!current) return
        // A 404 means no run was ever accepted. If a build-time copy is
        // showing, keep it and say the refresh failed.
        setCoverageStatus(previous => {
          if (previous === 'ok') return 'stale'
          return err?.status === 404 ? 'none' : 'unavailable'
        })
      })
    return () => { current = false }
  }, [])

  const directory = statusCounts(stats)
  const seo = buildCoverageSeo(stats, coverage)
  const updatedAt = stats && formatUtcTimestamp(stats.generated_at)
  const ttlMinutes = stats?.cache_ttl_seconds
    ? Math.round(stats.cache_ttl_seconds / 60)
    : null
  const pipelineOk = pipelineHealth(stats?.crawl)
  const stages = stats ? pipelineStages(stats.crawl) : []
  const extracted = typeof stats?.churches?.extracted === 'number' ? stats.churches.extracted : null
  const stale = typeof stats?.extraction?.stale === 'number' ? stats.extraction.stale : null
  const fresh = freshness(coverage)

  return (
    <>
      <EditorialHeader />
      <div className="editorial-support editorial-peach">
        <EditorialSection label="Status" />
        <EditorialEdges />
        <div className="content-page">
          <Seo
            title={seo.title}
            description={seo.description}
            canonicalPath="/status"
          />
          <p className="eyebrow">Live data</p>
          <h1>Coverage &amp; data quality</h1>
          <p className="content-lede">
            ChurchMap publishes the limits of its data because a useful profile should never look more complete than it is.
          </p>

          <CoverageSections coverage={coverage} status={coverageStatus} />

          <AccuracyRules />

          <section className="coverage-section" aria-labelledby="directory-title">
            <h2 id="directory-title">The directory</h2>
            {error && !stats && <p className="error-msg">{error}</p>}
            {!stats && !error && <p className="loading">Loading current coverage…</p>}
            {stats && (
              <>
                <div className="status-grid">
                  <article>
                    <span>Churches known</span>
                    <strong>{countText(directory.total)}</strong>
                  </article>
                  <article>
                    <span>Websites recorded</span>
                    <strong>{countText(directory.withWebsite)}</strong>
                    {directory.withWebsitePct !== null && (
                      <small>{directory.withWebsitePct}% of the directory</small>
                    )}
                  </article>
                  <article>
                    <span>Website summaries</span>
                    <strong>{countText(directory.withSummary)}</strong>
                  </article>
                </div>

                <p className="status-updated">
                  {updatedAt ? `Last calculated ${updatedAt}` : 'Live snapshot'}
                  {ttlMinutes ? ` · refreshed by the API every ${ttlMinutes} minutes` : ''}
                </p>
                {error && (
                  <p className="status-refresh-note">
                    Showing last recorded snapshot; live refresh failed ({error}).
                  </p>
                )}

                <details className="pipeline-section">
                  <summary className="pipeline-summary">
                    <span className="pipeline-title">Pipeline</span>
                    <span className={`pipeline-badge ${healthClass(pipelineOk)}`}>
                      {healthIcon(pipelineOk) && <Icon name={healthIcon(pipelineOk)} size={13} />}
                      {healthLabel(pipelineOk)}
                    </span>
                  </summary>

                  <div className="pipeline-body">
                    <div className="pipeline-grid">
                      <article className={healthClass(pipelineOk)}>
                        <span>Reading pipeline</span>
                        <strong>
                          {healthIcon(pipelineOk) && <><Icon name={healthIcon(pipelineOk)} />{' '}</>}
                          {healthLabel(pipelineOk)}
                        </strong>
                      </article>
                      {extracted !== null && (
                        <article>
                          <span>Extraction attempts</span>
                          <strong>{formatCount(extracted)}</strong>
                          {typeof stats.churches?.with_website === 'number' && (
                            <small>
                              {stats.churches.extracted_pct_of_website != null
                                ? `${stats.churches.extracted_pct_of_website}% of all ${formatCount(stats.churches.with_website)} recorded websites`
                                : `All ${formatCount(stats.churches.with_website)} recorded websites`}
                            </small>
                          )}
                        </article>
                      )}
                      {stale !== null && (
                        <article>
                          <span>Stale against prompt</span>
                          <strong>{formatCount(stale)}</strong>
                          <small>
                            {stats.extraction?.stale_pct != null
                              ? `${stats.extraction.stale_pct}% of extraction attempts`
                              : 'Older prompt or model'}
                          </small>
                        </article>
                      )}
                    </div>

                    {stages.length > 0 && (
                      <dl className="pipeline-stages">
                        {stages.map(stage => (
                          <div key={stage.name} className="pipeline-stage-row">
                            <dt>{stage.label}</dt>
                            <dd>
                              <span className={stageClass(stage.stale)}>
                                {stageLabel(stage.stale)}
                              </span>
                              {stage.lastProgress && (
                                <span className="stage-time"> · last progress {stage.lastProgress}</span>
                              )}
                            </dd>
                          </div>
                        ))}
                      </dl>
                    )}
                  </div>
                </details>
              </>
            )}
          </section>

          <footer className="coverage-freshness">
            {fresh ? (
              <p>
                Data as of {fresh.asOf ?? UNKNOWN}
                {fresh.snapshotAt && <> · snapshot {fresh.snapshotAt}</>}
                {fresh.run && <> · run {fresh.run}</>}. Updated weekly.
              </p>
            ) : (
              <p>Visit-ready numbers update weekly.</p>
            )}
            <p>Directory counts and pipeline health are live from the API.</p>
          </footer>
          <a className="primary-link" href="/search">Search churches <Icon name="arrow" /></a>
        </div>
      </div>
    </>
  )
}
