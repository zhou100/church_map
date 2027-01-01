-- A new congregation insert needs its address and coordinates; an already
-- published congregation may appear as a label-only row (NULL facts are never
-- written by the publisher).
select m.external_id
from {{ ref('mart_publish_new') }} m
where (m.address is null or m.latitude is null or m.longitude is null)
  and not exists (
      select 1 from {{ ref('stg_published_candidates') }} p
       where p.candidate_id = m.external_id
  )
