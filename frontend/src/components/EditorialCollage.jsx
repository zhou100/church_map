const artwork = {
  landing: { width: 560, height: 700, alt: 'Three churches with pedestrians on the sidewalk' },
  results: { width: 440, height: 330, alt: 'Two churches on a torn city map' },
  profile: { width: 460, height: 345, alt: 'A family entering a church through red doors' },
}

export default function EditorialCollage({ slot }) {
  const { width, height, alt } = artwork[slot]
  return (
    <div className={`editorial-art editorial-art-${slot}`}>
      {slot === 'landing' && <span className="editorial-cover-title" aria-hidden="true">Church<br />Map</span>}
      <img src={`/editorial/${slot}.webp`} srcSet={`/editorial/${slot}.webp 1x, /editorial/${slot}@2x.webp 2x`}
        width={width} height={height} alt={alt} />
    </div>
  )
}
