// Wrong-info report (#160): the choices the API accepts and a payload check
// that matches it, so the form explains a problem before sending.

export const REPORT_FIELDS = [
  { value: 'service_time', label: 'Service time' },
  { value: 'address', label: 'Address' },
  { value: 'phone', label: 'Phone' },
  { value: 'website', label: 'Website' },
  { value: 'kids_program', label: 'Kids program' },
  { value: 'language', label: 'Service language' },
  { value: 'denomination', label: 'Denomination' },
  { value: 'listing', label: 'The whole listing' },
  { value: 'other', label: 'Something else' },
]

export const REPORT_REASONS = [
  { value: 'wrong', label: 'It is wrong' },
  { value: 'out_of_date', label: 'It is out of date' },
  { value: 'closed_or_moved', label: 'The church closed or moved' },
  { value: 'not_a_church', label: 'This is not a church' },
  { value: 'duplicate', label: 'This listing is a duplicate' },
  { value: 'other', label: 'Other' },
]

export const NOTE_MAX = 280

// { ok: true, payload } or { ok: false, error }.
export function reportPayload({ field, reason, note } = {}) {
  if (!REPORT_FIELDS.some(f => f.value === field)) return { ok: false, error: 'Choose what is wrong.' }
  if (!REPORT_REASONS.some(r => r.value === reason)) return { ok: false, error: 'Choose a reason.' }
  const trimmed = (note || '').trim()
  if (trimmed.length > NOTE_MAX) return { ok: false, error: `Keep the note under ${NOTE_MAX} characters.` }
  if (field === 'other' && reason === 'other' && !trimmed) {
    return { ok: false, error: 'Tell us briefly what is wrong.' }
  }
  return { ok: true, payload: { field, reason, ...(trimmed ? { note: trimmed } : {}) } }
}
