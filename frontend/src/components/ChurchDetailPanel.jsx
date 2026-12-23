import { useEffect, useRef, useState } from 'react'
import { MapContainer, TileLayer, Marker } from 'react-leaflet'
import DimensionBars from './DimensionBars'
import RatingSummary, { ReviewDims } from './RatingSummary'
import ReviewForm from './ReviewForm'
import ChurchCard from './ChurchCard'
import AboutSection from './AboutSection'
import ProgramsSection from './ProgramsSection'
import Icon from './Icon'
import { churchMarkerIcon } from './mapMarker'
import 'leaflet/dist/leaflet.css'
import { enrichChurch, getChurch, getReviews, getSimilarChurches } from '../api/client'
import CallFirstLabel from './CallFirstLabel'
import DenominationLabel from './DenominationLabel'
import VerifiedBadge from './VerifiedBadge'
import VisitDetails from './VisitDetails'
import DenominationDefaults from './DenominationDefaults'
import OsmFacts from './OsmFacts'
import OsmDataNotice from './OsmDataNotice'
import { denominationLabel, isCallFirst } from '../churchProfile'

function ReviewCard({ review }) {
  const full = Math.round(review.rating || 0)
  return (
    <div className="review-card">
      <div className="review-stars">{'★'.repeat(full)}{'☆'.repeat(5 - full)}</div>
      <ReviewDims review={review} />
      {review.comment && <p className="review-comment">{review.comment}</p>}
      <div className="review-date">
        {review.created_at ? new Date(review.created_at).toLocaleDateString() : ''}
      </div>
    </div>
  )
}

