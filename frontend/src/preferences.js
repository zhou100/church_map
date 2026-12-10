// What a visitor told us matters to them ("Make these fit you"). Kept in this
// browser only; nothing is sent anywhere. Plan:
// docs/plans/landing_fit_preferences_plan.md.
//
// Stored under one key for every city: language and kids don't change when
// someone looks at a different town.

export const PREFERENCES_KEY = 'churchmap_preferences'

// The `worship_style` buckets the extractor emits
// (backend/scrapers_v2/prompts/website_v3.py), with the chip label and the
// word used in a sentence ("hymn-led worship").
export const WORSHIP_STYLES = [
  { value: 'liturgical', label: 'Liturgical', phrase: 'liturgical' },
  { value: 'traditional-hymns', label: 'Hymns', phrase: 'hymn-led' },
  { value: 'blended', label: 'Blended', phrase: 'blended' },
  { value: 'contemporary', label: 'Contemporary', phrase: 'contemporary' },
  { value: 'charismatic', label: 'Charismatic', phrase: 'charismatic' },
]
const WORSHIP_VALUES = new Set(WORSHIP_STYLES.map(style => style.value))
const MAX_LANGUAGES = 10

// What a family can ask for under "Bringing kids" (issue #126). Replaces the
// age-band chips (preschool / children / youth) and Weekday childcare; older
// stored preferences still normalize to the nearest options below.
export const KIDS_OPTIONS = [
  { value: 'during_service', label: 'During the service', phrase: 'kids programs during the service' },
  { value: 'kids_ministry', label: 'Kids ministry', phrase: 'a kids ministry' },
  { value: 'youth_group', label: 'Youth group', phrase: 'a youth group' },
]
const KIDS_OPTION_VALUES = KIDS_OPTIONS.map(option => option.value)
const LEGACY_BAND_MAP = {
  preschool: ['during_service', 'kids_ministry'],
  children: ['kids_ministry'],
  youth: ['youth_group'],
}

export const NO_KIDS = Object.freeze([])
export const EMPTY_PREFERENCES = Object.freeze({ languages: [], worship: [], kids: NO_KIDS })

// Canonical list of selected kids options from any saved `kids` value:
//   - new array: ['during_service', 'kids_ministry', 'youth_group']
//   - previous object: { bands, weekday_care } mapped to nearest options
//   - original boolean: true means any of the three options
export function kidsNeed(kids) {
  if (kids === true) return [...KIDS_OPTION_VALUES]
  if (Array.isArray(kids)) return KIDS_OPTION_VALUES.filter(value => kids.includes(value))
  if (!kids || typeof kids !== 'object') return []
  const mapped = new Set()
  if (Array.isArray(kids.bands)) {
    for (const band of kids.bands) {
      for (const option of LEGACY_BAND_MAP[band] || []) mapped.add(option)
    }
  }
  if (kids.weekday_care === true) mapped.add('kids_ministry')
  return KIDS_OPTION_VALUES.filter(value => mapped.has(value))
}

function asksAboutKids(kids) {
  return kidsNeed(kids).length > 0
}

function uniqueBy(values, key) {
  const seen = new Set()
  return values.filter(value => {
    const k = key(value)
    if (seen.has(k)) return false
    seen.add(k)
    return true
  })
}

// Anything read back from storage passes through here, so an older build's
// shape or a hand-edited value can't reach the ranking.
export function normalizePreferences(raw) {
  if (!raw || typeof raw !== 'object') return { ...EMPTY_PREFERENCES }
  const languages = Array.isArray(raw.languages)
    ? uniqueBy(
      raw.languages
        .filter(language => typeof language === 'string')
        .map(language => language.trim())
        .filter(language => language && language.length <= 40),
      language => language.toLowerCase(),
    ).slice(0, MAX_LANGUAGES)
    : []
  const worship = Array.isArray(raw.worship)
    ? [...new Set(raw.worship.filter(style => WORSHIP_VALUES.has(style)))]
    : []
  return { languages, worship, kids: kidsNeed(raw.kids) }
}

export function hasPreferences(prefs) {
  return Boolean(prefs && (prefs.languages.length || prefs.worship.length || asksAboutKids(prefs.kids)))
}

// Storage can throw (private windows, blocked site data), and so can reading
// `localStorage` itself, which is why it is looked up inside the try and not
// as a default parameter. Then preferences last for this page view only, and
// nothing is said about it.
export function loadPreferences(storage) {
  try {
    const store = storage ?? globalThis.localStorage
    return normalizePreferences(JSON.parse(store.getItem(PREFERENCES_KEY)))
  } catch {
    return { ...EMPTY_PREFERENCES }
  }
}

export function savePreferences(prefs, storage) {
  try {
    const store = storage ?? globalThis.localStorage
    if (hasPreferences(prefs)) {
      store.setItem(PREFERENCES_KEY, JSON.stringify({ ...prefs, updated_at: new Date().toISOString() }))
    } else {
      store.removeItem(PREFERENCES_KEY)
    }
  } catch {
    // Kept in memory for this page view.
  }
}

export function worshipLabel(value) {
  return WORSHIP_STYLES.find(style => style.value === value)?.label ?? value
}

function worshipPhrase(value) {
  return WORSHIP_STYLES.find(style => style.value === value)?.phrase ?? value
}

export function kidsOptionLabel(value) {
  return KIDS_OPTIONS.find(option => option.value === value)?.label ?? value
}

// "Spanish · Contemporary · During the service · Youth group" for the summary row.
export function preferenceSummary(prefs) {
  const needs = kidsNeed(prefs.kids)
  const allKids = needs.length === KIDS_OPTION_VALUES.length
  return [
    ...prefs.languages,
    ...prefs.worship.map(worshipLabel),
    ...(allKids ? ['Kids'] : needs.map(kidsOptionLabel)),
  ].join(' · ')
}

function joinWith(items, joiner) {
  if (items.length <= 1) return items.join('')
  return `${items.slice(0, -1).join(', ')} ${joiner} ${items[items.length - 1]}`
}

// "Korean services or a kids program" / "Spanish services and contemporary
// worship", for sentences about what matched or didn't.
export function preferencePhrase(prefs, joiner = 'or') {
  const parts = []
  if (prefs.languages.length) parts.push(`${joinWith(prefs.languages, joiner)} services`)
  if (prefs.worship.length) {
    parts.push(`${joinWith(prefs.worship.map(worshipPhrase), joiner)} worship`)
  }
  const needs = kidsNeed(prefs.kids)
  if (needs.length === KIDS_OPTION_VALUES.length) parts.push('a kids program')
  else if (needs.length) {
    const phrases = needs.map(value => KIDS_OPTIONS.find(option => option.value === value).phrase)
    parts.push(joinWith(phrases, joiner))
  }
  return joinWith(parts, joiner)
}
