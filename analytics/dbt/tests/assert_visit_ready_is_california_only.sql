-- visit_ready is labelled California-only (owner decision 2026-12-10, #124), so no
-- church outside California may count as visit-ready until national geocoding exists.
select r.church_id, c.state
from {{ ref('int_location_readiness') }} r
join {{ ref('stg_churches') }} c using (church_id)
where r.visit_ready and coalesce(upper(c.state), '') <> 'CA'
