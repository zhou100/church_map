import { ratingSummary } from '../ratings'

// Signed-in visitor rating with its visitor count (#160). Stars and an
// average only from three visitors; below that, each rating as a sentence.
export default function RatingSummary({ church, className = 'review-count' }) {
  const summary = ratingSummary(church)
  if (!summary) return null
  if (summary.kind === 'individual') {
    return <span className={`${className} rating-individual`}>{summary.label}</span>
  }
  const full = Math.round(summary.average)
  return (
    <>
      <span className="stars" aria-hidden="true">{'★'.repeat(full)}{'☆'.repeat(5 - full)}</span>
      <span className={className}>
        <span className="avg-rating">{summary.average.toFixed(1)}</span> · {summary.label}
      </span>
    </>
  )
}

const REVIEW_DIMS = [
  ['community_warmth', 'Welcome'],
  ['worship_energy', 'Worship'],
  ['childrens_programs', 'Kids'],
  ['sermon_depth', 'Sermon'],
  ['theological_openness', 'Stance'],
  ['facilities', 'Facilities'],
]

// One visitor's dimension answers, in the same order as the bars.
export function ReviewDims({ review }) {
  const parts = REVIEW_DIMS
    .filter(([key]) => typeof review?.[key] === 'number')
    .map(([key, label]) => `${label} ${review[key]}`)
  if (!parts.length) return null
  return <p className="review-dims">{parts.join(' · ')}</p>
}
