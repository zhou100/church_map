{{ config(tags=['slow']) }}

-- The default switch position labels visit_ready California-only (owner decision
-- 2026-12-10, #124), so no church outside California may count. Set
-- visit_ready_coverage=national only after the national pin re-run (#145); then
-- this assertion is vacuous and the unit tests cover both switch positions.
{% if var('visit_ready_coverage') == 'national' %}
select null::bigint as church_id, null::text as state where false
{% else %}
select r.church_id, c.state
from {{ ref('int_location_readiness') }} r
join {{ ref('stg_churches') }} c using (church_id)
where r.visit_ready and coalesce(upper(c.state), '') <> 'CA'
union all
select p.church_id, p.state
from {{ ref('int_published_candidate_readiness') }} p
where p.visit_ready and coalesce(upper(p.state), '') <> 'CA'
{% endif %}
