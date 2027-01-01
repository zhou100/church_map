-- R8: directory labels with pin_check='off' and no usable Census pin stay at
-- most 60 days and are listed here for a pin check (unless R7 removes them).
-- View only: the owner's pin-check queue can query this model.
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
