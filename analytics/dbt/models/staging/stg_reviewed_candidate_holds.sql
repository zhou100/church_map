-- Grain: one reviewed candidate_id held before any new-congregation insert.
-- These candidates stay out of int_new_congregations / mart_publish_new.
select candidate_id::text as candidate_id
from {{ ref('reviewed_candidate_holds') }}
