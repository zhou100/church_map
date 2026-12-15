-- Grain: one congregation Muse found that the directory lacks (duplicates and
-- enrichments of known congregations excluded). map_ready = profile_ready plus a
-- Census pin for its current address.
--
-- A candidate matched against the directory or a published Muse row is set aside
-- here (see mart_new_congregation_directory_matches) and never published as new;
-- the remaining candidates continue through the build.
select n.*
from {{ ref('int_new_congregations') }} n
where not exists (
    select 1
    from {{ ref('mart_new_congregation_directory_matches') }} m
    where m.candidate_id = n.candidate_id
)
