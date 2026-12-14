// DimensionBars renders the six rating dimensions with how many signed-in
// visitors rated each (#160). A bar and an average only from three visitors;
// below that, each visitor's rating. Uses CSS keyframe animation (fillBar).
// Pass `animKey` to force re-mount and re-trigger animation after new reviews.
import { dimensionSummary, formatValues, visitorsLabel } from '../ratings'

const DIMS = [
  { key: 'community_warmth',     label: 'Welcome' },
  { key: 'worship_energy',       label: 'Worship energy' },
  { key: 'childrens_programs',   label: 'Kids' },
  { key: 'sermon_depth',         label: 'Sermon depth' },
  {
    key: 'theological_openness',
    label: 'Theological stance',
    sublabel: '← Traditional  /  Progressive →',
  },
  { key: 'facilities',           label: 'Facilities' },
]

export default function DimensionBars({ dimensions, counts, dimensionValues, reviews, animKey }) {
  if (!dimensions) return null
  return (
    <div className="dimension-bars" key={animKey}>
      {DIMS.map(({ key, label, sublabel }) => {
        const summary = dimensionSummary(key, { dimensions, counts, dimensionValues, reviews })
        const average = summary?.kind === 'average'
        const pct = average ? `${(summary.value / 5) * 100}%` : '100%'
        return (
          <div key={key} className="dim-row">
            <div className="dim-label">
              {label}
              {sublabel && <span className="dim-sublabel">{sublabel}</span>}
            </div>
            {summary?.kind === 'individual' ? (
              <div className="dim-individual">{formatValues(summary.values)}</div>
            ) : (
              <div className="dim-track">
                <div
                  className={`dim-fill${average ? '' : ' no-data'}`}
                  style={{ '--pct': pct }}
                  title={average ? undefined : 'No ratings yet'}
                />
              </div>
            )}
            <div className="dim-value">
              {average ? summary.value.toFixed(1) : summary ? '' : '—'}
              {summary && <span className="dim-count">{visitorsLabel(summary.count)}</span>}
            </div>
          </div>
        )
      })}
    </div>
  )
}
