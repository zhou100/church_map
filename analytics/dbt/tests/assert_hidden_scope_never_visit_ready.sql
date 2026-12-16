{{ config(tags=['slow']) }}

-- D-1: records not eligible for visit-ready (out of scope, not a congregation,
-- duplicate, and pending — shown on the public site until ruled out) are never visit-ready.
select church_id
from {{ ref('int_location_readiness') }}
where visit_ready and not is_in_scope
union all
select church_id
from {{ ref('int_published_candidate_readiness') }}
where visit_ready and not is_in_scope
