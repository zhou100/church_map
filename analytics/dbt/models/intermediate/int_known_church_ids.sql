-- Grain: one church_id analytics can resolve: a directory record (stg_churches) or
-- a congregation already published from Muse (stg_published_candidates). The sets
-- are disjoint because stg_churches excludes source = 'muse' (#80).
-- A Muse return may legitimately cite either one as a possible match: WP0327-150
-- points at 134649, a published Muse church, not a directory row.
select church_id
from {{ ref('stg_churches') }}
union
select church_id
from {{ ref('stg_published_candidates') }}
