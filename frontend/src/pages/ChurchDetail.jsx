import { useEffect, useRef, useState } from 'react'
import { useParams, useNavigate } from 'react-router-dom'
import { MapContainer, TileLayer, Marker } from 'react-leaflet'
import AccountButton from '../components/AccountButton'
import DimensionBars from '../components/DimensionBars'
import RatingSummary, { ReviewDims } from '../components/RatingSummary'
import ReviewForm from '../components/ReviewForm'
import ChurchCard from '../components/ChurchCard'
import AboutSection from '../components/AboutSection'
import ProgramsSection from '../components/ProgramsSection'
import VisitCheckin from '../components/VisitCheckin'
import ReportWrongInfo from '../components/ReportWrongInfo'
import Icon from '../components/Icon'
import Seo from '../components/Seo'
import { churchMarkerIcon } from '../components/mapMarker'
import 'leaflet/dist/leaflet.css'
import { enrichChurch, getChurch, getReviews, getSimilarChurches } from '../api/client'
import { buildChurchSeo } from '../seo/church'
import CallFirstLabel from '../components/CallFirstLabel'
import DenominationLabel from '../components/DenominationLabel'
import VerifiedBadge from '../components/VerifiedBadge'
import VisitDetails from '../components/VisitDetails'
import DenominationDefaults from '../components/DenominationDefaults'
import OsmFacts from '../components/OsmFacts'
import OsmDataNotice from '../components/OsmDataNotice'
import { denominationLabel, isCallFirst } from '../churchProfile'
import { EMPTY_PREFERENCES, loadPreferences } from '../preferences'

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

export default function ChurchDetail() {
  const { id } = useParams()
  // A route change starts a fresh detail view, so old state, forms and
  // in-flight responses cannot leak into the newly shown church (#189).
  return <ChurchDetailView key={id} id={id} />
}

