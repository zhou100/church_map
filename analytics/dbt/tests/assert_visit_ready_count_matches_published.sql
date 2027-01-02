-- The status page visit-ready count must equal the published readiness_status
-- label count. Public coverage reads the published label text from the sanitized
-- snapshot so manual review decisions and kept (including expired) labels are reflected exactly.
with published as (
    select count(*) as published_count
    from {{ ref('stg_readiness_status') }}
    where readiness_status = 'visit_ready'
),
counted as (
    select coalesce(sum(visit_ready), 0) as counted
    from {{ ref('mart_coverage_snapshot') }}
    where geo_scope = 'national'
)
select published.published_count, counted.counted
from published
cross join counted
where published.published_count <> counted.counted
