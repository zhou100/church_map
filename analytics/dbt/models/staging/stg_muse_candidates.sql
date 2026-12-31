-- Grain: one congregation Muse found outside the directory (v2 A/B and v3 tasks unified).
with candidates as (
    select * from {{ ref('muse_candidates') }}
),
published as (
    -- Congregations scripts/publish_verified.py inserted from Muse. A possible match
    -- may name one of these church_ids, not only a directory church (WP0327-150).
    select church_id, candidate_id from {{ ref('stg_published_candidates') }}
)
select
    candidates.candidate_id,
    task,
    format,
    candidate_name,
    nullif(current_name_native, '')                          as current_name_native,
    nullif(denomination_stated, '')                          as denomination_stated,
    nullif(city, '')                                         as city,
    nullif(state, '')                                        as state,
    nullif(zip, '')                                          as zip,
    nullif(official_url, '')                                 as official_url,
    nullif(url_evidence, '')                                 as url_evidence,
    nullif(facebook_page_url, '')                            as facebook_page_url,
    nullif(fb_page_evidence, '')                             as fb_page_evidence,
    fb_last_post_date,
    nullif(status, '')                                       as muse_status,
    nullif(status_source_type, '')                           as status_source_type,
    nullif(status_source_url, '')                            as status_source_url,
    nullif(street_address, '')                               as street_address,
    nullif(address_source_type, '')                          as address_source_type,
    nullif(address_source_url, '')                           as address_source_url,
    nullif(address_is_worship_location, '')                  as address_is_worship_location,
    host_church_id,
    nullif(host_venue_name, '')                              as host_venue_name,
    nullif(phone, '')                                        as phone,
    nullif(phone_source_type, '')                            as phone_source_type,
    nullif(phone_source_url, '')                             as phone_source_url,
    nullif(service_times_verbatim, '')                       as service_times,
    nullif(service_languages, '')                            as service_languages,
    nullif(service_source_type, '')                          as service_source_type,
    nullif(service_source_url, '')                           as service_source_url,
    nullif(kids_program_verbatim, '')                        as kids_program,
    nullif(kids_source_type, '')                             as kids_source_type,
    nullif(kids_source_url, '')                              as kids_source_url,
    possible_match_church_id,
    nullif(possible_match_candidate_id, '')                  as possible_match_candidate_id,
    -- A possible match that names a published Muse row resolves to the candidate it
    -- was published from, so the duplicate stays tied to that candidate, not a copy.
    published.candidate_id                                   as possible_match_published_candidate_id,
    duplicate_of_church_id,
    nullif(match_confidence, '')                             as match_confidence,
    found_via,
    personal_phone_withheld,
    coalesce(notes_conflict, false)                          as notes_conflict,
    website_live_verified,
    checked_at,
    status_checked_at,
    address_checked_at,
    phone_checked_at,
    service_checked_at,
    kids_checked_at,
    website_checked_at,
    facebook_checked_at,
    checked_at_reliable,
    coalesce(call_first_note_blocked, false)                 as call_first_note_blocked,
    coalesce(call_first_pre2023_stale, false)                as call_first_pre2023_stale,
    coalesce(call_first_live_verified, false)                as call_first_live_verified,
    call_first_live_checked_at,
    last_pass,
    source_file,
    -- New = not a duplicate and not an enrichment of something already known.
    duplicate_of_church_id is null
        and possible_match_church_id is null
        and nullif(possible_match_candidate_id, '') is null
        and published.candidate_id is null                       as is_new_congregation
from candidates
left join published
    on candidates.possible_match_church_id = published.church_id
