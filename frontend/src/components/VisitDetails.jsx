import Icon from './Icon'

// Visit-critical facts on a church profile (address, Sunday time, directions
// status) with direct source/checked links when verified, and explicit
// "not confirmed yet" markers when missing (#155).

const CHECKED_DATE = new Intl.DateTimeFormat('en-US', {
  month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC',
})

const SOURCE_TYPES = {
  own_site: 'church website',
  denomination: 'denomination',
  fb_page: 'Facebook Page',
}

function formatCheckedDate(iso) {
  if (typeof iso !== 'string') return null
  const parsed = new Date(iso)
  return Number.isNaN(parsed.getTime()) ? null : CHECKED_DATE.format(parsed)
}

function FactEvidence({ source, osm }) {
  if (source) {
    const date = formatCheckedDate(source.checked_at)
    const label = SOURCE_TYPES[source.source_type] || 'checked source'
    return (
      <span className="visit-fact-source">
        {[label, date ? `checked ${date}` : null].filter(Boolean).join(' · ')}
        {source.source_url && (
          <>
            {' · '}
            <a href={source.source_url} target="_blank" rel="noopener noreferrer">View source</a>
          </>
        )}
      </span>
    )
  }
  if (osm?.osm_url) {
    return (
      <span className="visit-fact-source">
        <a href={osm.osm_url} target="_blank" rel="noopener noreferrer">OpenStreetMap</a>
      </span>
    )
  }
  return null
}

export default function VisitDetails({ church }) {
  const street = typeof church.address === 'string' && church.address.trim()
    ? church.address.trim()
    : null
  const cityState = [church.city, church.state].filter(Boolean).join(', ')
  const serviceTime = typeof church.service_times === 'string' && church.service_times.trim()
    ? church.service_times.trim()
    : null
  const hasCoords = Boolean(church.latitude && church.longitude)
  const sources = church.fact_sources || {}
  const osm = church.osm_sources || {}

  return (
    <div className="visit-details">
      <div className="visit-detail-row">
        {street ? (
          <p className="address">
            {[street, cityState].filter(Boolean).join(', ')}
          </p>
        ) : (
          <p className="address visit-detail-unknown">
            {cityState ? `${cityState} · ` : ''}Street address not confirmed yet
          </p>
        )}
        {street && <FactEvidence source={sources.address} osm={osm.street} />}
      </div>

      <div className="visit-detail-row">
        {serviceTime ? (
          <p className="service-times">
            <Icon name="clock" size={15} /> {serviceTime}
          </p>
        ) : (
          <p className="service-times visit-detail-unknown">
            <Icon name="clock" size={15} /> Sunday time not confirmed yet
          </p>
        )}
        {serviceTime && <FactEvidence source={sources.service_times} osm={osm.service_times} />}
      </div>

      {!hasCoords && (
        <p className="visit-detail-unknown visit-detail-unmapped">
          Directions unavailable — location not mapped yet.
        </p>
      )}
    </div>
  )
}
