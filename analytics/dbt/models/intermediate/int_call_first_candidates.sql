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
            and not c.verified_active
            and coalesce(c.muse_status, '') = 'unresolved'
            and c.address_source_type = 'own_site'
            and c.address_displayable
            and coalesce(c.address_is_worship_location, '') = 'yes'
            and c.service_source_type = 'own_site'
            and c.service_displayable
            and (
                c.website_verified
                or (c.phone_displayable and c.phone_source_type = 'own_site')
            )
            and m.candidate_id is not null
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
