-- Grain: one existing call_first label (directory church or published new
-- congregation), R6/R2/R5 bounded keep. The live check runs before removal; a
-- label with no fresh verified live receipt, a blank non-office worship answer,
-- an other-source address (R5), or a published new candidate still awaiting a
-- geocode (R2) stays at most 60 days. Hard removals (closed, duplicate/out of
-- scope/pending, office address, pin > 1 km, held, missing published street,
-- wrong identity) never keep.
with asof as (
select '{{ var("as_of_date") }}'::date as as_of_date
),
holds as (
select church_id from {{ ref('stg_reviewed_holds') }}
),
directory as (
select
'church'::text as subject_type,
c.church_id::text as subject_id,
c.church_id,
coalesce(rs.readiness_status, '') as current_status,
coalesce(cf.readiness_status = 'call_first', false) as rule_call_first,
coalesce(r.visit_ready, false) as rule_visit_ready,
coalesce(r.in_visit_ready_coverage, false) as in_visit_ready_coverage,
coalesce(r.is_in_scope, false) as is_in_scope,
r.muse_status,
coalesce(r.identity_conflict, false) as identity_conflict,
c.street_text is not null as published_street_present,
coalesce(r.proposed_pin_moves_m, 0) <= 1000 as pin_distance_ok,
lower(coalesce(r.address_is_worship_location, '')) as worship_answer,
r.address_source_type,
coalesce(r.address_source_verified, false) as address_source_verified,
coalesce(r.hold_address, false) as hold_address,
coalesce(m.call_first_live_verified, false) as call_first_live_verified,
m.call_first_live_checked_at,
false as published_pin_usable,
h.church_id is not null as is_held,
rs.verified_at,
rs.label_verified_at,
'church'::text as row_kind
from {{ ref('int_location_readiness') }} r
join {{ ref('stg_churches') }} c using (church_id)
left join {{ ref('stg_muse_results') }} m using (church_id)
left join {{ ref('int_call_first_readiness') }} cf using (church_id)
left join {{ ref('stg_readiness_status') }} rs using (church_id)
left join holds h on h.church_id = c.church_id
),
candidates as (
select
'candidate'::text as subject_type,
p.candidate_id as subject_id,
p.church_id,
coalesce(rs.readiness_status, '') as current_status,
coalesce(cf.call_first, false) as rule_call_first,
coalesce(pr.visit_ready, false) as rule_visit_ready,
coalesce(pr.in_visit_ready_coverage, false) as in_visit_ready_coverage,
coalesce(pr.is_in_scope, false) as is_in_scope,
cr.muse_status,
false as identity_conflict,
coalesce(pr.published_street_present, false) as published_street_present,
coalesce(pr.proposed_pin_moves_m, 0) <= 1000 as pin_distance_ok,
lower(coalesce(cr.address_is_worship_location, '')) as worship_answer,
cr.address_source_type,
coalesce(cr.address_source_verified, false) as address_source_verified,
false as hold_address,
coalesce(pr.call_first_live_verified, false) as call_first_live_verified,
pr.call_first_live_checked_at,
coalesce(pr.pin_usable, false) as published_pin_usable,
h.church_id is not null as is_held,
rs.verified_at,
rs.label_verified_at,
'candidate'::text as row_kind
from {{ ref('stg_published_candidates') }} p
left join {{ ref('int_published_candidate_readiness') }} pr using (candidate_id)
left join {{ ref('int_candidate_readiness') }} cr using (candidate_id)
left join {{ ref('int_published_call_first_readiness') }} cf on cf.church_id = p.church_id
left join {{ ref('stg_readiness_status') }} rs on rs.church_id = p.church_id
left join holds h on h.church_id = p.church_id
),
unioned as (
select directory.* from directory
union all
select candidates.* from candidates
),
prepared as (
select
u.*,
coalesce(u.label_verified_at, u.verified_at) as label_last_verified_at,
(
coalesce(u.call_first_live_verified, false)
and u.call_first_live_checked_at is not null
and (u.call_first_live_checked_at at time zone 'utc')::date
between (select as_of_date from asof) - {{ var('call_first_receipt_max_age_days') }}::int
and (select as_of_date from asof) + 1
) as call_first_live_fresh
from unioned u
),
reasons as (
select
p.*,
case
when p.current_status = 'call_first' and not p.rule_call_first
and not p.rule_visit_ready
and p.in_visit_ready_coverage and p.is_in_scope
and coalesce(p.muse_status, '') <> 'closed' and not p.is_held
and p.pin_distance_ok and p.published_street_present
and not p.identity_conflict
and p.worship_answer not in ('no', 'office', 'mailing')
then
case
when not p.call_first_live_fresh then 'call_first_live_missing'
when p.worship_answer <> 'yes' then 'call_first_worship_unconfirmed'
when p.address_source_type = 'other' and p.address_source_verified
and not p.hold_address then 'address_source_other'
when p.row_kind = 'candidate'
and not coalesce(p.published_pin_usable, false)
then 'published_new_awaiting_geocode'
else null
end
else null
end as call_first_reason
from prepared p
)
select
subject_type,
subject_id,
church_id,
current_status,
rule_call_first,
rule_visit_ready,
call_first_reason,
label_last_verified_at as call_first_keep_started_at,
(
call_first_reason is not null and label_last_verified_at is not null
and (label_last_verified_at::date + 60) >= (select as_of_date from asof)
) as keep_call_first,
case
when call_first_reason is not null and label_last_verified_at is not null
and (label_last_verified_at::date + 60) >= (select as_of_date from asof)
then call_first_reason
end as call_first_keep_reason,
case
when call_first_reason is not null and label_last_verified_at is not null
and (label_last_verified_at::date + 60) >= (select as_of_date from asof)
then (label_last_verified_at::date + 60)::date
end as call_first_grace_until,
(call_first_reason is not null and label_last_verified_at is null) as call_first_held_for_review
from reasons
