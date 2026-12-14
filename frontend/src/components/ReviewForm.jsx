import { useEffect, useRef, useState } from 'react'
import GoogleSignInButton from './GoogleSignInButton'
import StarInput from './StarInput'
import { useAuth } from '../context/AuthContext'
import { submitReview } from '../api/client'

// What one visit can show (#160): welcome and worship, plus kids only for a
// visitor who brought them. The rest is optional, under "Add more".
const VISIT_FIELDS = [
  { key: 'community_warmth', label: 'Were you welcomed?' },
  { key: 'worship_energy',   label: 'Worship energy' },
]
const KIDS_FIELD = { key: 'childrens_programs', label: 'Kids: how was it for them?' }
const MORE_FIELDS = [
  { key: 'sermon_depth',         label: 'Sermon depth' },
  { key: 'theological_openness', label: 'Theological stance (1 traditional, 5 progressive)' },
  { key: 'facilities',           label: 'Facilities' },
]

const REVIEW_BUTTON = {
  type: 'standard',
  theme: 'outline',
  size: 'large',
  text: 'signin_with',
  shape: 'rectangular',
  logo_alignment: 'left',
}

function DimInput({ field, dims, setDim }) {
  return (
    <div className="form-row">
      <label>{field.label} <span className="optional">(optional)</span></label>
      <StarInput value={dims[field.key] ?? null} onChange={v => setDim(field.key, v)} name={field.label} />
    </div>
  )
}

export default function ReviewForm({ churchId, onSubmitted }) {
  const { user, token, handleGoogleCredential, logout } = useAuth()
  const [rating, setRating] = useState(null)
  const [comment, setComment] = useState('')
  const [dims, setDims] = useState({})
  const [broughtKids, setBroughtKids] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [success, setSuccess] = useState(false)
  const [error, setError] = useState(null)
  const mountedRef = useRef(true)
  const currentIdRef = useRef(churchId)
  currentIdRef.current = churchId

  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])

  // A rating form belongs to one church: switching church clears the draft
  // and ignores a late completion for the church that is no longer shown.
  useEffect(() => {
    setRating(null)
    setComment('')
    setDims({})
    setBroughtKids(false)
    setSubmitting(false)
    setSuccess(false)
    setError(null)
  }, [churchId])

  function setDim(key, val) {
    setDims(prev => ({ ...prev, [key]: val }))
  }

  async function handleSubmit(e) {
    e.preventDefault()
    if (!rating) { setError('Please select an overall rating.'); return }
    if (!token) { setError('Please sign in first.'); return }
    const submittedFor = churchId
    const isCurrent = () => mountedRef.current && currentIdRef.current === submittedFor
    setSubmitting(true)
    setError(null)
    const chosen = Object.entries(dims)
      .filter(([key, v]) => v != null && (broughtKids || key !== KIDS_FIELD.key))
    try {
      await submitReview({
        church_id: submittedFor,
        rating,
        comment: comment.trim() || null,
        ...Object.fromEntries(chosen),
      }, token)
      if (!isCurrent()) return
      setSuccess(true)
      setRating(null)
      setComment('')
      setDims({})
      setBroughtKids(false)
      await onSubmitted()
    } catch (e) {
      if (!isCurrent()) return
      setError(e.message)
    } finally {
      if (isCurrent()) setSubmitting(false)
    }
  }

  if (success) {
    return (
      <div className="review-form">
        <p className="submit-success" role="status">✓ Thanks for rating your visit, {user?.name}.</p>
      </div>
    )
  }

  // Not signed in — show sign-in gate
  if (!user) {
    return (
      <div className="review-form review-signin-gate">
        <p className="signin-prompt">Visited? Sign in with Google to rate your visit.</p>
        <GoogleSignInButton immediate onCredential={handleGoogleCredential} options={REVIEW_BUTTON} />
      </div>
    )
  }

  // Signed in — show form
  return (
    <form className="review-form" onSubmit={handleSubmit}>
      <div className="reviewer-bar">
        {user.avatar_url && (
          <img src={user.avatar_url} alt={user.name} className="reviewer-avatar" referrerPolicy="no-referrer" />
        )}
        <span className="reviewer-name">Rating as <strong>{user.name}</strong></span>
        <button type="button" className="signout-btn" onClick={logout}>Sign out</button>
      </div>
      <p className="rating-form-intro">Rate only what your visit showed you. Your name and rating are public.</p>

      <div className="form-row">
        <label>Overall <span style={{ color: '#e53e3e' }}>*</span></label>
        <StarInput value={rating} onChange={setRating} name="overall" />
      </div>

      {VISIT_FIELDS.map(field => <DimInput key={field.key} field={field} dims={dims} setDim={setDim} />)}

      <label className="kids-toggle">
        <input type="checkbox" checked={broughtKids} onChange={e => setBroughtKids(e.target.checked)} />
        I brought kids
      </label>
      {broughtKids && <DimInput field={KIDS_FIELD} dims={dims} setDim={setDim} />}

      <details className="rating-more">
        <summary>Add more</summary>
        {MORE_FIELDS.map(field => <DimInput key={field.key} field={field} dims={dims} setDim={setDim} />)}
        <div className="form-row">
          <label>Comment <span className="optional">(optional)</span></label>
          <textarea
            value={comment}
            onChange={e => setComment(e.target.value)}
            placeholder="What was your visit like?"
            maxLength={1000}
          />
        </div>
      </details>

      {error && <p className="submit-error" role="alert">{error}</p>}

      <button type="submit" className="submit-btn" disabled={submitting}>
        {submitting ? 'Submitting…' : 'Submit rating'}
      </button>
    </form>
  )
}
