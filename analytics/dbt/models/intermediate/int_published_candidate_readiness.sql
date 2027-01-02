-- Grain: one congregation already published on the site from Muse
-- (stg_published_candidates, i.e. raw.churches where source = 'muse').
--
-- Published new congregations are kept out of stg_churches so they never match
-- themselves as duplicates, and they are joined to mart_new_congregations here
-- so any candidate later matched to a directory church or another published row
-- is excluded and never counted twice. visit_ready applies the same rules as
-- int_location_readiness: coverage, in-scope, active, worship address, contact,
-- valid US coordinates on the published row, usable Census pin, and published
-- pin within 1,000 m of the Census pin.
with pub as (
    select * from {{ ref('stg_published_candidates') }}
),
cand as (
    select * from {{ ref('int_candidate_readiness') }}
),
new_c as (
    select candidate_id, city, state, latitude, longitude, map_ready
    from {{ ref('mart_new_congregations') }}
),
denom as (
    select denomination_key, scope_status
    from {{ ref('denomination_scope') }}
),
joined as (
    select
        p.church_id,
        p.candidate_id,
        'muse'::text                                                 as source,
        p.published_street                                           as street_text,
        coalesce(p.published_street ~ '^\s*[0-9]', false)            as has_house_number,
        nullif(btrim(p.published_street), '') is not null             as published_street_present,
        (
            nullif(btrim(p.published_street), '') is not null
            and (
                coalesce(p.published_street ~ '^\s*[0-9]', false)
                or coalesce(c.pin_usable, false)
            )
        )                                                             as published_address_ok,
        coalesce(c.pin_usable, false)                                 as pin_usable,
        coalesce(c.call_first_live_verified, false)                   as call_first_live_verified,
        c.call_first_live_checked_at                                  as call_first_live_checked_at,
        coalesce(p.city, n.city)                                     as city,
        coalesce(p.state, n.state)                                   as state,
        p.coords_ok,
        c.candidate_id is not null                                   as in_muse,
        n.candidate_id is not null
            and coalesce(ds.scope_status, 'in_scope')
                in ('in_scope', 'in_scope_labeled')                  as is_in_scope,
        coalesce(ds.scope_status, 'in_scope')                        as scope_status,
        n.candidate_id is not null
            and coalesce(c.verified_active, false)                   as verified_active,
        n.candidate_id is not null
            and coalesce(c.address_displayable, false)               as address_displayable,
        n.candidate_id is not null
            and coalesce(c.kids_displayable, false)                  as kids_displayable,
        coalesce(n.map_ready, false)                                 as map_ready,
{% if var('visit_ready_coverage') == 'national' %}
        true                                                         as in_visit_ready_coverage,
{% else %}
        coalesce(upper(coalesce(p.state, n.state)) = 'CA', false)    as in_visit_ready_coverage,
{% endif %}
        case
            when p.latitude is not null and p.longitude is not null
                 and n.latitude is not null and n.longitude is not null
            then 6371000.0 * 2.0 * asin(least(1.0, sqrt(
                power(sin(radians(n.latitude - p.latitude) / 2.0), 2) +
                cos(radians(p.latitude)) * cos(radians(n.latitude)) *
                power(sin(radians(n.longitude - p.longitude) / 2.0), 2)
            )))
        end                                                          as proposed_pin_moves_m
    from pub p
    left join cand c using (candidate_id)
    left join new_c n using (candidate_id)
    left join denom ds
        on ds.denomination_key = lower(coalesce(p.denomination, c.denomination_stated))
)
select
    church_id,
    candidate_id,
    source,
    street_text,
    has_house_number,
    has_house_number and city is not null and state is not null      as has_routable_directory_address,
    city,
    state,
    coords_ok,
    in_muse,
    is_in_scope,
    scope_status,
    verified_active,
    address_displayable,
    kids_displayable,
    map_ready,
    in_visit_ready_coverage,
    proposed_pin_moves_m,
    published_street_present,
    published_address_ok,
    pin_usable,
    call_first_live_verified,
    call_first_live_checked_at,
    '{{ var("visit_ready_coverage") }}'::text                        as visit_ready_coverage,
    in_visit_ready_coverage
        and is_in_scope
        and map_ready
        and coords_ok
        and published_address_ok
        and coalesce(proposed_pin_moves_m, 0) <= 1000                as visit_ready
from joined
