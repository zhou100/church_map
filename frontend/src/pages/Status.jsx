import { useEffect, useState } from 'react'
import Icon from '../components/Icon'
import Seo from '../components/Seo'
import { getStats } from '../api/client'
import {
  buildStatusSeo,
  formatCount,
  formatUtcTimestamp,
  pipelineHealth,
  pipelineStages,
  statusCounts,
} from '../directoryCounts'

const UNKNOWN = 'Unknown'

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

export default function Status({ initialStats = null }) {
  const [stats, setStats] = useState(initialStats)
  const [error, setError] = useState('')

  useEffect(() => {
    getStats()
      .then(data => {
        setStats(data)
        setError('')
      })
      .catch(err => setError(err.message || 'Coverage is temporarily unavailable'))
  }, [])

  const directory = statusCounts(stats)
  const seo = buildStatusSeo(stats)
  const updatedAt = stats && formatUtcTimestamp(stats.generated_at)
  const ttlMinutes = stats?.cache_ttl_seconds
    ? Math.round(stats.cache_ttl_seconds / 60)
    : null
  const pipelineOk = pipelineHealth(stats?.crawl)
  const stages = stats ? pipelineStages(stats.crawl) : []
  const extracted = typeof stats?.churches?.extracted === 'number' ? stats.churches.extracted : null
  const stale = typeof stats?.extraction?.stale === 'number' ? stats.extraction.stale : null

  return (
    <div className="content-page">
      <Seo
        title={seo.title}
        description={seo.description}
        canonicalPath="/status"
      />
      <a className="content-wordmark" href="/">ChurchMap</a>
      <p className="eyebrow">Live data</p>
      <h1>Coverage &amp; status</h1>
      <p className="content-lede">
        ChurchMap publishes the limits of its data because a useful profile should never look more complete than it is.
      </p>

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
      <a className="primary-link" href="/search">Search churches <Icon name="arrow" /></a>
    </div>
  )
}
