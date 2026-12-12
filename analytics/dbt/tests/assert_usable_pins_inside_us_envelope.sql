-- A usable pin passes the same US envelope as the directory (stg_churches.coords_ok).
-- The stated-state boundary check lives in classify() (analytics/scripts/geocode_census.py),
-- because the boundary geometry is not loaded into the sidecar; this test is the
-- independent envelope floor for every pin, California or not.
select geo_id
from {{ ref('int_geocodes') }}
where pin_usable
  and not (latitude between -15 and 72
           and (longitude between -180 and -64 or longitude between 144 and 180)
           and not (latitude = 0 and longitude = 0))
