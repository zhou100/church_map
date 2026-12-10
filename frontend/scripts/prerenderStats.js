// /api/stats is a heavier aggregate than the profile endpoints and can fail
// or time out on its own. The landing and /status renderers already handle
// missing stats, so an outage there degrades those two pages to their
// no-numbers copy instead of failing the whole deploy.
export async function loadStatsOrNull(fetchJson, warn = console.warn) {
  try {
    return await fetchJson('/api/stats')
  } catch (error) {
    warn(
      `/api/stats unavailable (${error?.message ?? error}); `
      + 'prerendering / and /status without coverage counts.',
    )
    return null
  }
}
