import CallFirstLabel from './CallFirstLabel'
import DenominationLabel from './DenominationLabel'
import EditorialCollage from './EditorialCollage'
import EditorialSection, { EditorialEdges } from './EditorialSection'
import VerifiedBadge from './VerifiedBadge'
import { denominationLabel, isCallFirst } from '../churchProfile'

export default function ProfileMasthead({ church, onBack }) {
  const location = [church.city, church.state].filter(Boolean).join(', ')
  const denomination = denominationLabel(church)
  const mapped = church.latitude != null && church.longitude != null
  return (
    <section className="profile-cover editorial-peach" aria-labelledby="profile-name">
      <EditorialSection label="Profile" />
      <EditorialEdges />
      <div className="profile-masthead">
        <div className="detail-header">
          <button className="back-link" onClick={onBack}>
            ← {church.city ? `Churches near ${church.city}` : 'Back to search'}
          </button>
          <h1 id="profile-name">{church.name}</h1>
          {(location || denomination) && <p className="denom">
            {location}{location && denomination && ' · '}{denomination && <DenominationLabel church={church} />}
          </p>}
          <div className="detail-info-bar">
            {mapped && <a
              href={`https://www.google.com/maps/search/?api=1&query=${church.latitude},${church.longitude}`}
              target="_blank"
              rel="noopener noreferrer"
              className="info-link profile-directions"
            >Directions →</a>}
            {church.website && <a href={church.website} target="_blank" rel="noopener noreferrer" className="info-link">Church website</a>}
            {church.phone && <a href={`tel:${church.phone}`} className="info-link">{church.phone}</a>}
          </div>
          <div className="profile-stamp">
            {isCallFirst(church) ? <CallFirstLabel church={church} /> : <VerifiedBadge church={church} linked />}
          </div>
        </div>
        <EditorialCollage slot="profile" />
      </div>
      <EditorialSection footer label={`No. ${church.id}`}>{location}</EditorialSection>
    </section>
  )
}
