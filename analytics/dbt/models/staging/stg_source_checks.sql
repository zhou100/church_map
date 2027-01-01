-- Grain: subject (church or candidate) x fact group. Re-verification verdicts.
-- first_failure_at is the first failed check after the last successful check of
-- this fact fingerprint; last_success_at is that last successful check date.
select
    subject_type,
    subject_id,
    fact_group,
    verdict,
    verdict = 'verified' as is_verified,
    verdict in ('fetch_failed', 'robots_blocked', 'unsupported') as is_technical_failure,
    checked_at,
    nullif(first_failure_at, '')::timestamptz as first_failure_at,
    nullif(last_success_at, '')::timestamptz  as last_success_at
from {{ ref('source_checks') }}
