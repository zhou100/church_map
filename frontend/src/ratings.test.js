import assert from 'node:assert/strict'
import { test } from 'node:test'
import { dimensionSummary, formatValues, ratingSummary, visitorsLabel } from './ratings.js'

test('no ratings, no summary', () => {
  assert.equal(ratingSummary({ review_count: 0 }), null)
  assert.equal(ratingSummary(null), null)
})

test('under three visitors shows each rating, never an average', () => {
  assert.deepEqual(ratingSummary({ review_count: 1, avg_rating: null, few_ratings: [4] }),
    { kind: 'individual', values: [4], count: 1, label: 'Rated 4 by 1 visitor' })
  assert.equal(ratingSummary({ review_count: 2, few_ratings: [5, 3.5] }).label, 'Rated 5 and 3.5 by 2 visitors')
  // An older API that still sends an average for two visitors is not shown as one.
  assert.equal(ratingSummary({ review_count: 2, avg_rating: 4, few_ratings: null }).label, 'Rated by 2 visitors')
})

test('three or more visitors shows the average with its visitor count', () => {
  assert.deepEqual(ratingSummary({ review_count: 3, avg_rating: 4.3 }),
    { kind: 'average', average: 4.3, count: 3, label: '3 visitors' })
})

test('dimension rows count visitors per dimension', () => {
  const data = {
    dimensions: { community_warmth: 4, worship_energy: null },
    counts: { community_warmth: 3, worship_energy: 2, facilities: 0 },
    reviews: [{ worship_energy: 5 }, { worship_energy: 3 }, { community_warmth: 4 }],
  }
  assert.deepEqual(dimensionSummary('community_warmth', data), { kind: 'average', value: 4, count: 3 })
  assert.deepEqual(dimensionSummary('worship_energy', data), { kind: 'individual', values: [5, 3], count: 2 })
  assert.equal(dimensionSummary('facilities', data), null)
  assert.equal(dimensionSummary('facilities'), null)
})

test('individual dimension values use one answer per visitor from the API', () => {
  const data = {
    dimensions: { worship_energy: null },
    counts: { worship_energy: 1 },
    dimensionValues: { worship_energy: [4] },
    reviews: [{ worship_energy: 5 }, { worship_energy: 4 }],
  }
  assert.deepEqual(dimensionSummary('worship_energy', data),
    { kind: 'individual', values: [4], count: 1 })
})

test('labels', () => {
  assert.equal(visitorsLabel(1), '1 visitor')
  assert.equal(visitorsLabel(4), '4 visitors')
  assert.equal(formatValues([5, 3.5]), '5 · 3.5')
})
