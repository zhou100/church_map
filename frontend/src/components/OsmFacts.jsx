import Icon from './Icon'
import { OSM_COPYRIGHT_URL, osmAttribution, wheelchairLabel } from '../churchProfile'

// Building hours and wheelchair access from OpenStreetMap (#133), plus the
// ODbL credit for every OSM-supplied field the profile shows. Building hours
// are never presented as service times.
export default function OsmFacts({ church }) {
  const attribution = osmAttribution(church)
  const wheelchair = wheelchairLabel(church.wheelchair)
  if (!church.opening_hours && !wheelchair && !attribution) return null
  return (
    <div className="osm-facts">
      {church.opening_hours && (
        <div className="opening-hours">
          <h3 className="hours-title">Building hours</h3>
          <p className="osm-hours">{church.opening_hours}</p>
        </div>
      )}
      {wheelchair && (
        <p className="osm-wheelchair"><Icon name="accessible" size={14} /> {wheelchair}</p>
      )}
      {attribution && (
        <p className="osm-attribution">
          {attribution.text} from{' '}
          {attribution.elementUrl
            ? <a href={attribution.elementUrl} target="_blank" rel="noopener noreferrer">OpenStreetMap</a>
            : 'OpenStreetMap'}
          {' '}· ©{' '}
          <a href={OSM_COPYRIGHT_URL} target="_blank" rel="noopener noreferrer">OpenStreetMap contributors</a>, ODbL
        </p>
      )}
    </div>
  )
}
