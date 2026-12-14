import assert from 'node:assert/strict'
import { test } from 'node:test'
import { NOTE_MAX, REPORT_FIELDS, REPORT_REASONS, reportPayload } from './reportWrongInfo.js'

test('choices match the API and migration 0013', () => {
  assert.deepEqual(REPORT_FIELDS.map(f => f.value), ['service_time', 'address', 'phone', 'website',
    'kids_program', 'language', 'denomination', 'listing', 'other'])
  assert.deepEqual(REPORT_REASONS.map(r => r.value),
    ['wrong', 'out_of_date', 'closed_or_moved', 'not_a_church', 'duplicate', 'other'])
})

test('payload needs a field and a reason, trims the note and drops it when blank', () => {
  assert.equal(reportPayload({}).ok, false)
  assert.equal(reportPayload({ field: 'address' }).error, 'Choose a reason.')
  assert.deepEqual(reportPayload({ field: 'address', reason: 'wrong', note: '  ' }),
    { ok: true, payload: { field: 'address', reason: 'wrong' } })
  assert.deepEqual(reportPayload({ field: 'service_time', reason: 'out_of_date', note: ' 11 AM now ' }).payload,
    { field: 'service_time', reason: 'out_of_date', note: '11 AM now' })
})

test('other/other needs a note, and notes are capped', () => {
  assert.equal(reportPayload({ field: 'other', reason: 'other' }).ok, false)
  assert.equal(reportPayload({ field: 'other', reason: 'other', note: 'Parking lot entrance' }).ok, true)
  assert.equal(reportPayload({ field: 'phone', reason: 'wrong', note: 'x'.repeat(NOTE_MAX + 1) }).ok, false)
})
