-- Grain: one church (one location per church until campus modeling, plan §11).
-- Combines directory flags, Muse verification, scope (D-1), personal-phone
-- removal (D-2, applied in seeds), Facebook display rules (D-3) and the
-- source re-check (macro displayable).
with c as (
    select * from {{ ref('stg_churches') }}
),
m as (
    select * from {{ ref('stg_muse_results') }}
),
s as (
    select * from {{ ref('int_scope') }}
),
holds as (
    select church_id,
           bool_or(field = 'street_address') as hold_address,
           bool_or(field = 'service_times')  as hold_service
    from {{ ref('fact_holds') }}
    group by 1
),
checks as (
    select subject_id::bigint as church_id,
           bool_or(fact_group = 'status'  and is_verified) as status_source_verified,
           bool_or(fact_group = 'address' and is_verified) as address_source_verified,
           bool_or(fact_group = 'phone'   and is_verified) as phone_source_verified,
           bool_or(fact_group = 'service' and is_verified) as service_source_verified,
           bool_or(fact_group = 'kids'    and is_verified) as kids_source_verified
    from {{ ref('stg_source_checks') }}
    where subject_type = 'church'
    group by 1
),
asof as (
    select '{{ var("as_of_date") }}'::date as as_of_date
),
pins as (
    select subject_id::bigint as church_id, pin_usable, latitude, longitude, distance_from_current_pin_m,
           match_type
    from {{ ref('int_geocodes') }}
    where subject_type = 'church'
),
joined as (
    select
        c.church_id,
        c.source,
        m.church_id is not null                                       as in_muse,
        m.muse_batch,
        coalesce(m.muse_batch in ('A_calibration', 'B_main'), false)  as in_muse_pilot,
        s.scope_status,
        -- pending is shown on the public site until ruled out, but is not yet
        -- eligible for published facts or visit-ready.
        s.scope_status in ('in_scope', 'in_scope_labeled')            as is_in_scope,
        c.street_text is not null                                     as has_street_text,
        c.has_house_number,
        c.has_google_address,
        (c.has_house_number or c.has_google_address)
            and c.city is not null and c.state is not null            as has_routable_directory_address,
        c.coords_ok,
        -- Coverage switch (#145): until national Census pins are re-run and reviewed
        -- (owner decision 2026-12-10, #124), a row outside California is outside the
        -- coverage, not "not ready". ``visit_ready_coverage`` and this gate move
        -- together with the dbt var so the label cannot contradict the count.
{% if var('visit_ready_coverage') == 'national' %}
        true                                                          as in_visit_ready_coverage,
{% else %}
        coalesce(upper(c.state) = 'CA', false)                        as in_visit_ready_coverage,
{% endif %}
        cl.church_id is not null                                      as in_repeated_cluster,
        m.muse_status,
        coalesce(m.current_name, c.osm_name)                          as display_name,
        m.official_url,
        m.status_source_url,
        m.address_source_url,
        m.phone_source_url,
        m.service_source_url,
        m.kids_source_url,
        -- Active only on evidence that holds up: the dated activity quote re-verified on
        -- the church's own page or its denomination's, or (D-3) the church's own Facebook
        -- Page with a post in the last 12 months. Muse's label alone is not enough: 78
        -- map-ready congregations had a quote our re-check could not find.
        coalesce({{ displayable("m.muse_status = 'active'", 'm.status_source_type',
                                  'coalesce(k.status_source_verified, false)', 'true',
                                  'coalesce(m.fb_last_post_date >= a.as_of_date - 365, false)',
                                  'false', 'm.status_source_url',
                                  'coalesce(m.current_name, c.osm_name)', 'm.official_url') }}, false)
                                                                         as verified_active,
        m.pin_check,
        c.city                                                         as directory_city,
        m.city                                                         as muse_city,
        m.match_confidence,
        coalesce(pin.match_type, '')                                   as geocode_match_type,
        -- Proposal 2: a usable Census pin may replace the directory pin when the move
        -- is <= 5 km in the same city, the Census match is Exact, confidence is high or
        -- medium, and the notes record no conflict or closure. Larger moves stay held.
        coalesce(pin.pin_usable, false)
            and pin.distance_from_current_pin_m is not null
            and pin.distance_from_current_pin_m <= 5000
            and coalesce(pin.match_type, '') = 'Exact'
            and coalesce(m.match_confidence, '') in ('high', 'medium')
            and c.city is not null and m.city is not null
            and lower(btrim(c.city)) = lower(btrim(m.city))
            and not coalesce(m.notes_conflict, false)                 as pin_correction_safe,
        m.address_is_worship_location,
        -- R6/R7 wrong-identity guard: Muse's official site disagrees with the
        -- directory's published site and its address also disagrees with the
        -- published address (e.g. two different churches with the same name).
        (
            c.website is not null and m.official_url is not null
            and {{ url_host('c.website') }} <> ''
            and {{ url_host('m.official_url') }} <> ''
            and {{ url_host('c.website') }} <> {{ url_host('m.official_url') }}
            and {{ street_name_key('c.street_text') }} <> {{ street_name_key('m.street_address') }}
        )                                                             as identity_conflict,
        coalesce(m.fb_last_post_date >= a.as_of_date - 365, false)    as fb_page_fresh,
        m.street_address is not null                                  as muse_has_address,
        m.address_source_type,
        m.phone is not null                                           as muse_has_phone,
        m.phone_source_type,
        m.service_times is not null                                   as muse_has_service,
        m.service_source_type,
        m.kids_program is not null                                    as muse_has_kids,
        m.kids_source_type,
        coalesce(h.hold_address, false)                               as hold_address,
        coalesce(h.hold_service, false)                               as hold_service,
        (
            c.street_text is not null
            and (
                c.has_house_number
                or (coalesce(c.has_google_address, false)
                    and (coalesce(m.pin_check, '') = 'matches'
                         or coalesce(pin.pin_usable, false)))
            )
        )                                                             as published_address_ok,
        coalesce(k.status_source_verified, false)                     as status_source_verified,
        coalesce(k.address_source_verified, false)                    as address_source_verified,
        coalesce(k.phone_source_verified, false)                      as phone_source_verified,
        coalesce(k.service_source_verified, false)                    as service_source_verified,
        coalesce(k.kids_source_verified, false)                       as kids_source_verified,
        m.url_evidence,
        coalesce(m.website_live_verified, false)                      as website_live_verified,
        m.facebook_page_url is not null and m.fb_page_evidence is not null as fb_page_linkable,
        -- A Census pin for the verified address: proposed only. How it replaces the
        -- directory pin is decided at publishing (geocode_and_publish_plan.md B2).
        coalesce(pin.pin_usable, false)                               as proposed_pin_usable,
        case when pin.pin_usable then pin.latitude end                as proposed_latitude,
        case when pin.pin_usable then pin.longitude end               as proposed_longitude,
        case when pin.pin_usable then pin.distance_from_current_pin_m end as proposed_pin_moves_m
    from c
    join s using (church_id)
    left join {{ ref('int_coordinate_clusters') }} cl on cl.church_id = c.church_id
    left join m on m.church_id = c.church_id
    left join holds h on h.church_id = c.church_id
    left join checks k on k.church_id = c.church_id
    left join pins pin on pin.church_id = c.church_id
    cross join asof a
),
website as (
    select
        j.*,
        j.official_url is not null
            and (coalesce(j.url_evidence, 'name_only') <> 'name_only'
                 or coalesce(j.website_live_verified, false)
                 or w.same_host) as website_verified,
        j.official_url is not null
            and (coalesce(j.url_evidence, 'name_only') <> 'name_only'
                 or coalesce(j.website_live_verified, false)) as website_confirmed
    from joined j
    cross join lateral (
        select
            {{ url_host('j.official_url') }} as official_host,
            {{ url_key('j.official_url') }} as official_key,
            {{ shared_url_host('j.official_url') }} as official_shared
    ) o
    cross join lateral (
        select
            bool_or(coalesce(v.verified, false) and o.official_host <> ''
                and o.official_host = {{ url_host('v.source_url') }}
                and (not o.official_shared
                     or o.official_key = {{ url_key('v.source_url') }})) as same_host
        from (values
            (j.status_source_verified, j.status_source_url),
            (j.address_source_verified, j.address_source_url),
            (j.phone_source_verified, j.phone_source_url),
            (j.service_source_verified, j.service_source_url),
            (j.kids_source_verified, j.kids_source_url)
        ) v(verified, source_url)
    ) w
),
rules as (
    select
        *,
        {{ displayable('muse_has_address', 'address_source_type', 'address_source_verified', 'verified_active', 'fb_page_fresh', 'hold_address', 'address_source_url', 'display_name', 'official_url') }} as address_displayable,
        {{ displayable('muse_has_phone',   'phone_source_type',   'phone_source_verified',   'verified_active', 'fb_page_fresh', 'false', 'phone_source_url', 'display_name', 'official_url') }} as phone_displayable,
        {{ displayable('muse_has_service', 'service_source_type', 'service_source_verified', 'verified_active', 'fb_page_fresh', 'hold_service', 'service_source_url', 'display_name', 'official_url') }} as service_displayable,
        {{ displayable('muse_has_kids',    'kids_source_type',    'kids_source_verified',    'verified_active', 'fb_page_fresh', 'false', 'kids_source_url', 'display_name', 'official_url') }} as kids_displayable
    from website
)
select
    r.*,
    '{{ var("visit_ready_coverage") }}'::text                         as visit_ready_coverage,
    in_visit_ready_coverage
        and is_in_scope
        and verified_active
        and address_displayable
        and published_address_ok
        and not identity_conflict
        -- The address must be where they meet. "no" (office, mailing) and "unknown"
        -- stay contact addresses: shown on the profile, not offered as a place to visit.
        and coalesce(address_is_worship_location, '') = 'yes'
        and coords_ok
        -- pin_check='off' says the directory pin is off, but a usable Census pin
        -- for the verified address supersedes it. Without that pin the row stays
        -- out; and any proposed pin more than 1,000 m from the current pin is
        -- still withheld, so a far-away pin is never offered for a visit.
        and (coalesce(pin_check, 'unknown') <> 'off' or coalesce(proposed_pin_usable, false))
        -- A usable Census pin more than 1,000 m away means the directory pin is
        -- too far from the verified worship location to offer for a visit. An
        -- accepted correction is published through the gate; the church becomes
        -- visit-ready only after the corrected pin is in production and the next
        -- snapshot, when the move is no longer > 1,000 m.
        and coalesce(proposed_pin_moves_m, 0) <= 1000
        and (website_verified or (fb_page_linkable and fb_page_fresh) or phone_displayable)
        and rh.church_id is null
                                                                      as visit_ready
from rules r
left join {{ ref('stg_reviewed_holds') }} rh using (church_id)
