import Icon from './Icon'
import { CALL_FIRST_LABEL, isCallFirst } from '../churchProfile'

export default function CallFirstLabel({ church }) {
  if (!isCallFirst(church)) return null
  return (
    <span className="call-first-label">
      <Icon name="phone" size={12} />
      {CALL_FIRST_LABEL}
    </span>
  )
}
