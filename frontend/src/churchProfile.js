import { KIDS_OPTIONS, hasPreferences, kidsNeed, kidsOptionLabel, preferencePhrase, worshipLabel } from './preferences.js'

export function hasWebsiteProfile(church) {
  const extracted = church.extracted_tags || {}
  return Boolean(
    church.website_summary ||
    Object.values(extracted).some(value => Array.isArray(value) ? value.length : value)
  )
}

// Churches we've actually read first, then the ones people have reviewed.
export function byProfileUsefulness(a, b) {
  const profileDifference = Number(hasWebsiteProfile(b)) - Number(hasWebsiteProfile(a))
  if (profileDifference) return profileDifference
  return (b.review_count ?? 0) - (a.review_count ?? 0)
}

// The directory's source lists (IRS, OSM) include every house of worship.
// They stay on the map, but they are not where we point someone looking for
// a church. Each entry matches the start of a word in `denomination`, so this
// covers every `out_of_scope` label in analytics/dbt/seeds/denomination_scope.csv
// (churchProfile.test.js checks that) plus labels the seed doesn't list yet.
// Entries must not hit an in-scope label: 'scientolog', never 'scientist',
// which would catch Christian Science.
const NOT_A_CHURCH = [
  'jewish', 'judaism', 'synagogue', 'kabbalah', 'islam', 'muslim', 'mosque',
  'ahmadi', 'hindu', 'krishna', 'vaishnav', 'buddhist', 'zen', 'sikh', 'jain',
  'baha', 'bahá', 'taoist', 'confucian', 'shinto', 'tenrikyo', 'zoroastrian',
  'pagan', 'wicca', 'shaman', 'voodoo', 'vodou', 'eckankar', 'falun gong',
  'scientolog', 'spiritualist', 'spiritist', 'spiritual science',
  'religious science', 'unitarian universalist', 'ethical', 'rastafari',
]
const NOT_A_CHURCH_PATTERN = new RegExp(`(^|[^a-z])(${NOT_A_CHURCH.join('|')})`)

// D-1 keeps Messianic Jewish congregations in scope; 'jewish' alone would not.
const MESSIANIC = /messianic|jews for jesus|hebrew christian/

// The label to show for a church's tradition. The directory's denomination
// (or a verified one) comes first; the extractor's reading of the church's own
// website is only a website claim, shown as such and never used by isChurch.
export function denominationLabel(church) {
  if (church?.denomination) return { text: church.denomination, fromWebsite: false }
  if (church?.extracted_denomination) return { text: church.extracted_denomination, fromWebsite: true }
  return null
}

// ── OpenStreetMap minimum profile (#133) ───────────────────────────────────
// The detail API names each field an OSM fill supplied (`osm_sources`), only
// while the field still holds what OSM gave. OSM data is ODbL, so wherever one
// of these fields is shown the profile credits OpenStreetMap contributors.
export const OSM_COPYRIGHT_URL = 'https://www.openstreetmap.org/copyright'

const OSM_FIELDS = [
  { field: 'street', label: 'street address', value: church => church.address },
  { field: 'service_times', label: 'service times', value: church => church.service_times },
  { field: 'opening_hours', label: 'building hours', value: church => church.opening_hours },
  { field: 'phone', label: 'phone', value: church => church.phone },
  { field: 'website', label: 'website', value: church => church.website },
  { field: 'denomination', label: 'denomination', value: church => church.denomination },
  { field: 'wheelchair', label: 'wheelchair access', value: church => church.wheelchair },
]

function joinLabels(labels) {
  if (labels.length <= 1) return labels.join('')
  return `${labels.slice(0, -1).join(', ')} and ${labels[labels.length - 1]}`
}

// Which shown fields came from OpenStreetMap, as one sentence and the element
// to link; null when none did.
export function osmAttribution(church) {
  const sources = church?.osm_sources
  if (!sources || typeof sources !== 'object') return null
  const shown = OSM_FIELDS.filter(({ field, value }) => sources[field] && hasValue(value(church)))
  if (!shown.length) return null
  const labels = shown.map(entry => entry.label)
  const text = joinLabels(labels)
  return {
    fields: shown.map(entry => entry.field),
    text: text.charAt(0).toUpperCase() + text.slice(1),
    elementUrl: sources[shown[0].field].osm_url || null,
  }
}

