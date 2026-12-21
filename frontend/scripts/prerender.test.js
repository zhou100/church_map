import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'

test('prerender does not bake build-time counts into the static HTML', async () => {
  const source = await readFile(new URL('./prerender.mjs', import.meta.url), 'utf8')
  // Live counts change between deploys (weekly analytics, daily crawling), so
  // both pages fetch them in the browser instead of carrying build-time values.
  assert.doesNotMatch(source, /\/api\/stats/)
  assert.doesNotMatch(source, /\/api\/coverage/)
  assert.doesNotMatch(source, /landingStats|statusStats|statusCoverage/)
  assert.match(source, /renderLanding\(Landing, exampleChurch\)/)
  assert.match(source, /renderStatus\(Status\)/)
})
