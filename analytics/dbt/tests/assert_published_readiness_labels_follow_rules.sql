-- Published labels in both publish marts must be rule-ready or a kept label.
-- B3: after day 60 a kept label stays (listed in mart_readiness_expired); age
-- never clears it, and no visit_ready/call_first row may be closed, hidden, an
-- office address or pinned more than 1 km off.
with asof as (
    select '{{ var("as_of_date") }}'::date as as_of_date
),
church_labels as (
    select
        m.church_id::text                                               as subject_id,
        m.readiness_status,
        coalesce(r.visit_ready, false)                                  as rule_visit_ready,
        coalesce(cf.readiness_status = 'call_first', false)             as rule_call_first,
        coalesce(g.keep_visit_ready, false)                             as keep_visit_ready,
        g.grace_until,
        coalesce(cg.keep_call_first, false)                             as keep_call_first,
        cg.call_first_grace_until,
        sc.street_text is not null                                     as published_street_present,
        coalesce(r.published_address_ok, false)                         as published_address_ok,
        coalesce(r.effective_street_present, false)                     as effective_street_present,
        coalesce(r.planned_street_changed, false)                       as planned_street_changed,
        coalesce(r.planned_geocode_usable, false)                       as planned_geocode_usable,
        r.planned_geocode_distance_m                                    as planned_geocode_distance_m,
        coalesce(r.muse_status, '')                                     as muse_status,
        coalesce(r.is_in_scope, false)                                  as is_in_scope,
        coalesce(r.in_visit_ready_coverage, false)                      as in_visit_ready_coverage,
        lower(coalesce(r.address_is_worship_location, ''))              as worship_answer,
        coalesce(r.proposed_pin_moves_m, 0)                              as proposed_pin_moves_m,
        coalesce(r.pin_check, 'unknown')                                as pin_check,
        coalesce(r.proposed_pin_usable, false)                          as proposed_pin_usable,
        coalesce(r.coords_ok, false)                                    as coords_ok
    from {{ ref('mart_publish_churches') }} m
    join {{ ref('int_location_readiness') }} r using (church_id)
    join {{ ref('stg_churches') }} sc using (church_id)
    left join {{ ref('int_call_first_readiness') }} cf using (church_id)
    left join {{ ref('int_readiness_grace') }} g
        on g.subject_type = 'church' and g.subject_id = m.church_id::text
    left join {{ ref('int_call_first_grace') }} cg
        on cg.subject_type = 'church' and cg.subject_id = m.church_id::text
    where m.readiness_status is not null
),
new_labels as (
    select
        m.external_id                                                   as subject_id,
        m.readiness_status,
        coalesce(p.candidate_id is not null, false)                     as is_published,
        case
            when p.candidate_id is not null then coalesce(pr.visit_ready, false)
            else coalesce(ds.scope_status, 'in_scope') in ('in_scope', 'in_scope_labeled')
                 and coalesce(n.map_ready, false)
                 and n.latitude between -15 and 72
                 and (n.longitude between -180 and -64 or n.longitude between 144 and 180)
                 and not (n.latitude = 0 and n.longitude = 0)
        end                                                             as rule_visit_ready,
        case
            when p.candidate_id is not null then coalesce(pcf.call_first, false)
            else coalesce(ds.scope_status, 'in_scope') in ('in_scope', 'in_scope_labeled')
                 and coalesce(cf.call_first_map_ready, false)
        end                                                             as rule_call_first,
        coalesce(g.keep_visit_ready, false)                             as keep_visit_ready,
        g.grace_until,
        coalesce(cg.keep_call_first, false)                             as keep_call_first,
        cg.call_first_grace_until,
        case when p.candidate_id is not null
             then coalesce(pr.published_street_present, false)
             else nullif(btrim(n.display_street_address), '') is not null end as published_street_present,
        case when p.candidate_id is not null
             then coalesce(pr.published_address_ok, false)
             else true end                                             as published_address_ok,
        coalesce(cr.muse_status, '')                                    as muse_status,
        case
            when p.candidate_id is not null then coalesce(pr.is_in_scope, false)
            else coalesce(ds.scope_status, 'in_scope') in ('in_scope', 'in_scope_labeled')
        end                                                             as is_in_scope,
        case
            when p.candidate_id is not null then coalesce(pr.in_visit_ready_coverage, false)
            when '{{ var("visit_ready_coverage") }}' = 'national' then true
            else upper(coalesce(p.state, n.state)) = 'CA'
        end                                                             as in_visit_ready_coverage,
        case
            when p.candidate_id is not null then coalesce(pr.scope_status, 'in_scope')
            else coalesce(ds.scope_status, 'in_scope')
        end                                                             as scope_status,
        lower(coalesce(cr.address_is_worship_location, ''))             as worship_answer,
        coalesce(pr.proposed_pin_moves_m, 0)                            as proposed_pin_moves_m,
        coalesce(pr.coords_ok, false)                                   as coords_ok,
        coalesce(cr.pin_usable, false)                                  as pin_usable
    from {{ ref('mart_publish_new') }} m
    left join {{ ref('stg_published_candidates') }} p on p.candidate_id = m.external_id
    left join {{ ref('int_published_candidate_readiness') }} pr on pr.candidate_id = m.external_id
    left join {{ ref('int_published_call_first_readiness') }} pcf on pcf.candidate_id = m.external_id
    left join {{ ref('int_candidate_readiness') }} cr on cr.candidate_id = m.external_id
    left join {{ ref('stg_muse_candidates') }} sc on sc.candidate_id = m.external_id
    left join {{ ref('mart_new_congregations') }} n on n.candidate_id = m.external_id
    left join {{ ref('int_call_first_candidates') }} cf on cf.candidate_id = m.external_id
    left join {{ ref('int_readiness_grace') }} g
        on g.subject_type = 'candidate' and g.subject_id = m.external_id
    left join {{ ref('int_call_first_grace') }} cg
        on cg.subject_type = 'candidate' and cg.subject_id = m.external_id
    left join {{ ref('denomination_scope') }} ds
        on ds.denomination_key = lower(coalesce(p.denomination, sc.denomination_stated))
    where m.readiness_status is not null
)
select 'church' as subject_type, subject_id, 'visit_ready_without_rule_or_active_keep' as reason
from church_labels, asof
where readiness_status = 'visit_ready'
  and not (rule_visit_ready or keep_visit_ready)
