-- Every call-first church or candidate must satisfy every Proposal 3 condition:
-- own_site re-verified worship address and service times, verified contact,
-- usable pin within 1 km, in scope, unresolved (not closed), and clear of
-- conflict/closure and pre-2023 stale screens.
--
-- Materialize the three inputs once. Without materialized CTEs PostgreSQL inlines
-- the nested readiness views on both sides of the join and recomputes them per
-- row; on the full snapshot with receipts this assertion took >27 minutes. The
-- predicates below are unchanged from the original assertion.
with cf_church as materialized (
    select church_id
    from {{ ref('int_call_first_readiness') }}
    where call_first_eligible
),
r as materialized (
    select
        church_id,
        in_visit_ready_coverage,
        is_in_scope,
        visit_ready,
        muse_status,
        address_source_type,
        has_street_text,
        identity_conflict,
        address_displayable,
        address_is_worship_location,
        service_source_type,
        service_displayable,
        website_verified,
        phone_displayable,
        phone_source_type,
        coords_ok,
        pin_check,
        proposed_pin_usable,
        proposed_pin_moves_m,
        effective_street_present,
        planned_street_changed,
        planned_geocode_usable,
        planned_geocode_distance_m
    from {{ ref('int_location_readiness') }}
),
m as materialized (
    select
        church_id,
        call_first_note_blocked,
        call_first_pre2023_stale,
        call_first_live_verified,
        call_first_live_checked_at
    from {{ ref('stg_muse_results') }}
)
select 'church' as kind, cf.church_id::text as subject_id
from cf_church cf
join r using (church_id)
left join m using (church_id)
where not (
      r.is_in_scope
      and not r.visit_ready
      and coalesce(r.muse_status, '') in ('unresolved', 'active')
      and coalesce(r.address_source_type, '') in ('own_site', 'denomination')
      and coalesce(r.effective_street_present, false)
      and not coalesce(r.identity_conflict, false)
      and r.address_displayable
      and coalesce(r.address_is_worship_location, '') = 'yes'
      and coalesce(r.service_source_type, '') in ('own_site', 'denomination')
      and r.service_displayable
      and (r.website_verified
           or (r.phone_displayable and coalesce(r.phone_source_type, '') in ('own_site', 'denomination')))
      and r.coords_ok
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
      and not coalesce(m.call_first_note_blocked, false)
      and not coalesce(m.call_first_pre2023_stale, false)
      and coalesce(m.call_first_live_verified, false)
      and m.call_first_live_checked_at is not null
      and (m.call_first_live_checked_at at time zone 'utc')::date
          between '{{ var("as_of_date") }}'::date - {{ var('call_first_receipt_max_age_days') }}::int
              and '{{ var("as_of_date") }}'::date + 1
)
union all
select 'candidate', cc.candidate_id
from (
    select candidate_id
    from {{ ref('int_call_first_candidates') }}
    where call_first_map_eligible
) cc
join (
    select
        candidate_id,
        is_new_congregation,
        map_ready,
        muse_status,
        address_source_type,
        address_displayable,
        address_is_worship_location,
        service_source_type,
        service_displayable,
        website_verified,
        phone_displayable,
        phone_source_type,
        pin_usable
    from {{ ref('int_candidate_readiness') }}
) c using (candidate_id)
left join (
    select
        candidate_id,
        call_first_note_blocked,
        call_first_pre2023_stale,
        call_first_live_verified,
        call_first_live_checked_at
    from {{ ref('stg_muse_candidates') }}
) m using (candidate_id)
where not (
      c.is_new_congregation
      and not c.map_ready
      and coalesce(c.muse_status, '') in ('unresolved', 'active')
      and coalesce(c.address_source_type, '') in ('own_site', 'denomination')
      and c.address_displayable
      and coalesce(c.address_is_worship_location, '') = 'yes'
      and coalesce(c.service_source_type, '') in ('own_site', 'denomination')
      and c.service_displayable
      and (c.website_verified
           or (c.phone_displayable and coalesce(c.phone_source_type, '') in ('own_site', 'denomination')))
      and c.pin_usable
      and not coalesce(m.call_first_note_blocked, false)
      and not coalesce(m.call_first_pre2023_stale, false)
      and coalesce(m.call_first_live_verified, false)
      and m.call_first_live_checked_at is not null
      and (m.call_first_live_checked_at at time zone 'utc')::date
          between '{{ var("as_of_date") }}'::date - {{ var('call_first_receipt_max_age_days') }}::int
              and '{{ var("as_of_date") }}'::date + 1
)