const WHEELCHAIR_LABELS = {
  yes: 'Wheelchair accessible',
  limited: 'Partly wheelchair accessible',
  no: 'Not wheelchair accessible',
}

export function wheelchairLabel(value) {
  return WHEELCHAIR_LABELS[value] ?? null
}

// What the church's denomination generally holds (#133): inference from the
// denomination, never the church's own statement, and never part of fit,
// ranking or filters. Null when the tradition is unknown or has no entry.
export function denominationDefaults(church) {
  const block = church?.denomination_defaults
  if (!block || !Array.isArray(block.traits)) return null
  const traits = block.traits.filter(t => t && hasValue(t.topic) && hasValue(t.typical))
  return traits.length ? { ...block, traits } : null
}

export function isChurch(church) {
  // The API sends the D-1 scope label when it is known: pending is shown until
  // ruled out (not yet eligible for published facts or visit-ready), while
  // out_of_scope, not_a_congregation and duplicate are hidden.
  if (church?.scope_status) {
    return !['out_of_scope', 'not_a_congregation', 'duplicate'].includes(church.scope_status)
  }
  const denomination = (church.denomination || '').toLowerCase()
  return MESSIANIC.test(denomination) || !NOT_A_CHURCH_PATTERN.test(denomination)
}

function hasValue(value) {
  return Array.isArray(value)
    ? value.length > 0
    : typeof value === 'string' ? value.trim() !== '' : Boolean(value)
}

// Anything a newcomer could read before a first visit: what people say, when
// to go, what the church says about itself, or a fact we verified. The
// non-verified fields are the ones that score above zero in
// STARTING_POINT_SCORE (backend/db/repository.py).
function hasSomethingToShow(church) {
  const extracted = church.extracted_tags || {}
  return (church.review_count ?? 0) > 0
    || hasValue(church.service_times)
    || hasValue(church.website_summary)
    || hasValue(church.kids_program)
    || hasValue(church.service_languages)
    || ['service_languages', 'worship_style', 'programs', 'theological_stance', 'statement_of_faith']
      .some(field => hasValue(extracted[field]))
}

export const CALL_FIRST_LABEL = 'Call or check the website before visiting'

export function isCallFirst(church) {
  return church?.readiness_status === 'call_first'
}

// Whether the landing page may recommend this church. Picks and the landing
// zero-match check both use it, so a match is never counted that the picks
// then drop. Call-first churches stay out of visit-ready recommendations.
export function isStartingPoint(church) {
  return isChurch(church) && !isCallFirst(church) && hasSomethingToShow(church)
}

// Picks for the landing page. `churches` must come from
// `sort=starting_point`, which ranks the whole city (best documented first,
// ties toward the middle of the city) before its row limit; this keeps that
// order and only drops what we shouldn't recommend.
export function pickStartingPoints(churches, count) {
  return churches.filter(isStartingPoint).slice(0, count)
}

// ── Fit to what a visitor asked for ("Make these fit you") ──────────────────
//
//   church row ─► languageSignals ─┐
//                 worship_style ───┤
//                 kids_programs ───┼─► fitSignals(church, prefs) ─► fitScore 0..4
//                 kids sources ────┘           │
//                                              └─► reason line "Spanish service · Kids program"
//   rows ─► rankForYou (stable, by fitScore) ─► pickStartingPoints / Search "For you"
//
// Matching only ever ranks. A church we know nothing about is unknown, not a
// "no", so no function here reports an absence.

const norm = value => value.trim().toLowerCase()

// The preferences that decide the primary For you order (#156). Worship is a
// later tie-break, so a worship-only list can still have a match on a later
// page: absence statements may only speak for the loaded rows.
export function hasPriorityPreferences(prefs) {
  return Boolean(prefs && (prefs.languages.length > 0 || kidsNeed(prefs.kids).length > 0))
}

