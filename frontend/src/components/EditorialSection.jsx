export default function EditorialSection({ label, footer = false, children }) {
  return (
    <div className={footer ? 'editorial-section-row editorial-section-end' : 'editorial-section-row'}>
      <span>{footer ? children : 'Know before you walk in'}</span>
      <span>{label}</span>
    </div>
  )
}

export function EditorialEdges() {
  return (
    <div className="editorial-edges" aria-hidden="true">
      <span>ChurchMap.yujun.net</span><span>ChurchMap.yujun.net</span>
    </div>
  )
}
