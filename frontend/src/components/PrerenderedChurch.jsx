import AboutSection from './AboutSection'
import CallFirstLabel from './CallFirstLabel'
import DenominationLabel from './DenominationLabel'
import Icon from './Icon'
import OsmFacts from './OsmFacts'
import OsmDataNotice from './OsmDataNotice'
import { denominationLabel, isCallFirst } from '../churchProfile'

export default function PrerenderedChurch({ church }) {
  const location = [church.address, church.city, church.state].filter(Boolean).join(', ')

  return (
    <main className="detail-page prerendered-church">
      <a className="content-wordmark" href="/">ChurchMap</a>
      <article>
        <header className="detail-header">
          <h1>{church.name}</h1>
          {denominationLabel(church) && <p className="denom"><DenominationLabel church={church} /></p>}
          {location && <p className="address">{location}</p>}
          {(church.website || church.phone || isCallFirst(church)) && (
            <div className="detail-info-bar">
              {church.website && (
                <a className="info-link" href={church.website}>
                  <Icon name="globe" /> Website
                </a>
              )}
              {church.phone && (
                <a className="info-link" href={`tel:${church.phone}`}>
                  <Icon name="phone" /> {church.phone}
                </a>
              )}
              <CallFirstLabel church={church} />
            </div>
          )}
          <OsmFacts church={church} />
        </header>
        <AboutSection
          summary={church.website_summary}
          tags={church.extracted_tags}
        />
        <OsmDataNotice />
      </article>
    </main>
  )
}
