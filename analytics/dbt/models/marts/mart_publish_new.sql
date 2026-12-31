-- Grain: one congregation Muse found that the directory lacks, ready for the map
-- (map_ready: a complete profile on evidence that holds up, and a Census pin of its
-- current address). scripts/publish_verified.py inserts it with source = 'muse' and
-- external_id = candidate_id, or updates the row a previous run inserted.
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
    cf.readiness_status,
    case when n.map_ready then c.status_source_url end               as status_source_url,
    case when n.map_ready then c.status_source_type end              as status_source_type,
    c.checked_at,
    c.status_checked_at,
    c.address_checked_at,
    c.phone_checked_at,
    c.service_checked_at,
    c.kids_checked_at,
    c.website_checked_at
from {{ ref('mart_new_congregations') }} n
join {{ ref('stg_muse_candidates') }} c using (candidate_id)
left join {{ ref('int_call_first_candidates') }} cf using (candidate_id)
left join {{ ref('stg_published_candidates') }} pub using (candidate_id)
left join {{ ref('stg_reviewed_holds') }} h on h.church_id = pub.church_id
where (n.map_ready or coalesce(cf.call_first_map_ready, false))
  and h.church_id is null
