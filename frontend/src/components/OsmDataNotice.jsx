import { OSM_COPYRIGHT_URL } from '../churchProfile'

export const ODBL_URL = 'https://opendatacommons.org/licenses/odbl/'

// Site-wide ODbL notice (#133). Most directory rows (names, locations,
// denominations) came from the v1 OpenStreetMap import, and OSM fills add more,
// so every surface that lists churches credits OpenStreetMap contributors, not
// only the fields a detail page can attribute one by one.
export default function OsmDataNotice({ className = '' }) {
  return (
    <p className={`osm-data-notice ${className}`.trim()}>
      Church listings include data from OpenStreetMap, ©{' '}
      <a href={OSM_COPYRIGHT_URL} target="_blank" rel="noopener noreferrer">OpenStreetMap contributors</a>,
      available under the{' '}
      <a href={ODBL_URL} target="_blank" rel="noopener noreferrer">Open Database License</a>.
    </p>
  )
}
