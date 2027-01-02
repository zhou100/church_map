-- Grain: one congregation Muse found that the directory lacks, ready for the map
-- (map_ready: a complete profile on evidence that holds up, and a Census pin of its
-- current address). scripts/publish_verified.py inserts it with source = 'muse' and
-- external_id = candidate_id, or updates the row a previous run inserted.
with base as (
select
    n.candidate_id                                                   as external_id,
    n.candidate_name                                                 as name,
    c.denomination_stated                                            as denomination,
    n.display_street_address                                         as address,
    n.city,
    n.state,
    n.display_zip                                                    as zip_code,
    n.latitude,
    n.longitude,
    c.address_source_url,
    c.address_source_type,
    n.display_phone                                                  as phone,
    case when n.display_phone is not null then c.phone_source_url end  as phone_source_url,
    case when n.display_phone is not null then c.phone_source_type end as phone_source_type,
    n.display_service_times                                          as service_times,
    case when n.display_service_times is not null then n.service_languages end   as service_languages,
    case when n.display_service_times is not null then c.service_source_url end  as service_source_url,
    case when n.display_service_times is not null then c.service_source_type end as service_source_type,
    n.display_kids_program                                           as kids_program,
    case when n.display_kids_program is not null then c.kids_source_url end  as kids_source_url,
    case when n.display_kids_program is not null then c.kids_source_type end as kids_source_type,
    n.verified_website                                               as website,
    c.url_evidence,
    n.verified_website is not null                                   as website_verified,
    c.match_confidence,
    n.facebook_page_url                                              as facebook_url,
    case
        when coalesce(g.keep_visit_ready, false) then 'visit_ready'::text
        when pub.candidate_id is not null then
            case
                when coalesce(pr.visit_ready, false) then 'visit_ready'::text
                when coalesce(pcf.call_first, false) or coalesce(cg.keep_call_first, false) then 'call_first'::text
            end
        when coalesce(ds.scope_status, 'in_scope') in ('in_scope', 'in_scope_labeled')
             and coalesce(n.map_ready, false)
{% if var('visit_ready_coverage', 'national') == 'california_only' %}
             and upper(coalesce(n.state, '')) = 'CA'
{% endif %}
             and n.latitude between -15 and 72
             and (n.longitude between -180 and -64 or n.longitude between 144 and 180)
             and not (n.latitude = 0 and n.longitude = 0)
        then 'visit_ready'::text
        when coalesce(ds.scope_status, 'in_scope') in ('in_scope', 'in_scope_labeled')
             and coalesce(cf.call_first_map_ready, false)
{% if var('visit_ready_coverage', 'national') == 'california_only' %}
             and upper(coalesce(n.state, '')) = 'CA'
{% endif %}
        then 'call_first'::text
    end as readiness_status,
    case when n.map_ready then c.status_source_url end               as status_source_url,
    case when n.map_ready then c.status_source_type end              as status_source_type,
    c.checked_at,
    c.status_checked_at,
    c.address_checked_at,
    c.phone_checked_at,
    c.service_checked_at,
    c.kids_checked_at,
    c.website_checked_at,
    c.facebook_checked_at
from {{ ref('mart_new_congregations') }} n
join {{ ref('stg_muse_candidates') }} c using (candidate_id)
left join {{ ref('int_call_first_candidates') }} cf using (candidate_id)
left join {{ ref('int_published_candidate_readiness') }} pr using (candidate_id)
left join {{ ref('int_published_call_first_readiness') }} pcf using (candidate_id)
left join {{ ref('int_readiness_grace') }} g
    on g.subject_type = 'candidate' and g.subject_id = c.candidate_id
left join {{ ref('int_call_first_grace') }} cg
    on cg.subject_type = 'candidate' and cg.subject_id = c.candidate_id
left join {{ ref('stg_published_candidates') }} pub using (candidate_id)
left join {{ ref('denomination_scope') }} ds
    on ds.denomination_key = lower(coalesce(pub.denomination, c.denomination_stated))
left join {{ ref('stg_reviewed_holds') }} h on h.church_id = pub.church_id
left join {{ ref('stg_reviewed_candidate_holds') }} hc on hc.candidate_id = n.candidate_id
where hc.candidate_id is null
  and (n.map_ready or coalesce(cf.call_first_map_ready, false) or coalesce(cg.keep_call_first, false))
  and h.church_id is null

)
select * from base
union all
select
    p.candidate_id,
    null, null, null, null, null, null, null, null,
    null, null, null, null, null, null, null, null, null,
    null, null, null, null, null, null, null, null,
    case
        when coalesce(g.keep_visit_ready, false) or coalesce(pr.visit_ready, false) then 'visit_ready'::text
        when coalesce(pcf.call_first, false) or coalesce(cg.keep_call_first, false) then 'call_first'::text
    end,
    null, null, null, null, null, null, null, null, null, null
from {{ ref('stg_published_candidates') }} p
left join {{ ref('int_readiness_grace') }} g
    on g.subject_type = 'candidate' and g.subject_id = p.candidate_id
left join {{ ref('int_call_first_grace') }} cg
    on cg.subject_type = 'candidate' and cg.subject_id = p.candidate_id
left join {{ ref('int_published_candidate_readiness') }} pr using (candidate_id)
left join {{ ref('int_published_call_first_readiness') }} pcf using (candidate_id)
left join {{ ref('stg_reviewed_holds') }} h on h.church_id = p.church_id
left join {{ ref('stg_reviewed_candidate_holds') }} hc on hc.candidate_id = p.candidate_id
where hc.candidate_id is null
  and (coalesce(pr.visit_ready, false)
       or coalesce(pcf.call_first, false)
       or coalesce(g.keep_visit_ready, false)
       or coalesce(cg.keep_call_first, false))
  and p.published_street is not null and p.latitude is not null and p.longitude is not null
  and h.church_id is null
  and not exists (select 1 from base b where b.external_id = p.candidate_id)
