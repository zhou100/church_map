-- Call-first is strictly separate from visit_ready / map_ready and never mixed with it.
select 'church' as kind, church_id::text as subject_id
from {{ ref('int_call_first_readiness') }}
where visit_ready and (call_first_eligible or call_first)
union all
select 'candidate', candidate_id
from {{ ref('int_call_first_candidates') }}
where (profile_ready or map_ready)
  and (call_first_profile_eligible or call_first_map_eligible or call_first_map_ready)
union all
select 'published_candidate', church_id::text
from {{ ref('int_published_call_first_readiness') }}
where visit_ready and (call_first_eligible or call_first)
