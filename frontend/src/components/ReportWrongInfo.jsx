import { useEffect, useRef, useState } from 'react'
import { submitReport } from '../api/client'
import { NOTE_MAX, REPORT_FIELDS, REPORT_REASONS, reportPayload } from '../reportWrongInfo'

// "Something wrong here?" (#160): a closed disclosure on the profile. The
// report goes to the owner's review queue; it is anonymous, not shown
// publicly, and never changes the listing by itself.
export default function ReportWrongInfo({ churchId }) {
  const [field, setField] = useState('')
  const [reason, setReason] = useState('')
  const [note, setNote] = useState('')
  const [honeypot, setHoneypot] = useState('')
  const [sending, setSending] = useState(false)
  const [error, setError] = useState(null)
  const [sent, setSent] = useState(false)
  const mountedRef = useRef(true)
  const currentIdRef = useRef(churchId)
  currentIdRef.current = churchId

  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])

  // A report form belongs to one church: switching church starts clean and
  // a late submission for the old church cannot mark the new one as sent.
  useEffect(() => {
    setField('')
    setReason('')
    setNote('')
    setHoneypot('')
    setSending(false)
    setError(null)
    setSent(false)
  }, [churchId])

  async function handleSubmit(e) {
    e.preventDefault()
    const check = reportPayload({ field, reason, note })
    if (!check.ok) { setError(check.error); return }
    const submittedFor = churchId
    const isCurrent = () => mountedRef.current && currentIdRef.current === submittedFor
    setSending(true)
    setError(null)
    try {
      await submitReport(submittedFor, { ...check.payload, ...(honeypot ? { website: honeypot } : {}) })
      if (!isCurrent()) return
      setSent(true)
    } catch (err) {
      if (!isCurrent()) return
      setError(err.status === 429 ? err.message : `Couldn't send your report: ${err.message}`)
    } finally {
      if (isCurrent()) setSending(false)
    }
  }

  return (
    <details className="report-wrong">
      <summary>Something wrong here? Report it</summary>
      {sent ? (
        <p className="submit-success" role="status">Thanks. We&apos;ll check it before changing anything.</p>
      ) : (
        <form className="report-form" onSubmit={handleSubmit} noValidate>
          <p className="report-intro">
            Anonymous. We review each report against the church&apos;s own sources; nothing changes until then.
          </p>
          <div className="report-row">
            <label htmlFor={`report-field-${churchId}`}>What is wrong?</label>
            <select id={`report-field-${churchId}`} value={field} onChange={e => setField(e.target.value)}>
              <option value="">Choose…</option>
              {REPORT_FIELDS.map(f => <option key={f.value} value={f.value}>{f.label}</option>)}
            </select>
          </div>
          <div className="report-row">
            <label htmlFor={`report-reason-${churchId}`}>Why?</label>
            <select id={`report-reason-${churchId}`} value={reason} onChange={e => setReason(e.target.value)}>
              <option value="">Choose…</option>
              {REPORT_REASONS.map(r => <option key={r.value} value={r.value}>{r.label}</option>)}
            </select>
          </div>
          <div className="report-row">
            <label htmlFor={`report-note-${churchId}`}>
              What is right? <span className="optional">(optional, no names or contact details)</span>
            </label>
            <textarea
              id={`report-note-${churchId}`}
              value={note}
              onChange={e => setNote(e.target.value)}
              maxLength={NOTE_MAX}
              rows={2}
              placeholder="e.g. Service moved to 11 AM in December"
            />
          </div>
          {/* Honeypot: hidden from people and screen readers. */}
          <div className="report-hp" aria-hidden="true">
            <label>Website<input tabIndex={-1} autoComplete="off" value={honeypot} onChange={e => setHoneypot(e.target.value)} /></label>
          </div>
          {error && <p className="submit-error" role="alert">{error}</p>}
          <button type="submit" className="submit-btn" disabled={sending}>
            {sending ? 'Sending…' : 'Send report'}
          </button>
        </form>
      )}
    </details>
  )
}