function ChurchDetailView({ id }) {
  const navigate = useNavigate()
  const [church, setChurch] = useState(null)
  const [reviewData, setReviewData] = useState(null)
  const [churchError, setChurchError] = useState(null)
  const [reviewsError, setReviewsError] = useState(null)
  const [loading, setLoading] = useState(true)
  const [reviewCount, setReviewCount] = useState(0)
  const [similarChurches, setSimilarChurches] = useState(null)
  const [similarError, setSimilarError] = useState(null)
  const [enrichData, setEnrichData] = useState(null)
  const [photoIdx, setPhotoIdx] = useState(0)
  const [prefs, setPrefs] = useState(EMPTY_PREFERENCES)
  const loadRef = useRef(null)

  useEffect(() => {
    setPrefs(loadPreferences())
  }, [])

  async function fetchChurch(isLive) {
    try {
      const data = await getChurch(id)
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
      const data = await getSimilarChurches(id)
      if (!isLive()) return
      setSimilarChurches(data)
      setSimilarError(null)
    } catch (e) {
      if (!isLive()) return
      setSimilarError(e.message)
    }
  }

  async function fetchEnrich(isLive) {
    try {
      const data = await enrichChurch(id)
      if (!isLive()) return
      if (data.photos?.length || data.hours?.length) setEnrichData(data)
    } catch {
      // enrichment is best-effort, never blocks the page
    }
  }

  async function fetchReviews(isLive) {
    try {
      const data = await getReviews(id)
      if (!isLive()) return
      setReviewData(data)
      setReviewCount(data.visitor_count ?? data.reviews.length)
      setReviewsError(null)
    } catch (e) {
      if (!isLive()) return
      setReviewsError(e.message)
    }
  }

  useEffect(() => {
    const token = { active: true }
    loadRef.current = token
    const isLive = () => token.active
    setLoading(true)
    setChurch(null)
    setReviewData(null)
    setReviewCount(0)
    setChurchError(null)
    setReviewsError(null)
    setSimilarChurches(null)
    setSimilarError(null)
    setEnrichData(null)
    setPhotoIdx(0)
    Promise.allSettled([fetchChurch(isLive), fetchReviews(isLive), fetchSimilar(isLive)]).then(() => {
      if (!isLive()) return
      setLoading(false)
      fetchEnrich(isLive)
    })
    return () => {
      token.active = false
      if (loadRef.current === token) loadRef.current = null
    }
  }, [id]) // eslint-disable-line react-hooks/exhaustive-deps

  async function handleReviewSubmitted() {
    const token = loadRef.current
    if (!token) return
    const isLive = () => token.active
    await Promise.allSettled([fetchChurch(isLive), fetchReviews(isLive)])
  }

  if (loading) {
    return (
      <>
        <Seo title="Loading church profile" description="Loading a ChurchMap church profile." canonicalPath={`/church/${id}`} />
        <div className="loading">Loading…</div>
      </>
    )
  }

  const churchSeo = church ? buildChurchSeo(church) : null

  return (
    <div className="detail-page">
      {churchSeo
        ? <Seo {...churchSeo} />
        : (
          <Seo
            title="Church not found"
            description="Church profile on ChurchMap."
            canonicalPath={`/church/${id}`}
          />
        )}
      <div className="detail-topbar">
        <button className="back-link" onClick={() => navigate(-1)}>← Back to search</button>
        <AccountButton />
      </div>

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
                        target="_blank"
                        rel="noopener noreferrer"
                        className="info-link"
                      >
                        <Icon name="pin" /> Get directions
                      </a>
                    )}
                  </div>
                )}
              </div>
              {church.latitude && church.longitude && (
                <div className="detail-map">
                  <MapContainer
                    center={[church.latitude, church.longitude]}
                    zoom={15}
                    style={{ height: '220px', width: '100%' }}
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
                {enrichData?.wheelchair && (
                  <span className="tag"><Icon name="accessible" size={14} /> Accessible</span>
                )}
                {church.tags?.map(t => <span key={t} className="tag">{t}</span>)}
              </div>

              <ProgramsSection church={church} prefs={prefs} />

              {(church.website_summary || church.extracted_tags) && (
                <AboutSection summary={church.website_summary} tags={church.extracted_tags} />
              )}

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

              <ReportWrongInfo churchId={church.id} />
            </div>

            {enrichData?.photos?.length > 0 && (
              <div className="detail-photos">
                <img
                  src={enrichData.photos[photoIdx]}
                  alt={church.name}
                  className="detail-photo-main"
                />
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

      {!churchError && church && <VisitCheckin churchId={church.id} />}

      {enrichData?.reviews?.length > 0 && (
        <>
          <h2 className="section-title">Google reviews</h2>
          <div className="google-reviews-list">
            {enrichData.reviews.map((r, i) => (
              <div key={i} className="review-card">
                <div className="review-stars">{'★'.repeat(r.rating || 0)}{'☆'.repeat(5 - (r.rating || 0))}</div>
                {r.text && <p className="review-comment">{r.text}</p>}
                <div className="review-date">{r.author}{r.time ? ` · ${r.time}` : ''}</div>
              </div>
            ))}
          </div>
        </>
      )}

      <h2 className="section-title">Ratings from signed-in visitors</h2>
      {reviewsError
        ? <p className="error-msg">{reviewsError}</p>
        : (
          <DimensionBars
            dimensions={reviewData?.dimensions}
            counts={reviewData?.dimension_counts}
            dimensionValues={reviewData?.dimension_values}
            reviews={reviewData?.reviews}
            animKey={reviewCount}
          />
        )
      }

      <h2 className="section-title">
        Visitor ratings ({reviewCount})
      </h2>
      {reviewsError
        ? null
        : reviewData?.reviews.length === 0
          ? <p className="empty-state">No visitor ratings yet. Visited? Sign in below to rate it.</p>
          : reviewData?.reviews.map(r => <ReviewCard key={r.id} review={r} />)
      }

      {!churchError && church && similarChurches !== null && similarChurches.length > 0 && (
        <>
          <h2 className="section-title">Similar churches</h2>
          {similarError
            ? <p className="error-msg">{similarError}</p>
            : (
              <div className="similar-churches-grid">
                {similarChurches.map(c => <ChurchCard key={c.id} church={c} />)}
              </div>
            )
          }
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
