{{ config(materialized='view') }}
-- Warning report, not a dbt test: one row per published label in the publish
-- marts that differs from what the rules alone want. Keeps (including B3
-- expired labels that stay until recheck) are expected here. Kept as a view so
-- the count is visible
-- (select count(*) from analytics.warn_readiness_label_drift) without turning a
-- warning into a dbt `warn` result that would block the publication gate and
-- cloud acceptance (both require all run_results statuses to be success/pass).
with church_labels as (
    select
        m.church_id::text                                               as subject_id,
        m.readiness_status,
        case
            when coalesce(r.visit_ready, false) then 'visit_ready'
            when cf.readiness_status = 'call_first' then 'call_first'
        end                                                             as rule_status
    from {{ ref('mart_publish_churches') }} m
    join {{ ref('int_location_readiness') }} r using (church_id)
    left join {{ ref('int_call_first_readiness') }} cf using (church_id)
    where m.readiness_status is not null
),
new_labels as (
    select
        m.external_id                                                   as subject_id,
        m.readiness_status,
        case
            when p.candidate_id is not null and coalesce(pr.visit_ready, false) then 'visit_ready'
            when p.candidate_id is not null and coalesce(pcf.call_first, false) then 'call_first'
            when p.candidate_id is null
                 and coalesce(ds.scope_status, 'in_scope') in ('in_scope', 'in_scope_labeled')
                 and coalesce(n.map_ready, false)
                 and n.latitude between -15 and 72
                 and (n.longitude between -180 and -64 or n.longitude between 144 and 180)
                 and not (n.latitude = 0 and n.longitude = 0)
                then 'visit_ready'
            when p.candidate_id is null
                 and coalesce(ds.scope_status, 'in_scope') in ('in_scope', 'in_scope_labeled')
                 and coalesce(cf.call_first_map_ready, false)
                then 'call_first'
        end                                                             as rule_status
    from {{ ref('mart_publish_new') }} m
    left join {{ ref('stg_published_candidates') }} p on p.candidate_id = m.external_id
    left join {{ ref('int_published_candidate_readiness') }} pr on pr.candidate_id = m.external_id
    left join {{ ref('int_published_call_first_readiness') }} pcf on pcf.candidate_id = m.external_id
    left join {{ ref('stg_muse_candidates') }} sc on sc.candidate_id = m.external_id
    left join {{ ref('mart_new_congregations') }} n on n.candidate_id = m.external_id
    left join {{ ref('int_call_first_candidates') }} cf on cf.candidate_id = m.external_id
    left join {{ ref('denomination_scope') }} ds
        on ds.denomination_key = lower(coalesce(p.denomination, sc.denomination_stated))
    where m.readiness_status is not null
)
select 'church' as subject_type, subject_id, readiness_status, rule_status
from church_labels
where readiness_status is distinct from rule_status
union all
select 'candidate', subject_id, readiness_status, rule_status
from new_labels
where readiness_status is distinct from rule_status
