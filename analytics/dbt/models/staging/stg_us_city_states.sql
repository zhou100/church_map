-- Grain: one normalized US city/place name -> compatible state codes, from the
-- public kelvins/US-Cities-Database CSV (city + state columns,
-- https://github.com/kelvins/US-Cities-Database). Used only to audit planned
-- address writes for city vs ZIP/state contradictions.
select lower(btrim(city_key)) as city_key,
       nullif(btrim(states), '') as states
from {{ ref('us_city_states') }}
