-- Joins must not multiply rows: dim_church has exactly one row per directory record,
-- stg_churches and stg_published_candidates do not overlap, and the national funnel
-- adds up to every church on the site (directory + published new congregations).
select 'dim_church' as check_name
where (select count(*) from {{ ref('dim_church') }}) <> (select count(*) from {{ ref('stg_churches') }})
union all
select 'known_church_ids_overlap'
where (select count(*) from {{ ref('int_known_church_ids') }})
   <> (select count(*) from {{ ref('stg_churches') }})
    + (select count(*) from {{ ref('stg_published_candidates') }})
union all
select 'coverage_national'
where (select sum(records) from {{ ref('mart_coverage_snapshot') }} where geo_scope = 'national')
   <> (select count(*) from {{ ref('int_known_church_ids') }})
