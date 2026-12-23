export default function EditorialCollage({ wordmark = false }) {
  return (
    <div className={`editorial-collage${wordmark ? ' editorial-collage-cover' : ''}`} aria-hidden="true">
      {wordmark && <span className="editorial-cover-title">Church<br />Map</span>}
      <img className="collage-mission" src="/editorial/editorial-mission.webp" alt="" width="430" height="357" />
      <img className="collage-trinity" src="/editorial/editorial-trinity.webp" alt="" width="531" height="388" />
      <img className="collage-steeple" src="/editorial/editorial-steeple.webp" alt="" width="315" height="391" />
    </div>
  )
}
