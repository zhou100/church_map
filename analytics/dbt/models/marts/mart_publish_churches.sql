-- Grain: one directory church that scripts/publish_verified.py writes to production.
-- Only facts that pass the display rule (dim_church), each with the page it came
-- from; a NULL value means "write nothing" (the publisher never blanks a field).
--   * scope: every church whose D-1 status isn't plain in_scope (the API hides
--     out_of_scope, not_a_congregation and duplicate; in_scope_labeled shows its
--     tradition label; pending is shown on the site until ruled out, but is not
--     yet eligible for published facts);
--   * facts: only for in-scope and in-scope-labeled churches, never pending;
--   * pin: a usable Census pin replaces the directory pin only where Muse saw the pin
--     at a different place and the new point is more than 50 m away (plan B2).
with d as (
    select * from {{ ref('dim_church') }}
),
m as (
    select church_id, address_source_url, phone_source_url, service_source_url, kids_source_url,
           phone_source_type, service_source_type, kids_source_type, url_evidence,
           status_source_url, status_source_type,
           status_checked_at, address_checked_at, phone_checked_at,
           service_checked_at, kids_checked_at, website_checked_at, facebook_checked_at
    from {{ ref('stg_muse_results') }}
),
r as (
    select church_id, pin_check, visit_ready from {{ ref('int_location_readiness') }}
),
cf as (
    select church_id, readiness_status from {{ ref('int_call_first_readiness') }}
),
keep as (
    select church_id, keep_visit_ready
    from {{ ref('int_readiness_grace') }}
    where subject_type = 'church'
),
cf_keep as (
    select church_id, keep_call_first
    from {{ ref('int_call_first_grace') }}
    where subject_type = 'church'
),
holds as (
    select church_id from {{ ref('stg_reviewed_holds') }}
),
facts as (
    select
        d.church_id,
        nullif(d.scope_status, 'in_scope')                                  as scope_status,
        d.display_tradition,
        case
            when d.scope_status in ('in_scope', 'in_scope_labeled')
                 and (coalesce(r.visit_ready, false) or coalesce(k.keep_visit_ready, false))
            then 'visit_ready'
            when d.scope_status in ('in_scope', 'in_scope_labeled')
                 and (cf.readiness_status = 'call_first' or coalesce(ck.keep_call_first, false))
            then 'call_first'
        end as readiness_status,
        d.scope_status in ('in_scope', 'in_scope_labeled')                  as in_scope,
        d.display_street_address                                            as address,
        d.display_city                                                      as city,
        d.display_state                                                     as state,
        d.display_zip                                                       as zip_code,
        m.address_source_url,
        d.address_source_type,
        d.display_phone                                                     as phone,
        m.phone_source_url,
        case when d.display_phone is not null then m.phone_source_type end  as phone_source_type,
        d.display_service_times                                             as service_times,
        case when d.service_displayable then d.service_languages end        as service_languages,
        m.service_source_url,
        case when d.service_displayable then m.service_source_type end      as service_source_type,
        d.display_kids_program                                              as kids_program,
        m.kids_source_url,
        case when d.kids_displayable then m.kids_source_type end            as kids_source_type,
        d.verified_website                                                  as website,
        m.url_evidence,
        d.website_confirmed                                             as website_verified,
        d.directory_city,
        d.muse_city,
        d.match_confidence,
        d.notes_conflict,
        d.geocode_match_type,
        d.proposed_pin_usable,
        d.proposed_pin_moves_m,
        d.pin_correction_safe,
        r.pin_check,
        d.facebook_page_url                                                 as facebook_url,
        -- Proposal 2: emit every usable Census pin more than 50 m away, except
        -- when Muse checked the pin and the move is <= 1,000 m (a building pin
        -- can be better than the Census street interpolation). The publish gate
        -- auto-approves guarded <= 5 km same-city Exact corrections and holds
        -- larger moves for review.
        case when d.proposed_pin_usable and coalesce(d.proposed_pin_moves_m, 0) > 50
                  and not (coalesce(r.pin_check, '') = 'matches'
                           and coalesce(d.proposed_pin_moves_m, 0) <= 1000)
             then d.proposed_latitude end                                   as latitude,
        case when d.proposed_pin_usable and coalesce(d.proposed_pin_moves_m, 0) > 50
                  and not (coalesce(r.pin_check, '') = 'matches'
                           and coalesce(d.proposed_pin_moves_m, 0) <= 1000)
             then d.proposed_longitude end                                  as longitude,
        d.muse_checked_at                                                   as checked_at,
        m.status_checked_at, m.address_checked_at, m.phone_checked_at,
        m.service_checked_at, m.kids_checked_at, m.website_checked_at, m.facebook_checked_at
    from d
    left join m using (church_id)
    left join r using (church_id)
    left join cf using (church_id)
    left join keep k using (church_id)
    left join cf_keep ck using (church_id)
)
select
    church_id, scope_status, display_tradition,
    case when in_scope then readiness_status end     as readiness_status,
    case when in_scope then address end              as address,
    case when in_scope and address is not null then city end   as city,
    case when in_scope and address is not null then state end  as state,
    case when in_scope then zip_code end             as zip_code,
    case when in_scope and address is not null then address_source_url end  as address_source_url,
    case when in_scope and address is not null then address_source_type end as address_source_type,
    case when in_scope then phone end                as phone,
    case when in_scope and phone is not null then phone_source_url end      as phone_source_url,
    case when in_scope then phone_source_type end    as phone_source_type,
    case when in_scope then service_times end        as service_times,
    case when in_scope and service_times is not null then service_languages end as service_languages,
    case when in_scope and service_times is not null then service_source_url end as service_source_url,
    case when in_scope and service_times is not null then service_source_type end as service_source_type,
    case when in_scope then kids_program end         as kids_program,
    case when in_scope and kids_program is not null then kids_source_url end as kids_source_url,
    case when in_scope then kids_source_type end     as kids_source_type,
    case when in_scope then website end              as website,
    case when in_scope then facebook_url end         as facebook_url,
    case when in_scope then latitude end             as latitude,
    case when in_scope then longitude end            as longitude,
    checked_at,
    case when in_scope then status_checked_at end                            as status_checked_at,
    case when in_scope and address is not null then address_checked_at end   as address_checked_at,
    case when in_scope and phone is not null then phone_checked_at end       as phone_checked_at,
    case when in_scope and service_times is not null then service_checked_at end as service_checked_at,
    case when in_scope and kids_program is not null then kids_checked_at end as kids_checked_at,
    case when in_scope and website is not null then website_checked_at end   as website_checked_at,
    case when in_scope and facebook_url is not null then facebook_checked_at end as facebook_checked_at,
    url_evidence, website_verified, directory_city, muse_city, match_confidence, notes_conflict,
    geocode_match_type, proposed_pin_usable, proposed_pin_moves_m, pin_correction_safe, pin_check
from facts
where not exists (select 1 from holds where holds.church_id = facts.church_id)
  and (scope_status is not null
   or (in_scope and coalesce(address, phone, service_times, kids_program, website, facebook_url) is not null)
   or (in_scope and latitude is not null)
   or (in_scope and readiness_status is not null))
