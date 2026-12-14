// After-visit check-in (#160 part 1): the questions, the visitor tallies and
// the "already checked in here" marker. Visitor answers are their own evidence
// class: they never read as verified facts or as ratings.

export const CHECKIN_QUESTIONS = [
  { fact: 'service_time', question: 'Was the service at this time?' },
  // A visitor confirmation only: the listed address may be an office, and
  // nothing here says it is a verified place of worship.
  { fact: 'address', question: 'Did they meet at this address?' },
  { fact: 'kids_program', question: 'Was there a kids program?' },
  { fact: 'language', question: 'Was the service in this language?' },
]

export const CHECKIN_KEY_PREFIX = 'churchmap.checkin.'
const CHECKIN_TTL_MS = 30 * 24 * 60 * 60 * 1000

// Only facts the profile lists, in question order.
export function listedQuestions(facts) {
  if (!facts) return []
  return CHECKIN_QUESTIONS.filter(q => facts[q.fact]?.listed)
}

function visitors(n) {
  return `${n} ${n === 1 ? 'visitor' : 'visitors'}`
}

export function tallyText(fact) {
  const yes = fact?.yes || 0
  const no = fact?.no || 0
  if (!yes && !no) return 'No visitor answers yet'
  const parts = []
  if (yes) parts.push(`${visitors(yes)} said yes`)
  if (no) parts.push(`${visitors(no)} said no`)
  return parts.join(' · ')
}

export function lastAnsweredText(fact, locale) {
  if (!fact?.last_answered_at) return null
  const date = new Date(fact.last_answered_at)
  if (Number.isNaN(date.getTime())) return null
  return `last ${date.toLocaleDateString(locale, { month: 'short', day: 'numeric', year: 'numeric' })}`
}

// { service_time: 'yes', ... } with unanswered facts left out.
export function answersPayload(answers) {
  return Object.fromEntries(
    Object.entries(answers || {}).filter(([, v]) => v === 'yes' || v === 'no'),
  )
}

function storage() {
  try { return typeof window !== 'undefined' ? window.localStorage : null } catch { return null }
}

export function recentCheckin(churchId, now = Date.now(), store = storage()) {
  try {
    const at = Number(store?.getItem(CHECKIN_KEY_PREFIX + churchId))
    return Number.isFinite(at) && at > 0 && now - at < CHECKIN_TTL_MS
  } catch {
    return false
  }
}

export function rememberCheckin(churchId, now = Date.now(), store = storage()) {
  try { store?.setItem(CHECKIN_KEY_PREFIX + churchId, String(now)) } catch { /* private mode */ }
}
