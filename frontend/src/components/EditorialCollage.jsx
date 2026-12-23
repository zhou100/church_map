const artwork = {
  landing: { width: 768, height: 735 },
  results: { width: 630, height: 520 },
  profile: { width: 550, height: 540 },
}

export default function EditorialCollage({ slot }) {
  const { width, height } = artwork[slot]
  return (
    <div className={`editorial-art editorial-art-${slot}`} aria-hidden="true">
      {slot === 'landing' && <span className="editorial-cover-title">Church<br />Map</span>}
      <img src={`/editorial/${slot}.webp`} width={width} height={height} alt="" />
    </div>
  )
}
