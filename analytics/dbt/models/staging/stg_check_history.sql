-- Grain: subject x fact group x fact fingerprint, from the recheck history.
-- Dates only, no excerpts; used as the fallback label verification date when a
-- current fact no longer has a source-check row (e.g. unresolved status).
select
    subject_type,
    subject_id,
    fact_group,
    fact_fingerprint,
    nullif(latest_checked_at, '')::timestamptz as latest_checked_at,
    latest_verdict,
    nullif(first_failure_at, '')::timestamptz  as first_failure_at,
    nullif(last_success_at, '')::timestamptz   as last_success_at
from {{ ref('check_history') }}
