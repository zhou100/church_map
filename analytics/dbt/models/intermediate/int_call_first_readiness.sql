-- Grain: one directory church (church_id).
-- Proposal 3 ("call first"): churches whose own website gives a re-verified
-- worship address and service times, with verified contact and a usable pin
-- within 1 km, in scope, not closed, passing the conflict/closure and pre-2023
-- stale screen, but with no dated proof of activity in the last 12 months.
--
-- Strictly disjoint from visit_ready: when dated proof arrives, visit_ready
-- becomes true and call_first becomes false automatically; when closed or
-- hidden by scope, call_first becomes false automatically.
--
-- Kept in its own model (leaving int_location_readiness untouched). The
-- enable_call_first dbt var is OFF by default.
with r as materialized (
    select
        church_id,
        visit_ready,
        in_visit_ready_coverage,
        is_in_scope,
        verified_active,
        muse_status,
        scope_status,
        address_source_type,
        has_street_text,
        address_displayable,
        coalesce(effective_street_present, false) as effective_street_present,
        coalesce(planned_street_changed, false) as planned_street_changed,
        coalesce(planned_geocode_usable, false) as planned_geocode_usable,
        planned_geocode_distance_m,
        address_is_worship_location,
        service_source_type,
        service_displayable,
        website_verified,
        phone_displayable,
        phone_source_type,
        coords_ok,
        identity_conflict,
        pin_check,
        proposed_pin_usable,
        proposed_pin_moves_m
    from {{ ref('int_location_readiness') }}
),
m as materialized (
    select church_id
    from {{ ref('stg_muse_results') }}
    where not coalesce(call_first_note_blocked, false)
      and not coalesce(call_first_pre2023_stale, false)
      and coalesce(call_first_live_verified, false)
      and call_first_live_checked_at is not null
      and (call_first_live_checked_at at time zone 'utc')::date
          between '{{ var("as_of_date") }}'::date - {{ var('call_first_receipt_max_age_days') }}::int
              and '{{ var("as_of_date") }}'::date + 1
),
h as materialized (
    select church_id from {{ ref('stg_reviewed_holds') }}
),
eligible as (
    select
        r.church_id,
        r.visit_ready,
        r.in_visit_ready_coverage
            and r.is_in_scope
            and not r.visit_ready
            -- R6: a church marked active may be call_first as long as it is not
            -- visit ready and not closed; unresolved is the other eligible state.
            and coalesce(r.muse_status, '') in ('unresolved', 'active')
            and coalesce(r.address_source_type, '') in ('own_site', 'denomination')
            and coalesce(r.effective_street_present, false)
            and r.address_displayable
            and coalesce(r.address_is_worship_location, '') = 'yes'
            and coalesce(r.service_source_type, '') in ('own_site', 'denomination')
            and r.service_displayable
            and (
                r.website_verified
                or (r.phone_displayable
                    and coalesce(r.phone_source_type, '') in ('own_site', 'denomination'))
            )
            and r.coords_ok
            and not coalesce(r.identity_conflict, false)
            -- S3: call first needs the pin within 1 km of the address that will
            -- be published. When a plan changes the street/city/ZIP, the distance
            -- uses the new address's usable Census pin; without one there is no
            -- new label. Otherwise keep the old pin_check/Census-pin rule.
            and (
                case when coalesce(r.planned_street_changed, false) then
                    coalesce(r.planned_geocode_usable, false)
                    and coalesce(r.planned_geocode_distance_m, 999999) <= 1000
                else
                    (coalesce(r.pin_check, 'unknown') <> 'off'
                     or coalesce(r.proposed_pin_usable, false))
                    and coalesce(r.proposed_pin_moves_m, 0) <= 1000
                end
            )
            and m.church_id is not null
            and h.church_id is null
                                                                      as call_first_eligible,
        case
            when coalesce(r.muse_status, '') = 'closed' then 'closed'::text
            when r.scope_status in ('out_of_scope', 'not_a_congregation', 'duplicate') then r.scope_status::text
        end                                                           as readiness_clear_reason
    from r
    left join m using (church_id)
    left join h using (church_id)
)
select
    church_id,
    visit_ready,
    call_first_eligible,
    readiness_clear_reason,
{% if var('enable_call_first', false) %}
    call_first_eligible                                               as call_first,
    case
        when visit_ready then 'visit_ready'::text
        when call_first_eligible then 'call_first'::text
    end                                                               as readiness_status
{% else %}
    false                                                             as call_first,
    null::text                                                        as readiness_status
{% endif %}
from eligible