export default function ChurchDetailPanel({ churchId, prefs, onBack, onSelect }) {
  const [church, setChurch] = useState(null)
  const [reviewData, setReviewData] = useState(null)
  const [loading, setLoading] = useState(true)
  const [reviewCount, setReviewCount] = useState(0)
  const [similarChurches, setSimilarChurches] = useState(null)
  const [enrichData, setEnrichData] = useState(null)
  const [photoIdx, setPhotoIdx] = useState(0)
  const [churchError, setChurchError] = useState(null)
  const [reviewsError, setReviewsError] = useState(null)
  const loadRef = useRef(null)

  async function fetchChurch(isLive) {
    try {
      const data = await getChurch(churchId)
      if (!isLive()) return
      setChurch(data)
      setChurchError(null)
    } catch (e) {
      if (!isLive()) return
      setChurchError(e.status === 404 ? 'Church not found' : e.message)
    }
  }

  async function fetchSimilar(isLive) {
    try {
      const data = await getSimilarChurches(churchId)
      if (!isLive()) return
      setSimilarChurches(data)
    } catch {
      // Similar churches are supplementary and should not block the panel.
    }
  }

  async function fetchEnrich(isLive) {
    try {
      const data = await enrichChurch(churchId)
      if (!isLive()) return
      if (data.photos?.length || data.hours?.length) setEnrichData(data)
    } catch {
      // Enrichment is best-effort and should not block the church profile.
    }
  }

  async function fetchReviews(isLive) {
    try {
      const data = await getReviews(churchId)
      if (!isLive()) return
      setReviewData(data)
      setReviewCount(data.visitor_count ?? data.reviews.length)
      setReviewsError(null)
    } catch (e) {
      if (!isLive()) return
      setReviewsError(e.message)
    }
  }

  async function handleReviewSubmitted() {
    const token = loadRef.current
    if (!token) return
    const isLive = () => token.active
    await Promise.allSettled([fetchChurch(isLive), fetchReviews(isLive)])
  }

  useEffect(() => {
    const token = { active: true }
    loadRef.current = token
    const isLive = () => token.active
    setLoading(true)
    setEnrichData(null)
    setPhotoIdx(0)
    setChurch(null)
    setReviewData(null)
    setReviewCount(0)
    setSimilarChurches(null)
    setChurchError(null)
    setReviewsError(null)
    Promise.allSettled([fetchChurch(isLive), fetchReviews(isLive), fetchSimilar(isLive)])
      .then(() => {
        if (!isLive()) return
        setLoading(false)
        fetchEnrich(isLive)
      })
    return () => {
      token.active = false
      if (loadRef.current === token) loadRef.current = null
    }
  }, [churchId]) // eslint-disable-line react-hooks/exhaustive-deps

  if (loading) return <div className="loading" style={{ padding: '2rem 0' }}>Loading…</div>

  return (
    <div className="detail-panel">
      <button className="back-link" onClick={onBack}>← Back to results</button>

      {churchError
        ? <p className="error-msg">{churchError}</p>
        : church && (
          <>
            <div className="profile-masthead">
              <div className="detail-header">
                <h1>{church.name}</h1>
                {denominationLabel(church) && <p className="denom"><DenominationLabel church={church} /></p>}
                <VerifiedBadge church={church} linked />
                {(church.website || church.phone || church.latitude || isCallFirst(church)) && (
                  <div className="detail-info-bar">
                    {church.website && (
                      <a href={church.website} target="_blank" rel="noopener noreferrer" className="info-link">
                        <Icon name="globe" /> Website
                      </a>
                    )}
                    {church.phone && (
                      <a href={`tel:${church.phone}`} className="info-link">
                        <Icon name="phone" /> {church.phone}
                      </a>
                    )}
                    <CallFirstLabel church={church} />
                    {church.latitude && church.longitude && (
                      <a
                        href={`https://www.google.com/maps/search/?api=1&query=${church.latitude},${church.longitude}`}
                        target="_blank" rel="noopener noreferrer" className="info-link"
                      >
                        <Icon name="pin" /> Directions
                      </a>
                    )}
                  </div>
                )}
              </div>
              {church.latitude && church.longitude && (
                <div className="panel-map">
                  <MapContainer
                    center={[church.latitude, church.longitude]}
                    zoom={15}
                    style={{ height: '180px', width: '100%' }}
                    zoomControl={false}
                    dragging={false}
                    scrollWheelZoom={false}
                    doubleClickZoom={false}
                  >
                    <TileLayer
                      attribution='&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>'
                      url="https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png"
                    />
                    <Marker position={[church.latitude, church.longitude]} icon={churchMarkerIcon()} />
                  </MapContainer>
                </div>
              )}
            </div>
            <div className="profile-facts">
              <VisitDetails church={church} />
              {enrichData?.editorial && (
                <p className="church-editorial">{enrichData.editorial}</p>
              )}

              <div className={`meta${church.review_count ? '' : ' meta-empty'}`}>
                {church.review_count > 0
                  ? <RatingSummary church={church} />
                  : <span className="profile-status">No visitor ratings yet</span>}
                {enrichData?.rating != null && (
                  <span className="google-rating">
                    <span className="stars">★</span> {enrichData.rating} Google ({enrichData.review_count?.toLocaleString()})
                  </span>
                )}
                {enrichData?.wheelchair && <span className="tag"><Icon name="accessible" size={14} /> Accessible</span>}
                {church.tags?.map(t => <span key={t} className="tag">{t}</span>)}
              </div>

              <ProgramsSection church={church} prefs={prefs} />

              <AboutSection summary={church.website_summary} tags={church.extracted_tags} />

              {enrichData?.hours?.length > 0 && (
                <div className="opening-hours">
                  <h3 className="hours-title">Opening hours</h3>
                  <ul className="hours-list">
                    {enrichData.hours.map((line, i) => <li key={i}>{line}</li>)}
                  </ul>
                </div>
              )}

              <OsmFacts church={church} />

              <DenominationDefaults church={church} />

              <OsmDataNotice className="detail-osm-notice" />
            </div>

            {enrichData?.photos?.length > 0 && (
              <div className="detail-photos" style={{ marginTop: '1rem' }}>
                <img src={enrichData.photos[photoIdx]} alt={church.name} className="detail-photo-main" />
                {enrichData.photos.length > 1 && (
                  <div className="photo-dots">
                    {enrichData.photos.map((_, i) => (
                      <button
                        key={i}
                        className={`photo-dot${i === photoIdx ? ' active' : ''}`}
                        onClick={() => setPhotoIdx(i)}
                        aria-label={`Photo ${i + 1}`}
                      />
                    ))}
                  </div>
                )}
              </div>
            )}
          </>
        )
      }

      {enrichData?.reviews?.length > 0 && (
        <>
          <h2 className="section-title">Google reviews</h2>
          {enrichData.reviews.map((r, i) => (
            <div key={i} className="review-card">
              <div className="review-stars">{'★'.repeat(r.rating || 0)}{'☆'.repeat(5 - (r.rating || 0))}</div>
              {r.text && <p className="review-comment">{r.text}</p>}
              <div className="review-date">{r.author}{r.time ? ` · ${r.time}` : ''}</div>
            </div>
          ))}
        </>
      )}

      <h2 className="section-title">Ratings from signed-in visitors</h2>
      {reviewsError
        ? <p className="error-msg">{reviewsError}</p>
        : <DimensionBars dimensions={reviewData?.dimensions} counts={reviewData?.dimension_counts} dimensionValues={reviewData?.dimension_values} reviews={reviewData?.reviews} animKey={reviewCount} />
      }

      <h2 className="section-title">Visitor ratings ({reviewCount})</h2>
      {!reviewsError && (reviewData?.reviews.length === 0
        ? <p style={{ color: 'var(--text-3)', fontSize: '0.88rem' }}>No visitor ratings yet. Visited? Sign in below to rate it.</p>
        : reviewData?.reviews.map(r => <ReviewCard key={r.id} review={r} />)
      )}

      {!churchError && church && similarChurches?.length > 0 && (
        <>
          <h2 className="section-title">Similar churches</h2>
          <div className="similar-panel-list">
            {similarChurches.map(c => (
              <div key={c.id} className="card-wrapper" onClick={() => onSelect(c.id)} style={{ cursor: 'pointer' }}>
                <ChurchCard church={c} />
              </div>
            ))}
          </div>
        </>
      )}

      {!churchError && church && (
        <>
          <h2 className="section-title">Rate your visit</h2>
          <ReviewForm churchId={church.id} onSubmitted={handleReviewSubmitted} />
        </>
      )}
    </div>
  )
}
