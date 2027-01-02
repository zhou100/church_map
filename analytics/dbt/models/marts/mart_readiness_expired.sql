-- Labels that reached day 61 without a new check: the label stays and the row
-- is listed here as "expired, needs recheck" (B3). Neither blocks the three
-- readiness groups nor clears at any size; a later check that confirms an R7
-- removal reason clears it, while a passing check returns it to normal.
select
    subject_type,
    subject_id,
    church_id,
    current_label,
    keep_reason,
    keep_started_at,
    grace_until,
    recheck_due_at,
    days_until_expiry,
    as_of_date
from {{ ref('mart_readiness_recheck') }}
where list_status = 'expired'
order by grace_until, subject_type, subject_id
