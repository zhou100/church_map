-- A candidate matched against the directory or a published Muse row is set aside
-- before mart_new_congregations (see mart_new_congregation_directory_matches); this
-- guards that none of those rows leaks back into the mart.
select n.candidate_id
from {{ ref('mart_new_congregations') }} n
join {{ ref('mart_new_congregation_directory_matches') }} m using (candidate_id)
