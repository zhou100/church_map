-- Grain: stated service language x city x origin (directory church / new congregation).
-- Cold-start question: where can someone actually find a service in their language?
-- Languages count only as the congregation states them (N5); no inference from names.
with directory as (
    select r.church_id::text as subject_id, 'directory' as origin, coalesce(m.city, c.city) as city,
           m.service_languages, r.verified_active as active, r.service_displayable, r.kids_displayable,
           coalesce(rs.readiness_status = 'visit_ready', false) as ready
    from {{ ref('int_location_readiness') }} r
    join {{ ref('stg_muse_results') }} m using (church_id)
    join {{ ref('stg_churches') }} c using (church_id)
    left join {{ ref('stg_readiness_status') }} rs using (church_id)
    where r.is_in_scope and m.service_languages is not null
),
new_congregations as (
    -- Match-set-aside candidates are duplicates, not new congregations.
    -- ready counts only published new congregations that meet the same
    -- visit_ready rules as directory churches (never unpublished candidates).
    select c.candidate_id, 'new_congregation', c.city, c.service_languages, c.verified_active,
           c.service_displayable, c.kids_displayable,
           coalesce(rs.readiness_status = 'visit_ready', false) as ready
    from {{ ref('int_candidate_readiness') }} c
    left join {{ ref('int_published_candidate_readiness') }} p using (candidate_id)
    left join {{ ref('stg_readiness_status') }} rs on rs.church_id = p.church_id
    where c.is_new_congregation and c.service_languages is not null
      and not exists (
          select 1
          from {{ ref('mart_new_congregation_directory_matches') }} m
          where m.candidate_id = c.candidate_id
      )
),
exploded as (
    select subject_id, origin, city, btrim(lang) as language, active, service_displayable, kids_displayable, ready
    from (select * from directory union all select * from new_congregations) u,
         regexp_split_to_table(u.service_languages, ';') as lang
)
select
    language,
    city,
    origin,
    count(*)                                         as congregations,
    count(*) filter (where active)                   as active,
    count(*) filter (where service_displayable)      as with_shown_service_times,
    count(*) filter (where kids_displayable)         as with_shown_kids_program,
    count(*) filter (where ready)                    as ready,
    -- ready follows the published site label for both directory and published new congregations.
    '{{ var("visit_ready_coverage") }}'::text        as visit_ready_coverage
from exploded
where language <> ''
group by 1, 2, 3
