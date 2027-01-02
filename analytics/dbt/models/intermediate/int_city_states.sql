{{ config(materialized='table') }}
-- Grain: one normalized city name -> space-separated USPS states. Combines the
-- public US city reference with states seen in our own rows and Census matched
-- addresses, so a city newly returned by Muse is still recognized.
with seed_states as (
    select city_key, state
    from {{ ref('stg_us_city_states') }} s
    cross join lateral unnest(string_to_array(s.states, ' ')) as state
    where s.states is not null
),
observed as (
    select {{ place_name_key('city') }} as city_key, upper(btrim(state)) as state
    from {{ ref('stg_churches') }}
    where city is not null and state ~ '^[A-Za-z]{2}$'
    union all
    select {{ place_name_key('city') }}, upper(btrim(state))
    from {{ ref('stg_muse_results') }}
    where city is not null and state ~ '^[A-Za-z]{2}$'
    union all
    select {{ place_name_key('city') }}, upper(btrim(state))
    from {{ ref('stg_muse_candidates') }}
    where city is not null and state ~ '^[A-Za-z]{2}$'
    union all
    select {{ place_name_key('parts[1]') }}, upper(btrim(parts[2]))
    from {{ ref('stg_geocodes') }} g
    cross join lateral (
        select regexp_match(g.matched_address, ', ([^,]+), ([A-Z]{2}), [0-9]{5}') as parts
    ) r
    where array_length(r.parts, 1) = 2
),
all_pairs as (
    select city_key, state from seed_states
    union all
    select city_key, state from observed
)
select city_key,
       string_agg(distinct state, ' ' order by state) as states
from all_pairs
where city_key is not null and city_key <> '' and state ~ '^[A-Z]{2}$'
group by 1
