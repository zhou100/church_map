{{ config(materialized='table') }}
-- Grain: one subject (directory church or Muse candidate) with the address that
-- the next publication plan would write and its post-write effective fields.
-- S1: label rules judge the planned row, not the stale pre-write row.
-- S6: an address write is blocked when its post-write state does not fit the
-- ZIP prefix or its city and ZIP belong to different states.
with asof as (
    select '{{ var("as_of_date") }}'::date as as_of_date
),
church_checks as (
    select subject_id::bigint as church_id,
           bool_or(fact_group = 'status'  and is_verified) as status_source_verified,
           bool_or(fact_group = 'address' and is_verified) as address_source_verified
    from {{ ref('stg_source_checks') }}
    where subject_type = 'church'
    group by 1
),
church_holds as (
    select church_id, bool_or(field = 'street_address') as hold_address
    from {{ ref('fact_holds') }}
    group by 1
),
cand_checks as (
    select subject_id as candidate_id,
           bool_or(fact_group = 'status'  and is_verified) as status_source_verified,
           bool_or(fact_group = 'address' and is_verified) as address_source_verified
    from {{ ref('stg_source_checks') }}
    where subject_type = 'candidate'
    group by 1
),
geos as (
    select subject_type, subject_id,
           substring(matched_address from ', ([A-Z]{2}), [0-9]{5}') as geocoded_state
    from {{ ref('stg_geocodes') }}
),
church_base as (
    select
        c.church_id,
        c.street_text as directory_street,
        c.city        as directory_city,
        c.state       as directory_state,
        c.zip         as directory_zip,
        c.osm_name    as directory_name,
        m.street_address as muse_street,
        m.city           as muse_city,
        m.state          as muse_state,
        m.zip            as muse_zip,
        m.official_url,
        m.status_source_type,
        m.status_source_url,
        m.address_source_type,
        m.address_source_url,
        coalesce(m.current_name, c.osm_name) as display_name,
        m.muse_status,
        coalesce(m.fb_last_post_date >= a.as_of_date - 365, false) as fb_page_fresh,
        coalesce(k.status_source_verified, false) as status_source_verified,
        coalesce(k.address_source_verified, false) as address_source_verified,
        coalesce(h.hold_address, false) as hold_address
    from {{ ref('stg_churches') }} c
    left join {{ ref('stg_muse_results') }} m using (church_id)
    left join church_checks k using (church_id)
    left join church_holds h using (church_id)
    cross join asof a
),
church_active as (
    select
        b.*,
        coalesce({{ displayable("muse_status = 'active'", 'status_source_type',
                                'status_source_verified', 'true', 'fb_page_fresh',
                                'false', 'status_source_url', 'display_name', 'official_url') }}, false)
            as verified_active
    from church_base b
),
church_display as (
    select
        'church'::text as subject_type,
        church_id::text as subject_id,
        church_id,
        null::text as candidate_id,
        directory_street, directory_city, directory_state, directory_zip,
        muse_street, muse_city, muse_state, muse_zip,
        {{ displayable('muse_street is not null', 'address_source_type',
                       'address_source_verified', 'verified_active', 'fb_page_fresh',
                       'hold_address', 'address_source_url', 'display_name', 'official_url') }}
            as address_displayable_initial
    from church_active
),
cand_base as (
    select
        c.candidate_id,
        p.church_id,
        p.published_street as directory_street,
        p.city             as directory_city,
        p.state            as directory_state,
        p.zip_code         as directory_zip,
        c.street_address   as muse_street,
        c.city             as muse_city,
        c.state            as muse_state,
        c.zip              as muse_zip,
        c.official_url,
        c.status_source_type,
        c.status_source_url,
        c.address_source_type,
        c.address_source_url,
        c.candidate_name as display_name,
        c.muse_status,
        coalesce(c.fb_last_post_date >= a.as_of_date - 365, false) as fb_page_fresh,
        coalesce(k.status_source_verified, false) as status_source_verified,
        coalesce(k.address_source_verified, false) as address_source_verified,
        false as hold_address
    from {{ ref('stg_muse_candidates') }} c
    left join {{ ref('stg_published_candidates') }} p using (candidate_id)
    left join cand_checks k using (candidate_id)
    cross join asof a
),
cand_active as (
    select
        b.*,
        coalesce({{ displayable("muse_status = 'active'", 'status_source_type',
                                'status_source_verified', 'true', 'fb_page_fresh',
                                'false', 'status_source_url', 'display_name', 'official_url') }}, false)
            as verified_active
    from cand_base b
),
cand_display as (
    select
        'candidate'::text as subject_type,
        candidate_id as subject_id,
        church_id,
        candidate_id,
        directory_street, directory_city, directory_state, directory_zip,
        muse_street, muse_city, muse_state, muse_zip,
        {{ displayable('muse_street is not null', 'address_source_type',
                       'address_source_verified', 'verified_active', 'fb_page_fresh',
                       'hold_address', 'address_source_url', 'display_name', 'official_url') }}
            as address_displayable_initial
    from cand_active
),
subjects as (
    select * from church_display
    union all
    select * from cand_display
),
attempted as (
    select
        s.*,
        coalesce(nullif(btrim(muse_street), ''), directory_street) as attempt_street,
        coalesce(nullif(btrim(muse_city), ''), directory_city)     as attempt_city,
        upper(coalesce(nullif(btrim(muse_state), ''), directory_state)) as attempt_state,
        coalesce(nullif(btrim(muse_zip), ''), directory_zip)       as attempt_zip,
        g.geocoded_state
    from subjects s
    left join geos g
        on g.subject_type = s.subject_type and g.subject_id = s.subject_id
),
checked as (
    select
        a.*,
        zs.states as zip_states,
        cs.states as city_states,
        case when zs.states is null then true
             else a.attempt_state = any(string_to_array(zs.states, ' '))
        end as state_zip_ok,
        case when cs.states is null or zs.states is null then true
             else string_to_array(cs.states, ' ') && string_to_array(zs.states, ' ')
        end as city_zip_ok,
        case when cs.states is null then true
             else a.attempt_state = any(string_to_array(cs.states, ' '))
        end as city_state_ok
    from attempted a
    left join {{ ref('stg_zip_state_prefixes') }} zs
        on zs.prefix = substr(a.attempt_zip, 1, 3)
    left join {{ ref('int_city_states') }} cs
        on cs.city_key = {{ place_name_key('a.attempt_city') }}
),
write_check as (
    select
        *,
        case
            when address_displayable_initial and subject_type = 'candidate' then
                directory_street is null
                or muse_street is distinct from directory_street
                or muse_city is distinct from directory_city
                or muse_state is distinct from directory_state
                or muse_zip is distinct from directory_zip
            when address_displayable_initial then
                coalesce(nullif(btrim(muse_street), ''), directory_street) is distinct from directory_street
                or coalesce(nullif(btrim(muse_city), ''), directory_city) is distinct from directory_city
                or (nullif(btrim(muse_state), '') is not null
                    and upper(btrim(muse_state)) is distinct from upper(directory_state))
                or coalesce(nullif(btrim(muse_zip), ''), directory_zip) is distinct from directory_zip
            else false
        end as address_write_needed
    from checked
),
validated as (
    select
        *,
        coalesce(address_write_needed and state_zip_ok and city_zip_ok, false) as address_write_ok,
        coalesce(address_write_needed and not (state_zip_ok and city_zip_ok), false) as address_write_invalid,
        coalesce(address_displayable_initial and not (address_write_needed
                 and not (state_zip_ok and city_zip_ok)), false) as address_displayable
    from write_check
)
select
    subject_type,
    subject_id,
    church_id,
    candidate_id,
    directory_street,
    directory_city,
    directory_state,
    directory_zip,
    muse_street,
    muse_city,
    muse_state,
    muse_zip,
    address_displayable_initial,
    address_write_needed,
    state_zip_ok,
    city_zip_ok,
    city_state_ok,
    address_write_ok,
    address_displayable,
    address_write_invalid,
    case when address_write_ok then attempt_street else directory_street end as effective_street,
    case when address_write_ok then attempt_city   else directory_city   end as effective_city,
    case when address_write_ok then attempt_state  else directory_state  end as effective_state,
    case when address_write_ok then attempt_zip    else directory_zip    end as effective_zip,
    case when address_write_ok then attempt_street is not null
         else directory_street is not null end                  as effective_street_present
from validated
