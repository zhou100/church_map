import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import { loadCoverageOrNull, loadStatsOrNull } from './prerenderStats.js'

test('a failing /api/stats fetch yields null and a warning instead of throwing', async () => {
  const warnings = []
  const stats = await loadStatsOrNull(
    async path => {
      assert.equal(path, '/api/stats')
      throw new Error('/api/stats returned 500')
    },
    message => warnings.push(message),
  )
  assert.equal(stats, null)
  assert.equal(warnings.length, 1)
  assert.match(warnings[0], /\/api\/stats returned 500/)
})

test('a successful /api/stats fetch is passed through', async () => {
  const payload = { churches: { total: 1, with_summary: 0 } }
  assert.equal(await loadStatsOrNull(async () => payload, () => {}), payload)
})

test('prerender loads stats only through the non-fatal loader', async () => {
  // The build used to fetch /api/stats inside Promise.all with fetchJson,
  // so a stats outage alone failed every deploy.
  const source = await readFile(new URL('./prerender.mjs', import.meta.url), 'utf8')
  assert.match(source, /loadStatsOrNull\(fetchJson\)/)
  assert.doesNotMatch(source, /fetchJson\(\s*['"`]\/api\/stats/)
})

test('a missing /api/coverage (404, no accepted run) yields null instead of failing the build', async () => {
  const warnings = []
  const coverage = await loadCoverageOrNull(
    async path => {
      assert.equal(path, '/api/coverage')
      const error = new Error('/api/coverage returned 404')
      error.status = 404
      throw error
    },
    message => warnings.push(message),
  )
  assert.equal(coverage, null)
  assert.match(warnings[0], /404/)
  const payload = { schema: 'public_numbers_v1' }
  assert.equal(await loadCoverageOrNull(async () => payload, () => {}), payload)
})

test('prerender loads coverage only through the non-fatal loader', async () => {
  const source = await readFile(new URL('./prerender.mjs', import.meta.url), 'utf8')
  assert.match(source, /loadCoverageOrNull\(fetchJson\)/)
  assert.doesNotMatch(source, /fetchJson\(\s*['"`]\/api\/coverage/)
})
