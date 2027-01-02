-- Grain: one geocoded subject (church or candidate). A pin counts only while the
-- record still has the address it was geocoded from: a pin for 100 Main St says
-- nothing about 200 Main St, so a later correction needs a new geocode. Street
-- punctuation/suffix/direction spelling is normalized (St/Street, Ave/Avenue,
-- N/North, ...), but house number, street name and city or ZIP must agree.
-- Distance is always computed now from the present production pin, never read
-- from a stored old distance.
with g as (
    select * from {{ ref('stg_geocodes') }}
),
current_address as (
    select 'candidate' as subject_type,
           c.candidate_id as subject_id,
           coalesce(p.published_street, c.street_address) as street_address,
           coalesce(p.city, c.city) as city,
           coalesce(p.zip_code, c.zip) as zip,
           p.latitude as current_lat,
           p.longitude as current_lon
    from {{ ref('stg_muse_candidates') }} c
    left join {{ ref('stg_published_candidates') }} p using (candidate_id)
    union all
    select 'church', c.church_id::text, c.street_text, c.city, c.zip,
           c.latitude, c.longitude
    from {{ ref('stg_churches') }} c
),
planned_address as (
    -- S1/S3: the address that will be published after the plan's writes. A pin
    -- for this street is used for label distance judgments even when the current
    -- production address differs; it does not by itself create a new pin plan.
    select 'candidate' as subject_type,
           c.candidate_id as subject_id,
           coalesce(pa.effective_street, p.published_street, c.street_address) as street_address,
           coalesce(pa.effective_city, p.city, c.city) as city,
           coalesce(pa.effective_zip, p.zip_code, c.zip) as zip,
           p.latitude as current_lat,
           p.longitude as current_lon
    from {{ ref('stg_muse_candidates') }} c
    left join {{ ref('stg_published_candidates') }} p using (candidate_id)
    left join {{ ref('int_planned_address') }} pa
        on pa.subject_type = 'candidate' and pa.subject_id = c.candidate_id
    union all
    select 'church', c.church_id::text,
           coalesce(pa.effective_street, c.street_text),
           coalesce(pa.effective_city, c.city),
           coalesce(pa.effective_zip, c.zip),
           c.latitude, c.longitude
    from {{ ref('stg_churches') }} c
    left join {{ ref('int_planned_address') }} pa
        on pa.subject_type = 'church' and pa.subject_id = c.church_id::text
),
normalized as (
    select
        g.*,
        a.street_address,
        a.current_lat,
        a.current_lon,
        pl.street_address as planned_street,
        pl.current_lat as planned_current_lat,
        pl.current_lon as planned_current_lon,
        {{ street_key('g.geocoded_street') }}                        as geocoded_street_key,
        {{ street_key('a.street_address') }}                         as current_street_key,
        {{ street_key('pl.street_address') }}                        as planned_street_key,
        {{ city_key('g.geocoded_city') }}                            as geocoded_city_key,
        {{ city_key('a.city') }}                                     as current_city_key,
        {{ city_key('pl.city') }}                                    as planned_city_key,
        {{ zip_key('g.geocoded_zip') }}                              as geocoded_zip_key,
        {{ zip_key('a.zip') }}                                       as current_zip_key,
        {{ zip_key('pl.zip') }}                                      as planned_zip_key
    from g
    left join current_address a using (subject_type, subject_id)
    left join planned_address pl using (subject_type, subject_id)
)
select
    geo_id,
    subject_type,
    subject_id,
    geocode_status,
    latitude,
    longitude,
    match_type,
    matched_address,
    tiger_line_id,
    case
        when latitude is not null and longitude is not null
             and current_lat is not null and current_lon is not null
        then 6371000.0 * 2 * asin(sqrt(least(1.0,
             power(sin(radians((latitude - current_lat) / 2.0)), 2)
             + cos(radians(current_lat)) * cos(radians(latitude))
               * power(sin(radians((longitude - current_lon) / 2.0)), 2))))
    end                                                                 as distance_from_current_pin_m,
    case
        when latitude is not null and longitude is not null
             and planned_current_lat is not null and planned_current_lon is not null
        then 6371000.0 * 2 * asin(sqrt(least(1.0,
             power(sin(radians((latitude - planned_current_lat) / 2.0)), 2)
             + cos(radians(planned_current_lat)) * cos(radians(latitude))
               * power(sin(radians((longitude - planned_current_lon) / 2.0)), 2))))
    end                                                                 as planned_distance_from_current_pin_m,
    geocoded_at,
    geocoded_street,
    geocoded_city,
    geocoded_zip,
    input_sha256,
    street_address                                                      as current_street,
    (
        geocoded_street_key <> ''
        and geocoded_street_key = current_street_key
        and (
            (geocoded_zip_key <> '' and geocoded_zip_key = current_zip_key)
            or (geocoded_city_key <> '' and geocoded_city_key = current_city_key)
        )
    )                                                                   as address_unchanged,
    geocode_status = 'ok'
        and latitude is not null and longitude is not null
        and geocoded_street_key <> ''
        and geocoded_street_key = current_street_key
        and (
            (geocoded_zip_key <> '' and geocoded_zip_key = current_zip_key)
            or (geocoded_city_key <> '' and geocoded_city_key = current_city_key)
        )                                                               as pin_usable,
    (
        geocoded_street_key <> ''
        and geocoded_street_key = planned_street_key
        and (
            (geocoded_zip_key <> '' and geocoded_zip_key = planned_zip_key)
            or (geocoded_city_key <> '' and geocoded_city_key = planned_city_key)
        )
    )                                                                   as planned_address_unchanged,
    geocode_status = 'ok'
        and latitude is not null and longitude is not null
        and geocoded_street_key <> ''
        and geocoded_street_key = planned_street_key
        and (
            (geocoded_zip_key <> '' and geocoded_zip_key = planned_zip_key)
            or (geocoded_city_key <> '' and geocoded_city_key = planned_city_key)
        )                                                               as planned_pin_usable
from normalized
