// Signed-in visitor ratings (#160 part 2). Every score says how many visitors
// it comes from; under three visitors the API sends each rating instead of an
// average (few_ratings), and the page shows them that way.

export const MIN_VISITORS_FOR_AVERAGE = 3

export function visitorsLabel(count) {
  return `${count} ${count === 1 ? 'visitor' : 'visitors'}`
}

function formatScore(value) {
  return Number.isInteger(value) ? String(value) : value.toFixed(1)
}

function joinAnd(items) {
  if (items.length <= 1) return items.join('')
  return `${items.slice(0, -1).join(', ')} and ${items[items.length - 1]}`
}

// null (no ratings), { kind: 'average', average, count, label } or
// { kind: 'individual', values, count, label }.
export function ratingSummary(church) {
  const count = church?.review_count || 0
  if (!count) return null
  if (count >= MIN_VISITORS_FOR_AVERAGE && church.avg_rating != null) {
    return { kind: 'average', average: church.avg_rating, count, label: visitorsLabel(count) }
  }
  const values = (Array.isArray(church.few_ratings) ? church.few_ratings : [])
    .filter(v => typeof v === 'number')
  const label = values.length
    ? `Rated ${joinAnd(values.map(formatScore))} by ${visitorsLabel(count)}`
    : `Rated by ${visitorsLabel(count)}`
  return { kind: 'individual', values, count, label }
}

// One dimension row: { kind: 'average', value, count } when three visitors
// rated it, { kind: 'individual', values, count } below that, or null.
// `dimensionValues` carries one newest-non-null value per visitor from the
// API; fall back to the review list for older responses.
export function dimensionSummary(key, { dimensions, counts, dimensionValues, reviews } = {}) {
  const count = counts?.[key] || 0
  if (!count) return null
  const average = dimensions?.[key]
  if (count >= MIN_VISITORS_FOR_AVERAGE && average != null) {
    return { kind: 'average', value: average, count }
  }
  const values = Array.isArray(dimensionValues?.[key])
    ? dimensionValues[key].filter(v => typeof v === 'number')
    : (reviews || []).map(r => r?.[key]).filter(v => typeof v === 'number')
  return { kind: 'individual', values, count }
}

export function formatValues(values) {
  return values.map(formatScore).join(' · ')
}
