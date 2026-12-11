import Icon from './Icon'
import { verifiedBadge } from '../churchProfile'

// "Verified · source · date" for a church whose facts passed the publish gate.
// Inside a card (already a link) it is plain text; on a profile it links to
// the rules on /status that a verified fact had to pass.
export default function VerifiedBadge({ church, linked = false }) {
  const badge = verifiedBadge(church)
  if (!badge) return null
  const body = (
    <>
      <Icon name="check" size={12} />
      {badge.text}
    </>
  )
  if (linked) {
    return (
      <p className="detail-verified">
        <a className="verified-badge" href="/status#how-we-check" title={badge.title}>
          {body}
        </a>
      </p>
    )
  }
  return <span className="verified-badge" title={badge.title}>{body}</span>
}
