import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  EMPTY_PREFERENCES,
  PREFERENCES_KEY,
  hasPreferences,
  loadPreferences,
  normalizePreferences,
  preferencePhrase,
  preferenceSummary,
  savePreferences,
} from './preferences.js'

function memoryStorage(initial = {}) {
  const data = { ...initial }
  return {
    data,
    getItem: key => (key in data ? data[key] : null),
    setItem: (key, value) => { data[key] = String(value) },
    removeItem: key => { delete data[key] },
  }
}

const throwingStorage = {
  getItem() { throw new Error('SecurityError') },
  setItem() { throw new Error('QuotaExceededError') },
  removeItem() { throw new Error('SecurityError') },
}

test('nothing stored means no preferences', () => {
  assert.deepEqual(loadPreferences(memoryStorage()), EMPTY_PREFERENCES)
})

test('corrupted JSON from an older build falls back to no preferences', () => {
  assert.deepEqual(loadPreferences(memoryStorage({ [PREFERENCES_KEY]: '{not json' })), EMPTY_PREFERENCES)
})

test('blocked storage never throws, on read or on write', () => {
  assert.deepEqual(loadPreferences(throwingStorage), EMPTY_PREFERENCES)
  assert.doesNotThrow(() => savePreferences({ languages: ['Spanish'], worship: [], kids: true }, throwingStorage))
  assert.doesNotThrow(() => savePreferences(EMPTY_PREFERENCES, throwingStorage))
})

// Some browsers throw on the `localStorage` property itself when site data is
// blocked. Search calls loadPreferences() before every search, name searches
// included, so this must not throw either.
test('a throwing localStorage getter never throws, on read or on write', () => {
  const original = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    get() { throw new Error('SecurityError') },
  })
  try {
    assert.deepEqual(loadPreferences(), EMPTY_PREFERENCES)
    assert.doesNotThrow(() => savePreferences({ languages: ['Spanish'], worship: [], kids: true }))
    assert.doesNotThrow(() => savePreferences(EMPTY_PREFERENCES))
  } finally {
    if (original) Object.defineProperty(globalThis, 'localStorage', original)
    else delete globalThis.localStorage
  }
})

test('save then load round-trips, and clearing removes the key', () => {
  const storage = memoryStorage()
  const prefs = { languages: ['Spanish'], worship: ['contemporary'], kids: ['during_service', 'kids_ministry'] }
  savePreferences(prefs, storage)
  assert.deepEqual(loadPreferences(storage), prefs)
  assert.ok(JSON.parse(storage.data[PREFERENCES_KEY]).updated_at)

  savePreferences(EMPTY_PREFERENCES, storage)
  assert.equal(PREFERENCES_KEY in storage.data, false)
})

test('normalize drops unknown keys, unknown worship values and bad languages', () => {
  assert.deepEqual(normalizePreferences({
    languages: ['Spanish', ' spanish ', '', 42, 'x'.repeat(41), 'Korean'],
    worship: ['contemporary', 'rave', 'contemporary'],
    kids: 'yes',
    stance: 'progressive',
  }), { languages: ['Spanish', 'Korean'], worship: ['contemporary'], kids: [] })
  assert.deepEqual(normalizePreferences({
    kids: ['youth_group', 'weekday_care', 'during_service', 'youth_group', 'unknown'],
  }).kids, ['during_service', 'youth_group'])
  assert.deepEqual(normalizePreferences(null), EMPTY_PREFERENCES)
  assert.deepEqual(normalizePreferences('Spanish'), EMPTY_PREFERENCES)
})

test('old stored kids preferences (bands / weekday_care / kids: true) map to nearest new options', () => {
  const storage = memoryStorage()
  storage.setItem(PREFERENCES_KEY, JSON.stringify({ languages: [], worship: [], kids: true }))
  assert.deepEqual(loadPreferences(storage).kids, ['during_service', 'kids_ministry', 'youth_group'])

  assert.deepEqual(normalizePreferences({ kids: { bands: ['preschool'], weekday_care: false } }).kids,
    ['during_service', 'kids_ministry'])
  assert.deepEqual(normalizePreferences({ kids: { bands: ['children'], weekday_care: false } }).kids,
    ['kids_ministry'])
  assert.deepEqual(normalizePreferences({ kids: { bands: ['youth'], weekday_care: false } }).kids,
    ['youth_group'])
  assert.deepEqual(normalizePreferences({ kids: { bands: ['preschool', 'children', 'youth'], weekday_care: false } }).kids,
    ['during_service', 'kids_ministry', 'youth_group'])
  assert.deepEqual(normalizePreferences({ kids: { bands: [], weekday_care: true } }).kids,
    ['kids_ministry'])
  assert.deepEqual(normalizePreferences({ kids: { bands: ['youth'], weekday_care: true } }).kids,
    ['kids_ministry', 'youth_group'])
  assert.deepEqual(normalizePreferences({ kids: { bands: ['youth', 'young_adult', 'teens', 'preschool', 'youth'], weekday_care: 'yes' } }).kids,
    ['during_service', 'kids_ministry', 'youth_group'])
  assert.deepEqual(normalizePreferences({ kids: { bands: ['young_adult', 'teens'], weekday_care: 'yes' } }).kids, [])
})

test('normalize caps the language list', () => {
  const languages = Array.from({ length: 15 }, (_, i) => `Language ${i}`)
  assert.equal(normalizePreferences({ languages }).languages.length, 10)
})

test('hasPreferences is false only when every group is empty', () => {
  assert.equal(hasPreferences(EMPTY_PREFERENCES), false)
  assert.equal(hasPreferences({ languages: [], worship: [], kids: true }), true)
  assert.equal(hasPreferences({ languages: ['Tagalog'], worship: [], kids: false }), true)
  assert.equal(hasPreferences({ languages: [], worship: [], kids: [] }), false)
  assert.equal(hasPreferences({ languages: [], worship: [], kids: ['during_service'] }), true)
  assert.equal(hasPreferences({ languages: [], worship: [], kids: { bands: [], weekday_care: false } }), false)
  assert.equal(hasPreferences({ languages: [], worship: [], kids: { bands: [], weekday_care: true } }), true)
  assert.equal(hasPreferences({ languages: [], worship: [], kids: { bands: ['youth'], weekday_care: false } }), true)
  assert.equal(hasPreferences(null), false)
})

test('summary and phrases read like a person wrote them', () => {
  const prefs = { languages: ['Korean', 'Mandarin'], worship: ['traditional-hymns'], kids: true }
  assert.equal(preferenceSummary(prefs), 'Korean · Mandarin · Hymns · Kids')
  assert.equal(preferencePhrase(prefs, 'or'), 'Korean or Mandarin services, hymn-led worship or a kids program')
  assert.equal(preferencePhrase({ languages: ['Spanish'], worship: [], kids: true }, 'and'), 'Spanish services and a kids program')
  assert.equal(preferencePhrase({ languages: [], worship: [], kids: true }), 'a kids program')
  const family = { languages: [], worship: [], kids: ['during_service', 'youth_group'] }
  assert.equal(preferenceSummary(family), 'During the service · Youth group')
  assert.equal(preferencePhrase(family, 'or'), 'kids programs during the service or a youth group')
  assert.equal(preferencePhrase({ languages: [], worship: [], kids: ['kids_ministry'] }, 'and'), 'a kids ministry')
})
