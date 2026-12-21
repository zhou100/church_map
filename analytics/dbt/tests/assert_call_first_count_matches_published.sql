-- The status page call-first count must equal the published readiness_status
-- label count. Public coverage reads the published label text from the
-- sanitized snapshot; held directory churches are removed from the marts.
with published as (
    select count(*) as published_count
    from {{ ref('stg_readiness_status') }}
    where readiness_status = 'call_first'
),
counted as (
    select coalesce(sum(call_first), 0) as counted
    from {{ ref('mart_coverage_snapshot') }}
    where geo_scope = 'national'
)
select published.published_count, counted.counted
from published
cross join counted
where published.published_count <> counted.counted