union all
select 'church', subject_id, 'visit_ready_disqualifier'
from church_labels
where readiness_status = 'visit_ready'
  and (muse_status = 'closed'
       or not is_in_scope
       or not in_visit_ready_coverage
       or worship_answer in ('no', 'office', 'mailing')
       or (not keep_visit_ready
           and (case when planned_street_changed then
                     not (planned_geocode_usable
                          and coalesce(planned_geocode_distance_m, 999999) <= 1000)
                     and (proposed_pin_moves_m > 1000
                          or (pin_check = 'off' and not proposed_pin_usable))
                 else
                     proposed_pin_moves_m > 1000
                     or (pin_check = 'off' and not proposed_pin_usable)
                 end))
       or not coords_ok
       or not published_address_ok)
union all
select 'church', subject_id, 'call_first_without_rule'
from church_labels, asof
where readiness_status = 'call_first'
  and not (rule_call_first or keep_call_first)
union all
select 'church', subject_id, 'call_first_disqualifier'
from church_labels
where readiness_status = 'call_first'
  and (muse_status = 'closed'
       or not is_in_scope
       or not in_visit_ready_coverage
       or worship_answer in ('no', 'office', 'mailing')
       or (not keep_call_first
           and (case when planned_street_changed then
                     not planned_geocode_usable
                     or coalesce(planned_geocode_distance_m, 999999) > 1000
                 else
                     (pin_check = 'off' and not proposed_pin_usable)
                     or proposed_pin_moves_m > 1000
                 end))
       or not coords_ok
       or not effective_street_present)
union all
select 'candidate', subject_id, 'visit_ready_without_rule_or_active_keep'
from new_labels, asof
where readiness_status = 'visit_ready'
  and not (rule_visit_ready or keep_visit_ready)
union all
select 'candidate', subject_id, 'visit_ready_disqualifier'
from new_labels
where readiness_status = 'visit_ready'
  and (muse_status = 'closed'
       or not is_in_scope
       or not in_visit_ready_coverage
       or scope_status in ('out_of_scope', 'not_a_congregation', 'duplicate')
       or worship_answer in ('no', 'office', 'mailing')
       or proposed_pin_moves_m > 1000
       or (is_published and not coords_ok)
       or (is_published and not published_address_ok))
union all
select 'candidate', subject_id, 'call_first_without_rule'
from new_labels, asof
where readiness_status = 'call_first'
  and not (rule_call_first or keep_call_first)
union all
select 'candidate', subject_id, 'call_first_disqualifier'
from new_labels
where readiness_status = 'call_first'
  and (muse_status = 'closed'
       or not is_in_scope
       or not in_visit_ready_coverage
       or scope_status in ('out_of_scope', 'not_a_congregation', 'duplicate')
       or worship_answer in ('no', 'office', 'mailing')
       or proposed_pin_moves_m > 1000
       or (is_published and not coords_ok)
       or (is_published and not published_street_present))
