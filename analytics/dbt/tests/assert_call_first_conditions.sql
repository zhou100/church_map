-- Every call-first church or candidate must satisfy every Proposal 3 condition:
-- own_site re-verified worship address and service times, verified contact,
-- usable pin within 1 km, in scope, unresolved (not closed), and clear of
-- conflict/closure and pre-2023 stale screens.
select 'church' as kind, cf.church_id::text as subject_id
from {{ ref('int_call_first_readiness') }} cf
join {{ ref('int_location_readiness') }} r using (church_id)
left join {{ ref('stg_muse_results') }} m using (church_id)
where cf.call_first_eligible
  and not (
      r.is_in_scope
      and not r.visit_ready
      and not r.verified_active
      and coalesce(r.muse_status, '') = 'unresolved'
      and r.address_source_type = 'own_site'
      and r.address_displayable
      and coalesce(r.address_is_worship_location, '') = 'yes'
      and r.service_source_type = 'own_site'
      and r.service_displayable
      and (r.website_verified or (r.phone_displayable and r.phone_source_type = 'own_site'))
      and r.coords_ok
      and (coalesce(r.pin_check, 'unknown') <> 'off' or coalesce(r.proposed_pin_usable, false))
      and coalesce(r.proposed_pin_moves_m, 0) <= 1000
      and not coalesce(m.call_first_note_blocked, false)
      and not coalesce(m.call_first_pre2023_stale, false)
      and coalesce(m.call_first_live_verified, false)
      and m.call_first_live_checked_at is not null
      and (m.call_first_live_checked_at at time zone 'utc')::date
          between '{{ var("as_of_date") }}'::date - {{ var('call_first_receipt_max_age_days') }}::int
              and '{{ var("as_of_date") }}'::date + 1
  )
union all
select 'candidate', cf.candidate_id
from {{ ref('int_call_first_candidates') }} cf
join {{ ref('int_candidate_readiness') }} c using (candidate_id)
left join {{ ref('stg_muse_candidates') }} m using (candidate_id)
where cf.call_first_map_eligible
  and not (
      c.is_new_congregation
      and not c.map_ready
      and not c.verified_active
      and coalesce(c.muse_status, '') = 'unresolved'
      and c.address_source_type = 'own_site'
      and c.address_displayable
      and coalesce(c.address_is_worship_location, '') = 'yes'
      and c.service_source_type = 'own_site'
      and c.service_displayable
      and (c.website_verified or (c.phone_displayable and c.phone_source_type = 'own_site'))
      and c.pin_usable
      and not coalesce(m.call_first_note_blocked, false)
      and not coalesce(m.call_first_pre2023_stale, false)
      and coalesce(m.call_first_live_verified, false)
      and m.call_first_live_checked_at is not null
      and (m.call_first_live_checked_at at time zone 'utc')::date
          between '{{ var("as_of_date") }}'::date - {{ var('call_first_receipt_max_age_days') }}::int
              and '{{ var("as_of_date") }}'::date + 1
  )
