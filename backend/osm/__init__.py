"""OpenStreetMap minimum profile (#133): match churches to OSM places of worship
from a local Geofabrik extract and fill only empty fields, with provenance.

* :mod:`backend.osm.extract`  reads a ``.osm.pbf`` extract (pyosmium) into a
  small JSONL of Christian places of worship. Never queries Overpass/Nominatim.
* :mod:`backend.osm.match`    name + distance matcher with a confidence score.
* :mod:`backend.osm.fields`   which OSM tags fill which empty church fields.
* :mod:`backend.db.osm_fill`  the provenance-logged write and its revert.
"""
