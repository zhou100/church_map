import { memo } from 'react'
import { Link } from 'react-router-dom'
import Icon from './Icon'
import { isCallFirst, languageSignals, programHighlights } from '../churchProfile'
import CallFirstLabel from './CallFirstLabel'
import DenominationLabel from './DenominationLabel'
import VerifiedBadge from './VerifiedBadge'
import RatingSummary from './RatingSummary'

// Straight-line miles from the search's stated origin, measured by the API
// (`distance_miles`). A listing without coordinates says so instead of
// silently dropping out of a distance-ordered list.
function Distance({ church }) {
  const miles = church.distance_miles
  if (miles == null) return <span className="card-distance card-distance-unknown">Distance unknown</span>
  const label = miles < 0.1 ? 'nearby'
    : miles < 10 ? `${miles.toFixed(1)} mi`
    : `${Math.round(miles)} mi`
  return <span className="card-distance"><Icon name="pin" size={13} /> {label}</span>
}

function CardBody({ church, showDistance, showLocation, fitReason, kidsUnknown, position, interactive = false }) {
  const extracted = church.extracted_tags || {}
  const extractedValues = Object.values(extracted)
  const hasWebsiteInsights = Boolean(
    church.website_summary ||
    extractedValues.some(value => Array.isArray(value) ? value.length : value)
  )
  const signals = languageSignals(church).filter(({ language }) => language.toLowerCase() !== 'english')
  const tags = [...new Map([
    ...signals.filter(({ source }) => source === 'verified').map(({ language }) => [language, 'tag-lang']),
    ...(church.cultural_background ? [[church.cultural_background, 'tag-culture']] : []),
    ...(church.tags || []).map(tag => [tag, '']),
  ].map(([tag, style]) => [tag.toLowerCase(), { tag, style }])).values()]
  const seen = new Set(tags.map(({ tag }) => tag.toLowerCase()))
  const websiteTags = [
    extracted.worship_style?.replaceAll('-', ' '),
    ...signals.filter(({ source }) => source === 'website').map(({ language }) => language),
    ...(Array.isArray(extracted.vibe_tags) ? extracted.vibe_tags : []),
  ].filter(tag => {
    if (!tag || seen.has(tag.toLowerCase())) return false
    seen.add(tag.toLowerCase())
    return true
  })
  const programs = programHighlights(church)

  return (
    <div className="card-body">
      {position != null && <span className="result-position" aria-hidden="true">{String(position).padStart(2, '0')}</span>}
      <h3>{church.name}</h3>
      <p className="card-denom"><DenominationLabel church={church} fallback="Church" /></p>
      {position == null && <VerifiedBadge church={church} />}
      {isCallFirst(church) && (
        <div className="call-first-card-row">
          <CallFirstLabel church={church} />
          {(church.phone || church.website) && (
            <div className="call-first-contacts">
              {church.phone && (interactive ? (
                <a
                  href={`tel:${church.phone}`}
                  className="call-first-contact"
                  onClick={e => e.stopPropagation()}
                >
                  <Icon name="phone" size={12} /> {church.phone}
                </a>
              ) : (
                <span className="call-first-contact">
                  <Icon name="phone" size={12} /> {church.phone}
                </span>
              ))}
              {church.website && (interactive ? (
                <a
                  href={church.website}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="call-first-contact"
                  onClick={e => e.stopPropagation()}
                >
                  <Icon name="globe" size={12} /> Website
                </a>
              ) : (
                <span className="call-first-contact">
                  <Icon name="globe" size={12} /> Website
                </span>
              ))}
            </div>
          )}
        </div>
      )}
      {showLocation && (church.city || church.state) && (
        <p className="card-location">
          {[church.address, church.city, church.state].filter(Boolean).join(', ')}
        </p>
      )}
      {position != null && <>
        <dl className="result-visit-facts">
          <div><dt>Sunday</dt><dd>{church.service_times?.trim() || 'Not found yet'}</dd></div>
          <div>
            <dt>Kids</dt>
            <dd>{church.kids_program?.trim() || programs.join(' · ') || 'Not found yet'}</dd>
            {!church.kids_program && programs.length > 0 && <dd className="result-fact-source">From their website</dd>}
          </div>
        </dl>
        {church.website_summary && <p className="result-description"><span className="sr-only">From their website: </span>{church.website_summary}</p>}
      </>}
      <div className={`card-meta${church.review_count ? '' : ' card-meta-empty'}`}>
        {church.review_count ? (
          <RatingSummary church={church} />
        ) : (
          <span className="profile-status">
            {hasWebsiteInsights ? 'Website profile available' : 'Website not read yet'}
          </span>
        )}
        {position != null && <VerifiedBadge church={church} />}
        {showDistance && <Distance church={church} />}
      </div>
      {fitReason && (
        <p className="card-fit">
          <Icon name="check" size={12} />
          {fitReason}
        </p>
      )}
      {(tags.length > 0 || websiteTags.length > 0) && (
        <div className="tag-list">
          {tags.map(({ tag, style }) => <span key={tag} className={`tag ${style}`}>{tag}</span>)}
          {websiteTags.length > 0 && (
            <span className="website-card-tags" role="group" aria-label="From their website">
              <span className="website-card-source">From their website</span>
              {websiteTags.map(tag => <span key={tag} className="website-card-chip">{tag}</span>)}
            </span>
          )}
        </div>
      )}
      {programs.length > 0 && position == null ? (
        <p className="card-programs">
          <span className="website-card-source">Kids · from their website</span>
          <span>{programs.join(' · ')}</span>
        </p>
      ) : kidsUnknown ? (
        <p className="card-programs card-programs-unknown">{kidsUnknown}</p>
      ) : null}
    </div>
  )
}

function ChurchCard({ church, showDistance = false, showLocation = false, fitReason = '', kidsUnknown = '', position, onSelect }) {
  if (onSelect) {
    return (
      <div
        className="church-card"
        onClick={() => onSelect(church.id)}
        role="button"
        tabIndex={0}
        onKeyDown={e => {
          if (e.target !== e.currentTarget) return
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault()
            onSelect(church.id)
          }
        }}
      >
        <CardBody church={church} showDistance={showDistance} showLocation={showLocation} fitReason={fitReason} kidsUnknown={kidsUnknown} position={position} interactive />
      </div>
    )
  }

  return (
    <Link to={`/church/${church.id}`} className="church-card">
      <CardBody church={church} showDistance={showDistance} showLocation={showLocation} fitReason={fitReason} kidsUnknown={kidsUnknown} position={position} />
    </Link>
  )
}

export default memo(ChurchCard)