// Languages a church holds services in, from each source the list API returns,
// first source wins: verified facts (migration 0006), the website extraction,
// excluding name-derived directory guesses. Every language question (fit, the
// Search language filter, card tags) asks this one function.
export function languageSignals(church) {
  const candidates = [
    ...(Array.isArray(church.service_languages) ? church.service_languages : [])
      .map(language => ({ language, source: 'verified' })),
    ...(Array.isArray(church.extracted_tags?.service_languages) ? church.extracted_tags.service_languages : [])
      .map(language => ({ language, source: 'website' })),
  ]
  const seen = new Set()
  return candidates.filter(({ language }) => {
    if (typeof language !== 'string' || !language.trim()) return false
    const key = norm(language)
    if (seen.has(key)) return false
    seen.add(key)
    return true
  }).map(({ language, source }) => ({ language: language.trim(), source }))
}

export function churchLanguages(church) {
  return languageSignals(church).map(signal => signal.language)
}

export function speaksLanguage(church, language) {
  const wanted = norm(language)
  return languageSignals(church).some(signal => norm(signal.language) === wanted)
}

const KIDS_PROGRAM = /\b(kids?|child|children'?s?|youth|nursery|sunday school|vbs|vacation bible school)\b/i

// Programs a church's archived pages state (migration 0007): type, age bands
// and name on list rows, plus the excerpt, page and fetch date on the detail.
export function kidsPrograms(church) {
  return (Array.isArray(church.kids_programs) ? church.kids_programs : [])
    .filter(program => program && typeof program === 'object' && Array.isArray(program.age_bands))
}

const youngAdultsOnly = program => program.age_bands.length > 0
  && program.age_bands.every(band => band === 'young_adult')

// Age-band labels for the detail page's ProgramsSection groups (migration 0007).
const PROGRAM_AGE_BANDS = [
  { value: 'preschool', label: 'Under 5', heading: 'Babies & preschool (0–5)' },
  { value: 'children', label: 'K–5th grade', heading: 'Children (K–5th grade)' },
  { value: 'youth', label: '6th–12th grade', heading: 'Youth (6th–12th grade)' },
]

// Matches backend/db/repository.py `_KIDS_OPTION_SQL` (issue #126).
export function programMatchesOption(program, option) {
  if (option === 'during_service') return program.program_type === 'during_service'
  if (option === 'kids_ministry') {
    return program.age_bands.includes('preschool')
      || program.age_bands.includes('children')
      || (program.age_bands.length === 0 && program.program_type !== 'during_service')
  }
  if (option === 'youth_group') return program.age_bands.includes('youth')
  return false
}

function programDisplayName(program) {
  return typeof program?.name_stated === 'string' && program.name_stated.trim()
    ? program.name_stated.trim()
    : null
}

function formatKidsOptionMatch(option, program) {
  const label = kidsOptionLabel(option)
  const name = programDisplayName(program)
  return name ? `${label}: ${name}` : label
}

// Older / coarser kids evidence used only when a church has no structured
// `church_programs` rows yet. Worth half a point; a matching program row is 1.
function vagueKidsSignal(church) {
  if (hasValue(church.kids_program)) return { label: 'Kids program', source: 'verified' }
  const programs = church.extracted_tags?.programs
  if (Array.isArray(programs) && programs.some(program => typeof program === 'string' && KIDS_PROGRAM.test(program))) {
    return { label: 'Kids program', source: 'website' }
  }
  // backend/utils.py compute_tags: three or more reviews, kids average above 4.
  if (Array.isArray(church.tags) && church.tags.includes('Kids programs')) {
    return { label: 'Kids program', source: 'community' }
  }
  return null
}

// Whether we have any kids/youth program evidence for this church. A
// young-adult-only row does not answer a "bringing kids" question.
export function hasKidsProgramData(church) {
  return kidsPrograms(church).some(program => !youngAdultsOnly(program))
    || Boolean(vagueKidsSignal(church))
}

// Shown on cards and profiles when a visitor asked about kids and we have no
// kids/youth program info yet: unknown is never shown as "no".
export function kidsProgramUnknownNote(church, prefs) {
  if (!kidsNeed(prefs?.kids).length) return ''
  if (hasKidsProgramData(church)) return ''
  return 'No program info yet'
}

function bandLabel(value) {
  return PROGRAM_AGE_BANDS.find(band => band.value === value)?.label ?? value
}

function kidsSignals(church, needs) {
  if (!needs.length) return []
  const programs = kidsPrograms(church)
  if (programs.length > 0) {
    const signals = []
    const used = new Set()
    for (const option of needs) {
      const matches = programs.filter(program => programMatchesOption(program, option))
      if (!matches.length) continue
      const match =
        matches.find(program => programDisplayName(program) && !used.has(program))
        || matches.find(program => programDisplayName(program))
        || matches.find(program => !used.has(program))
        || matches[0]
      used.add(match)
      signals.push({
        pref: 'kids',
        option,
        label: formatKidsOptionMatch(option, match),
        programName: programDisplayName(match),
        source: 'website',
        weight: 1,
      })
    }
    return signals
  }
  const vague = vagueKidsSignal(church)
  return vague ? [{ pref: 'kids', ...vague, weight: 0.5 }] : []
}

// What matched, each with where it came from and how much it counts: one
// entry per matched language, the best entry for each other question.
export function fitSignals(church, prefs) {
  if (!hasPreferences(prefs)) return []
  const signals = []
  for (const language of prefs.languages) {
    const match = languageSignals(church).find(signal => norm(signal.language) === norm(language))
    if (match) signals.push({ pref: 'language', label: `${language} service`, source: match.source, weight: 1 })
  }
  const style = church.extracted_tags?.worship_style
  if (typeof style === 'string' && prefs.worship.includes(style)) {
    signals.push({ pref: 'worship', label: `${worshipLabel(style)} worship`, source: 'website', weight: 1 })
  }
  return [...signals, ...kidsSignals(church, kidsNeed(prefs.kids))]
}

// One point per question this church answers yes to (language, worship, kids);
// half a point for older kids evidence when no structured `church_programs`
// rows exist yet. fit_sql in backend/db/repository.py counts the same, case
// for case (fitParityCases.json).
export function fitScore(church, prefs) {
  const best = new Map()
  for (const signal of fitSignals(church, prefs)) {
    best.set(signal.pref, Math.max(best.get(signal.pref) ?? 0, signal.weight))
  }
  return [...best.values()].reduce((sum, weight) => sum + weight, 0)
}

const FIT_SOURCES = { verified: 'checked source', website: 'from website', community: 'from reviews' }

export function fitReason(church, prefs) {
  return fitSignals(church, prefs).map(signal => `${signal.label} (${FIT_SOURCES[signal.source]})`).join(' · ')
}

export function kidsFitSummary(church, prefs) {
  return fitSignals(church, prefs)
    .filter(signal => signal.pref === 'kids')
    .map(signal => `${signal.label} (${FIT_SOURCES[signal.source]})`)
    .join(' · ')
}

const PROGRAM_TYPE_LABELS = {
  during_service: 'During services',
  weekday_care: 'Weekday childcare or school',
  other: 'Activities and groups',
}

export function programTypeLabel(type) {
  return PROGRAM_TYPE_LABELS[type] ?? null
}

// "During the service: Nursery · Kids ministry: Promiseland · Youth group: Ignite"
// for a result card: one stated program per family option. Young adults stay on
// the detail page.
export function programHighlights(church, max = 3) {
  const programs = kidsPrograms(church)
  const lines = []
  const used = new Set()
  for (const { value, label } of KIDS_OPTIONS) {
    const matches = programs.filter(p => programMatchesOption(p, value) && !used.has(p))
    const program = matches.find(p => programDisplayName(p)) || matches[0]
    if (program) {
      used.add(program)
      const what = programDisplayName(program)
        || (program.program_type === 'weekday_care' ? programTypeLabel(program.program_type) : null)
      lines.push(what ? `${label}: ${what}` : label)
    }
  }
  return lines.slice(0, max)
}

// The detail page's sections, youngest first. A program for several bands is
// listed once, under its youngest, with its other bands on it. Young adults
// are their own section, never folded into youth. Weekday care stays visible
// here under its age band (or "Ages not stated").
export function programGroups(church) {
  const order = [
    ...PROGRAM_AGE_BANDS.map(band => ({ key: band.value, heading: band.heading })),
    { key: 'unstated', heading: 'Ages not stated' },
    { key: 'young_adult', heading: 'Young adults' },
  ]
  const groups = new Map(order.map(group => [group.key, { ...group, programs: [] }]))
  for (const program of kidsPrograms(church)) {
    const key = youngAdultsOnly(program)
      ? 'young_adult'
      : PROGRAM_AGE_BANDS.find(band => program.age_bands.includes(band.value))?.value ?? 'unstated'
    groups.get(key).programs.push(program)
  }
  return [...groups.values()].filter(group => group.programs.length)
}

export function bandLabels(program) {
  return program.age_bands.map(band => band === 'young_adult' ? 'Young adults' : bandLabel(band))
}

// Explicit "similar distance" window (#155), matching SIMILAR_DISTANCE_MILES
// in backend/db/repository.py: within equal preference matches, a church with
// both a verified service time and a verified address outranks a closer
// listing missing either whenever it is within 1.0 mile of that listing.
export const SIMILAR_DISTANCE_MILES = 1

// The same order as the server's `for_you` (#155, #156): selected service
// language first, then the selected kids program, then proximity. Within equal
// preference matches, a church with both a verified service time and a verified
// address receives a continuous SIMILAR_DISTANCE_MILES (1.0 mi) distance
// advantage (no integer-mile boundary cliffs), and worship is a later
// tie-break, so neither can lift a church over a language or kids match. Equal
// keys keep the order they came in (the server already sorted them), so with no
// preferences the rows are returned untouched.
function rankKey(church, prefs) {
  const signals = fitSignals(church, prefs)
  const distance = Number.isFinite(church.distance_miles) ? church.distance_miles : Infinity
  const visit = church.visit_details ? 1 : 0
  return {
    language: signals.some(signal => signal.pref === 'language') ? 1 : 0,
    kids: signals
      .filter(signal => signal.pref === 'kids')
      .reduce((best, signal) => Math.max(best, signal.weight), 0),
    worship: signals.some(signal => signal.pref === 'worship') ? 1 : 0,
    distance,
    effectiveDistance: Number.isFinite(distance)
      ? distance - (visit ? SIMILAR_DISTANCE_MILES : 0)
      : Infinity,
    visit,
  }
}

function compareRankKeys(a, b) {
  if (a.language !== b.language) return b.language - a.language
  if (a.kids !== b.kids) return b.kids - a.kids
  if (a.effectiveDistance !== b.effectiveDistance) {
    if (a.effectiveDistance === Infinity) return 1
    if (b.effectiveDistance === Infinity) return -1
    return a.effectiveDistance - b.effectiveDistance
  }
  if (a.visit !== b.visit) return b.visit - a.visit
  if (a.worship !== b.worship) return b.worship - a.worship
  if (a.distance !== b.distance) {
    if (a.distance === Infinity) return 1
    if (b.distance === Infinity) return -1
    return a.distance - b.distance
  }
  return 0
}

export function rankForYou(churches, prefs) {
  if (!hasPreferences(prefs)) return churches
  return churches
    .map((church, index) => ({ church, index, key: rankKey(church, prefs) }))
    .sort((a, b) => compareRankKeys(a.key, b.key) || a.index - b.index)
    .map(entry => entry.church)
}

// When nothing in the loaded rows matches, say what we don't know instead of
// implying the city has no such church (TODOS F4). The count is only exact
// when the whole city fit under the row limit. `ranked` means the rows are
// the top of a server ranking of the whole scope by the same evidence
// (sort=for_you), so a later row can't match either, as long as no row on
// the page matched at all: the server also ranks rows `eligible` drops, and
// a match among those can sit above a real church's on a later page. Search's nearest-first
// pages (`nearestFirst`) can still hold a documented match on a page not
// loaded yet, so until the last page the sentence speaks only of these.
// Otherwise a full page only speaks for the loaded rows. `eligible` is which
// rows the page can show: every church on Search, only `isStartingPoint` on
// Landing.
export function zeroMatchSentence(churches, prefs, { city, limit, eligible = isChurch, ranked = false, nearestFirst = false }) {
  if (!hasPreferences(prefs)) return null
  if (churches.some(church => eligible(church) && fitScore(church, prefs) > 0)) return null
  const phrase = preferencePhrase(prefs, 'or')
  const exact = churches.length < limit
  const known = churches.filter(church => isChurch(church) && hasFitDetails(church)).length
  if (!exact && nearestFirst) {
    const subject = known === 0
      ? `We don't have details on the ${churches.length} churches nearest the middle of ${city}, so we can't tell yet which have`
      : `None of the ${churches.length} churches nearest the middle of ${city} mention`
    return `${subject} ${phrase}. Load more to check churches farther out.`
  }
  const rankedSpeaksForScope = ranked && !churches.some(church => fitScore(church, prefs) > 0)
  if (!exact && !rankedSpeaksForScope) {
    return `No loaded results mention ${phrase} yet. More churches in ${city} may match.`
  }
  if (exact && known === 0) {
    return `We don't have details on any church in ${city} yet, so we can't tell which have ${phrase}. These are still good places to start.`
  }
  const subject = !exact
    ? `None of the churches we have details on in ${city} mention`
    : known === 1
      ? `The one church we have details on in ${city} doesn't mention`
      : `None of the ${known} churches we have details on in ${city} mention`
  return `${subject} ${phrase} yet — most haven't told us. These are still good places to start.`
}

// Anything a fit answer could come from: a read website, or a verified fact.
function hasFitDetails(church) {
  return hasWebsiteProfile(church)
    || languageSignals(church).some(signal => signal.source === 'verified')
    || hasValue(church.kids_program)
    || kidsPrograms(church).length > 0
}

const CHIP_BASE = ['English', 'Spanish']
const MAX_LANGUAGE_CHIPS = 6

// English and Spanish, then this city's most common other languages, and
// always whatever the visitor already picked.
export function cityLanguageChips(churches, selected = []) {
  const counts = new Map()
  for (const church of churches) {
    for (const language of churchLanguages(church)) {
      const key = norm(language)
      const entry = counts.get(key) || { label: language, count: 0 }
      entry.count += 1
      counts.set(key, entry)
    }
  }
  const base = new Set(CHIP_BASE.map(norm))
  const others = [...counts.entries()]
    .filter(([key]) => !base.has(key))
    .sort((a, b) => b[1].count - a[1].count || a[1].label.localeCompare(b[1].label))
    .map(([, entry]) => entry.label)
  const chips = [...CHIP_BASE, ...others].slice(0, MAX_LANGUAGE_CHIPS)
  for (const language of selected) {
    if (!chips.some(chip => norm(chip) === norm(language))) chips.push(language)
  }
  return chips
}

// "Verified · source · date" for a church whose facts passed the publish gate
// (scripts/publish_verified.py stamps verified_at with the source check's
// time). The source types come from church_fact_sources. A Facebook Page is
// named as such (decision D-3): it is the church's own Page with a recent
// post, not a page our website re-check read.
const VERIFIED_SOURCES = [
  ['own_site', 'church website'],
  ['denomination', 'denomination'],
  ['fb_page', 'Facebook Page'],
]

const VERIFIED_DATE = new Intl.DateTimeFormat('en-US', {
  month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC',
})

export function verifiedBadge(church) {
  if (isCallFirst(church)) return null
  if (typeof church?.verified_at !== 'string') return null
  const checked = new Date(church.verified_at)
  if (Number.isNaN(checked.getTime())) return null
  const types = Array.isArray(church.verified_source_types) ? church.verified_source_types : []
  const sources = VERIFIED_SOURCES.filter(([type]) => types.includes(type)).map(([, label]) => label)
  const date = VERIFIED_DATE.format(checked)
  return {
    sources,
    date,
    text: ['Verified', sources.join(' + '), date].filter(Boolean).join(' · '),
    title: 'Facts on this profile passed our publishing checks'
      + (sources.length ? `; stated on the ${sources.join(' and ')}` : '')
      + `; checked ${date}.`,
  }
}
