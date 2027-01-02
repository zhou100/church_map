-- Grain: one candidate congregation (candidate_id).
-- Proposal 3 ("call first") for congregations found outside the directory.
-- Same conditions as directory call_first, plus a usable Census pin for the
-- verified worship address (pin_usable) before it can be listed on the map.
-- Strictly disjoint from profile_ready / map_ready, and excludes directory or
-- published duplicates and out-of-scope denominations.
--
-- The enable_call_first dbt var is OFF by default.
with c as materialized (
    select
        candidate_id,
        is_new_congregation,
        profile_ready,
        map_ready,
        verified_active,
        muse_status,
        denomination_stated,
        address_source_type,
        address_displayable,
        address_is_worship_location,
        service_source_type,
        service_displayable,
        website_verified,
        phone_displayable,
        phone_source_type,
        pin_usable,
        latitude,
        longitude,
        duplicate_of_church_id
    from {{ ref('int_candidate_readiness') }}
),
m as materialized (
    select candidate_id
    from {{ ref('stg_muse_candidates') }}
    where not coalesce(call_first_note_blocked, false)
      and not coalesce(call_first_pre2023_stale, false)
      and coalesce(call_first_live_verified, false)
      and call_first_live_checked_at is not null
      and (call_first_live_checked_at at time zone 'utc')::date
          between '{{ var("as_of_date") }}'::date - {{ var('call_first_receipt_max_age_days') }}::int
              and '{{ var("as_of_date") }}'::date + 1
),
pub as materialized (
    select candidate_id, latitude, longitude, coords_ok
    from {{ ref('stg_published_candidates') }}
),
denom as (
    select denomination_key, scope_status
    from {{ ref('denomination_scope') }}
),
dups as (
    select distinct candidate_id
    from {{ ref('mart_new_congregation_directory_matches') }}
),
eligible as (
    select
        c.candidate_id,
        c.profile_ready,
        c.map_ready,
        c.pin_usable,
        c.is_new_congregation
            and dups.candidate_id is null
            and coalesce(ds.scope_status, 'in_scope') in ('in_scope', 'in_scope_labeled')
            and not c.profile_ready
            and not c.map_ready
            -- R6: active may be call_first when it is not visit ready/closed.
            and coalesce(c.muse_status, '') in ('unresolved', 'active')
            and coalesce(c.address_source_type, '') in ('own_site', 'denomination')
            and c.address_displayable
            and coalesce(c.address_is_worship_location, '') = 'yes'
            and coalesce(c.service_source_type, '') in ('own_site', 'denomination')
            and c.service_displayable
            and (
                c.website_verified
                or (c.phone_displayable
                    and coalesce(c.phone_source_type, '') in ('own_site', 'denomination'))
            )
            and m.candidate_id is not null
            -- For a new congregation already published from Muse, compare
            -- the candidate pin with the published row pin using the same
            -- 1,000 m rule as int_published_call_first_readiness.
            and (
                pub.candidate_id is null
                or (
                    pub.coords_ok
                    and c.latitude is not null and c.longitude is not null
                    and pub.latitude is not null and pub.longitude is not null
                    and coalesce(
                        6371000.0 * 2.0 * asin(least(1.0, sqrt(
                            power(sin(radians(c.latitude - pub.latitude) / 2.0), 2) +
                            cos(radians(pub.latitude)) * cos(radians(c.latitude)) *
                            power(sin(radians(c.longitude - pub.longitude) / 2.0), 2)
                        ))),
                        0) <= 1000
                )
            )
                                                                      as call_first_profile_eligible,
        case
            when coalesce(c.muse_status, '') = 'closed' then 'closed'::text
            when dups.candidate_id is not null or c.duplicate_of_church_id is not null then 'duplicate'::text
            when coalesce(ds.scope_status, 'in_scope') in ('out_of_scope', 'not_a_congregation', 'duplicate')
                then ds.scope_status::text
        end                                                           as readiness_clear_reason
    from c
    left join m using (candidate_id)
    left join denom ds
        on ds.denomination_key = lower(c.denomination_stated)
    left join dups using (candidate_id)
    left join pub using (candidate_id)
)
select
    candidate_id,
    profile_ready,
    map_ready,
    call_first_profile_eligible,
    call_first_profile_eligible and pin_usable                        as call_first_map_eligible,
    readiness_clear_reason,
{% if var('enable_call_first', false) %}
    call_first_profile_eligible and pin_usable                        as call_first_map_ready,
    case
        when map_ready then 'visit_ready'::text
        when call_first_profile_eligible and pin_usable then 'call_first'::text
    end                                                               as readiness_status
{% else %}
    false                                                             as call_first_map_ready,
    null::text                                                        as readiness_status
{% endif %}
from eligible
