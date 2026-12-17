-- Grain: one congregation already published on the site from Muse
-- (stg_published_candidates). Tracks call_first separately from visit_ready,
-- applying the same coverage, scope, coordinate, and 1,000 m pin-distance rules.
with p as (
    select * from {{ ref('int_published_candidate_readiness') }}
),
cf as (
    select candidate_id, call_first_map_eligible
    from {{ ref('int_call_first_candidates') }}
),
eligible as (
    select
        p.church_id,
        p.candidate_id,
        p.visit_ready,
        p.in_visit_ready_coverage
            and p.is_in_scope
            and not p.visit_ready
            and coalesce(cf.call_first_map_eligible, false)
            and p.coords_ok
            and coalesce(p.proposed_pin_moves_m, 0) <= 1000           as call_first_eligible
    from p
    left join cf using (candidate_id)
)
select
    church_id,
    candidate_id,
    visit_ready,
    call_first_eligible,
{% if var('enable_call_first', false) %}
    call_first_eligible                                               as call_first
{% else %}
    false                                                             as call_first
{% endif %}
from eligible
