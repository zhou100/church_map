import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  OSM_COPYRIGHT_URL,
  denominationDefaults,
  fitScore,
  isStartingPoint,
  osmAttribution,
  wheelchairLabel,
} from './churchProfile.js'

const OSM = { osm_type: 'way', osm_id: 42, osm_url: 'https://www.openstreetmap.org/way/42' }

test('osmAttribution names only the shown fields OSM supplied, in a fixed order', () => {
  const church = {
    address: '12 Elm St',
    phone: '555-010-0000',
    service_times: 'Sun 10am',
    osm_sources: { phone: OSM, street: OSM, website: OSM },
  }
  // website came from OSM but is not shown (empty), so it is not credited.
  assert.deepEqual(osmAttribution(church), {
    fields: ['street', 'phone'],
    text: 'Street address and phone',
    elementUrl: 'https://www.openstreetmap.org/way/42',
  })
})

test('osmAttribution is null without OSM fields, so nothing is credited', () => {
  assert.equal(osmAttribution({ phone: '555' }), null)
  assert.equal(osmAttribution({ phone: '555', osm_sources: {} }), null)
  assert.equal(osmAttribution({ osm_sources: { phone: OSM } }), null)
})

test('three or more OSM fields read as one list', () => {
  const church = {
    service_times: 'Sun 9am', opening_hours: 'Mo-Fr 09:00-17:00', wheelchair: 'yes',
    osm_sources: { service_times: OSM, opening_hours: OSM, wheelchair: OSM },
  }
  assert.equal(osmAttribution(church).text, 'Service times, building hours and wheelchair access')
  assert.equal(OSM_COPYRIGHT_URL, 'https://www.openstreetmap.org/copyright')
})

test('wheelchairLabel maps OSM values and leaves anything else unknown', () => {
  assert.equal(wheelchairLabel('yes'), 'Wheelchair accessible')
  assert.equal(wheelchairLabel('limited'), 'Partly wheelchair accessible')
  assert.equal(wheelchairLabel('no'), 'Not wheelchair accessible')
  assert.equal(wheelchairLabel('maybe'), null)
  assert.equal(wheelchairLabel(null), null)
})

test('denominationDefaults keeps complete traits and is null when unknown', () => {
  const block = {
    family: 'baptist', label: 'Baptist', from_denomination: 'Baptist', basis: 'Inferred from denomination',
    traits: [{ topic: 'Baptism', typical: "Believer's baptism" }, { topic: '', typical: 'x' }],
  }
  assert.deepEqual(denominationDefaults({ denomination_defaults: block }).traits,
    [{ topic: 'Baptism', typical: "Believer's baptism" }])
  assert.equal(denominationDefaults({}), null)
  assert.equal(denominationDefaults({ denomination_defaults: { traits: [] } }), null)
})

test('denomination defaults never count as fit or starting-point evidence', () => {
  const church = {
    denomination: 'Baptist',
    denomination_defaults: { label: 'Baptist', traits: [{ topic: 'Worship', typical: 'Contemporary' }] },
    opening_hours: 'Mo-Fr 09:00-17:00',
    wheelchair: 'yes',
  }
  const prefs = { languages: ['Spanish'], worship: ['contemporary'], kids: ['kids_ministry'] }
  assert.equal(fitScore(church, prefs), 0)
  assert.equal(isStartingPoint(church), false)
})
