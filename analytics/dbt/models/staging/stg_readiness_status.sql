-- Grain: one row per production church. The published readiness label from the
-- sanitized snapshot, not a re-derivation from the research marts. Public
-- counts use this text so manual review exclusions are reflected exactly.
select
    church_id,
    nullif(btrim(readiness_status), '')                      as readiness_status
from {{ source('raw', 'churches') }}
