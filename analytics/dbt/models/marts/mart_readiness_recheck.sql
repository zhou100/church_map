-- Label recheck list for the Muse package builder (B3). From 21 days before a
-- kept label's 60-day expiry (day 39), the row is due for a check; after day 60
-- it stays in its own "expired, needs recheck" list (mart_readiness_expired),
-- apart from the three readiness publish groups. Labels stay until a later
-- check confirms an R7 removal reason or a check passes; age alone never clears.
-- The free same-site recheck (recheck_sources.py) runs before this list is
-- packaged for Muse.
with asof as (
    select '{{ var("as_of_date") }}'::date as as_of_date
),
keeps as (
    select subject_type, subject_id, church_id, current_status as current_label,
           keep_reason, keep_started_at, grace_until
    from {{ ref('int_readiness_grace') }}
    where keep_visit_ready
    union all
    select subject_type, subject_id, church_id, current_status as current_label,
           call_first_keep_reason, call_first_keep_started_at, call_first_grace_until
    from {{ ref('int_call_first_grace') }}
    where keep_call_first
)
select
    k.subject_type,
    k.subject_id,
    k.church_id,
    k.current_label,
    k.keep_reason,
    k.keep_started_at,
    k.grace_until,
    (k.grace_until - 21)::date as recheck_due_at,
    (k.grace_until - a.as_of_date) as days_until_expiry,
    case when a.as_of_date > k.grace_until then 'expired' else 'recheck' end as list_status,
    a.as_of_date
from keeps k
cross join asof a
where k.grace_until is not null
  and a.as_of_date >= k.grace_until - 21
order by k.grace_until, k.subject_type, k.subject_id
