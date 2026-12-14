import { useEffect, useRef, useState } from 'react'
import { getCheckins, submitCheckin } from '../api/client'
import {
  answersPayload,
  lastAnsweredText,
  listedQuestions,
  recentCheckin,
  rememberCheckin,
  tallyText,
} from '../visitCheckin'

// After-visit check-in (#160 part 1): one tap per listed fact, anonymous, no
// sign-in. Kept apart from the signed-in ratings below it.
export default function VisitCheckin({ churchId }) {
  const [facts, setFacts] = useState(null)
  const [loadError, setLoadError] = useState(null)
  const [answers, setAnswers] = useState({})
  const [honeypot, setHoneypot] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState(null)
  const [done, setDone] = useState(false)
  const mountedRef = useRef(true)
  const currentIdRef = useRef(churchId)
  currentIdRef.current = churchId

  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])

  useEffect(() => {
    let live = true
    setFacts(null)
    setLoadError(null)
    setAnswers({})
    setHoneypot('')
    setSubmitting(false)
    setError(null)
    setDone(recentCheckin(churchId))
    getCheckins(churchId)
      .then(data => { if (live) setFacts(data.facts || {}) })
      .catch(e => { if (live) setLoadError(e.message) })
    return () => { live = false }
  }, [churchId])

  const questions = listedQuestions(facts)
  const payload = answersPayload(answers)
  const answered = Object.keys(payload).length > 0

  function choose(fact, value) {
    setAnswers(prev => ({ ...prev, [fact]: prev[fact] === value ? null : value }))
  }

  async function handleSubmit(e) {
    e.preventDefault()
    if (!answered) { setError('Answer at least one question.'); return }
    const submittedFor = churchId
    const isCurrent = () => mountedRef.current && currentIdRef.current === submittedFor
    setSubmitting(true)
    setError(null)
    try {
      const body = await submitCheckin(submittedFor, { ...payload, ...(honeypot ? { website: honeypot } : {}) })
      rememberCheckin(submittedFor)
      if (!isCurrent()) return
      if (body.facts) setFacts(body.facts)
      setDone(true)
    } catch (err) {
      if (!isCurrent()) return
      setError(err.status === 429 ? err.message : `Couldn't send your check-in: ${err.message}`)
    } finally {
      if (isCurrent()) setSubmitting(false)
    }
  }

  return (
    <section className="visit-checkin" aria-labelledby="visit-checkin-title">
      <h2 className="section-title" id="visit-checkin-title">After your visit</h2>
      <p className="checkin-intro">
        Been here? Tell the next visitor whether what we list was right.
        Anonymous, no sign-in, and separate from ratings.
      </p>

      {loadError && <p className="error-msg">{loadError}</p>}
      {!loadError && facts === null && <p className="checkin-loading">Loading…</p>}
      {facts !== null && questions.length === 0 && (
        <p className="empty-state">
          This profile doesn&apos;t list a service time, street address, kids program or
          service language yet, so there is nothing to confirm.
        </p>
      )}

      {questions.length > 0 && (
        <form className="checkin-form" onSubmit={handleSubmit} noValidate>
          {questions.map(({ fact, question }) => {
            const last = lastAnsweredText(facts[fact])
            return (
              <fieldset key={fact} className="checkin-fact">
                <legend className="checkin-question">{question}</legend>
                <p className="checkin-listed">Listed: <span>{facts[fact].listed}</span></p>
                {!done && (
                  <div className="checkin-choices">
                    {['yes', 'no'].map(value => (
                      <button
                        key={value}
                        type="button"
                        className={`checkin-choice${answers[fact] === value ? ' active' : ''}`}
                        aria-pressed={answers[fact] === value}
                        onClick={() => choose(fact, value)}
                      >
                        {value === 'yes' ? 'Yes' : 'No'}
                      </button>
                    ))}
                  </div>
                )}
                <p className="checkin-tally">
                  From visitors: {tallyText(facts[fact])}{last ? ` · ${last}` : ''}
                </p>
              </fieldset>
            )
          })}

          {/* Honeypot: hidden from people and screen readers. */}
          <div className="checkin-hp" aria-hidden="true">
            <label>Website<input tabIndex={-1} autoComplete="off" value={honeypot} onChange={e => setHoneypot(e.target.value)} /></label>
          </div>

          {done ? (
            <p className="submit-success" role="status">Thanks. Your check-in helps the next visitor plan.</p>
          ) : (
            <>
              <p className="checkin-note">Skip anything you didn&apos;t notice.</p>
              {error && <p className="submit-error" role="alert">{error}</p>}
              <button type="submit" className="submit-btn" disabled={submitting || !answered}>
                {submitting ? 'Sending…' : 'Send check-in'}
              </button>
            </>
          )}
        </form>
      )}
    </section>
  )
}
