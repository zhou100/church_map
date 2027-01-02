-- R8: directory labels with pin_check='off' and no usable Census pin are listed
-- here for a pin check. B3: the 60-day expiry no longer clears the label; rows
-- stay listed (and in mart_readiness_expired) until a check passes or an R7
-- removal reason is confirmed. View only: the owner's pin-check queue can
-- query this model.
select
    subject_type,
    subject_id,
    church_id,
    current_status,
    keep_visit_ready,
    keep_reason,
    keep_started_at,
    grace_until,
    held_for_review
from {{ ref('int_readiness_grace') }}
where pin_check_needed
order by church_id
