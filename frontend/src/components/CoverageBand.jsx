import Icon from './Icon'
import { formatCount } from '../directoryCounts'

function count(value) {
  return Number.isInteger(value) && value >= 0 ? value : null
}

export default function CoverageBand({ coverage, visitReady = null }) {
  const ready = count(visitReady)
  const withSummary = count(coverage?.withSummary)
  const total = count(coverage?.total)
  const hasDirectory = withSummary !== null && total !== null
  return (
    <section className="coverage-band" aria-label="ChurchMap coverage">
      <div className="coverage-band-copy">
        <p className="coverage-band-visit-ready">
          {ready !== null && <strong className="coverage-band-number">{formatCount(ready)}</strong>}
          <span>US churches verified. You can plan a visit from them.</span>
        </p>
        {hasDirectory ? (
          <p className="coverage-band-detail">
            We&apos;ve read <strong>{formatCount(withSummary)}</strong> church websites
            so far, out of <strong>{formatCount(total)}</strong> churches we know about.
          </p>
        ) : (
          <p className="coverage-band-detail">
            We read church websites across the U.S. so you know more before you visit.
          </p>
        )}
      </div>
      <a href="/status">See coverage and pipeline status <Icon name="arrow" /></a>
    </section>
  )
}
