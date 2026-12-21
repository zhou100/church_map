-- Grain: one reviewed hold per church_id. Held churches leave the directory
-- marts entirely so they cannot count as visit_ready/call_first, cannot be
-- proposed by the publication gate, and do not re-propose reviewed fill fixes.
select church_id
from {{ ref('reviewed_holds') }}
