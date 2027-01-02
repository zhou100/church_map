-- Grain: one congregation scripts/publish_verified.py inserted from Muse
-- (source = 'muse', external_id = candidate_id). Kept apart from stg_churches:
-- the candidate, not the directory, owns these rows' facts.
select
    church_id,
    external_id                                              as candidate_id,
    nullif(btrim(name), '')                                  as published_name,
    nullif(btrim(address), '')                               as published_street,
    nullif(btrim(city), '')                                  as city,
    nullif(btrim(state), '')                                 as state,
    nullif(btrim(zip_code), '')                              as zip_code,
    latitude,
    longitude,
    coalesce(
        latitude between -15 and 72
        and (longitude between -180 and -64 or longitude between 144 and 180)
        and not (latitude = 0 and longitude = 0),
        false)                                               as coords_ok,
    nullif(btrim(denomination), '')                          as denomination
from {{ source('raw', 'churches') }}
where source = 'muse'
