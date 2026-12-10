// Directory numbers a visitor reads on the landing and status pages.
// `churches.visible` excludes places the scope decision hides from every
// search, so "churches we know about" never counts one nobody can find. The
// whole-table fields are kept only for an API that predates `visible`
// (a frontend deployed before the backend).
export function directoryCounts(churches) {
  const source = churches?.visible ?? churches ?? {}
  return {
    total: source.total ?? 0,
    withWebsite: source.with_website ?? 0,
    withWebsitePct: source.with_website_pct ?? 0,
    withSummary: source.with_summary ?? 0,
  }
}

function countOrNull(value) {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : null
}

// Per-field validated counts for /status. A field the API did not send (or
// sent malformed) is null, which the page shows as unknown, never as 0.
export function statusCounts(stats) {
  const source = stats?.churches?.visible ?? stats?.churches
  if (!source || typeof source !== 'object') {
    return { total: null, withWebsite: null, withWebsitePct: null, withSummary: null }
  }
  return {
    total: countOrNull(source.total),
    withWebsite: countOrNull(source.with_website),
    withWebsitePct: countOrNull(source.with_website_pct),
    withSummary: countOrNull(source.with_summary),
  }
}

export function extractCoverage(stats) {
  const counts = statusCounts(stats)
  if (!counts.total || counts.withSummary === null) return null
  return directoryCounts(stats.churches)
}

// true/false only when the API said so; null means unknown.
export function pipelineHealth(crawl) {
  return typeof crawl?.pipeline_ok === 'boolean' ? crawl.pipeline_ok : null
}

export function formatCount(value) {
  return Number(value).toLocaleString('en-US')
}

const UTC_TIMESTAMP_FORMAT = new Intl.DateTimeFormat('en-US', {
  month: 'short',
  day: 'numeric',
  year: 'numeric',
  hour: 'numeric',
  minute: '2-digit',
  timeZone: 'UTC',
  timeZoneName: 'short',
})

export function formatUtcTimestamp(iso) {
  if (!iso) return null
  const parsed = new Date(iso)
  if (Number.isNaN(parsed.getTime())) return null
  return UTC_TIMESTAMP_FORMAT.format(parsed)
}

export function buildStatusSeo(stats) {
  const coverage = extractCoverage(stats)
  if (!coverage) {
    return {
      title: 'Coverage & Status',
      description: 'Live ChurchMap website-reading coverage and crawl pipeline status.',
    }
  }
  return {
    title: 'Coverage & Status',
    description:
      `${formatCount(coverage.withSummary)} church websites summarized out of `
      + `${formatCount(coverage.total)} churches in ChurchMap `
      + `(${formatCount(coverage.withWebsite)} websites recorded). `
      + 'Live coverage and pipeline status.',
  }
}

const STAGE_LABELS = [
  ['fetch', 'Fetch'],
  ['extract', 'Extract'],
  ['tag', 'Tag'],
]

export function pipelineStages(crawl) {
  const stages = crawl?.stages
  if (!stages || typeof stages !== 'object') return []
  return STAGE_LABELS
    .filter(([key]) => stages[key] && typeof stages[key] === 'object')
    .map(([key, label]) => ({
      name: key,
      label,
      stale: typeof stages[key].stale === 'boolean' ? stages[key].stale : null,
      lastProgress: formatUtcTimestamp(stages[key].last_progress),
    }))
}
