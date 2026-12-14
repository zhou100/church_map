import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  CHECKIN_KEY_PREFIX,
  answersPayload,
  lastAnsweredText,
  listedQuestions,
  recentCheckin,
  rememberCheckin,
  tallyText,
} from './visitCheckin.js'

function memoryStorage(initial = {}) {
  const data = { ...initial }
  return {
    data,
    getItem: key => (key in data ? data[key] : null),
    setItem: (key, value) => { data[key] = String(value) },
  }
}

test('asks only about listed facts, in a fixed order', () => {
  const facts = {
    language: { listed: 'Mandarin', yes: 0, no: 0 },
    service_time: { listed: 'Sun 10 AM', yes: 0, no: 0 },
  }
  assert.deepEqual(listedQuestions(facts).map(q => q.fact), ['service_time', 'language'])
  assert.deepEqual(listedQuestions(null), [])
  assert.deepEqual(listedQuestions({}), [])
})

test('the address question is a visitor confirmation, not a verified worship location', () => {
  const [q] = listedQuestions({ address: { listed: '1 Main St' } })
  assert.equal(q.question, 'Did they meet at this address?')
  assert.doesNotMatch(q.question, /verified|worship location/i)
})

test('tallies count visitors and keep no-answers honest', () => {
  assert.equal(tallyText({ yes: 0, no: 0 }), 'No visitor answers yet')
  assert.equal(tallyText(undefined), 'No visitor answers yet')
  assert.equal(tallyText({ yes: 1, no: 0 }), '1 visitor said yes')
  assert.equal(tallyText({ yes: 3, no: 1 }), '3 visitors said yes · 1 visitor said no')
  assert.equal(tallyText({ yes: 0, no: 2 }), '2 visitors said no')
})

test('last answered date is optional', () => {
  assert.equal(lastAnsweredText({ last_answered_at: null }), null)
  assert.equal(lastAnsweredText({ last_answered_at: 'nope' }), null)
  assert.match(lastAnsweredText({ last_answered_at: '2026-12-10T15:00:00Z' }, 'en-US'), /^last Dec 1[01], 2026$/)
})

test('payload keeps only yes/no answers', () => {
  assert.deepEqual(answersPayload({ service_time: 'yes', address: null, language: 'no', kids_program: 'x' }),
    { service_time: 'yes', language: 'no' })
  assert.deepEqual(answersPayload(undefined), {})
})

test('remembers a check-in on this device for 30 days', () => {
  const store = memoryStorage()
  assert.equal(recentCheckin(7, 1000, store), false)
  rememberCheckin(7, 1000, store)
  assert.equal(store.data[CHECKIN_KEY_PREFIX + 7], '1000')
  assert.equal(recentCheckin(7, 1000 + 29 * 864e5, store), true)
  assert.equal(recentCheckin(7, 1000 + 31 * 864e5, store), false)
  assert.equal(recentCheckin(8, 1000, store), false)
  const broken = { getItem() { throw new Error('SecurityError') }, setItem() { throw new Error('x') } }
  assert.equal(recentCheckin(7, 1000, broken), false)
  rememberCheckin(7, 1000, broken)
})
