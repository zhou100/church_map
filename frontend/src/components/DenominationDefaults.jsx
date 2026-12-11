import { denominationDefaults } from '../churchProfile'

// What churches of this denomination generally hold (#133). Labelled as an
// inference so a visitor never reads it as this church's own statement.
export default function DenominationDefaults({ church }) {
  const block = denominationDefaults(church)
  if (!block) return null
  return (
    <section className="denom-defaults" aria-label="Inferred from denomination">
      <p className="denom-defaults-source">Inferred from denomination</p>
      <h3 className="denom-defaults-title">What {block.label} churches generally hold</h3>
      <dl className="denom-defaults-list">
        {block.traits.map(trait => (
          <div key={trait.topic} className="denom-defaults-row">
            <dt>{trait.topic}</dt>
            <dd>{trait.typical}</dd>
          </div>
        ))}
      </dl>
      <p className="denom-defaults-note">
        Based on the listed denomination ({block.from_denomination}), not on anything this church
        has said. Individual churches differ; check with the church.
      </p>
    </section>
  )
}
