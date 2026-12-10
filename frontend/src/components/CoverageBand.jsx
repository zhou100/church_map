import Icon from './Icon'
import { formatCount } from '../directoryCounts'

export default function CoverageBand({ coverage, failed = false }) {
  return (
    <section className="coverage-band" aria-label="ChurchMap coverage">
      {coverage ? (
        <p>
          We&apos;ve read <strong>{formatCount(coverage.withSummary)}</strong> church websites
          so far, out of <strong>{formatCount(coverage.total)}</strong> churches we know about.
          We&apos;re adding more every day.
        </p>
      ) : (
        <p>
          We read church websites across the U.S. every day so you know more before you visit.
          {failed && ' Live coverage counts are temporarily unavailable.'}
        </p>
      )}
      <a href="/status">See coverage and pipeline status <Icon name="arrow" /></a>
    </section>
  )
}
