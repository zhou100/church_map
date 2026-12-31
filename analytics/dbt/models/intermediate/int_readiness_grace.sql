-- Grace / keep policy for an existing site readiness label.
--
-- The site label is kept when a status/address/phone/pin check failed for a
-- technical reason (or its proof is old) and the row is still within the
-- 60-day keep window, or when the only missing visit-ready condition is an
-- unconfirmed worship-location answer. Manually confirmed active rows whose
-- status is still unresolved/blank keep their existing label too. The grace is
-- anchored to the latest failed check date (or the research/as-of date when no
-- check row exists yet), so it expires 60 days later. Positive disqualifiers
-- (hidden scope, closed, pin off without a usable Census pin, or a pin move
-- > 1 km) never keep it.
with asof as (
    select '{{ var("as_of_date") }}'::date as as_of_date
),
latest_checks as (
    select distinct on (subject_type, subject_id, fact_group)
        subject_type,
        subject_id,
        fact_group,
        verdict,
        is_verified,
        checked_at
    from {{ ref('stg_source_checks') }}
    order by subject_type, subject_id, fact_group, checked_at desc
),
checks as (
    select
        subject_type,
        subject_id,
        bool_or(fact_group = 'status' and is_verified)  as status_verified,
        bool_or(fact_group = 'address' and is_verified) as address_verified,
        bool_or(fact_group = 'phone' and is_verified)   as phone_verified,
        max(case when fact_group = 'status'  and not coalesce(is_verified, false) then checked_at end) as status_failed_at,
        max(case when fact_group = 'address' and not coalesce(is_verified, false) then checked_at end) as address_failed_at,
        max(case when fact_group = 'phone'   and not coalesce(is_verified, false) then checked_at end) as phone_failed_at
    from latest_checks
    group by 1, 2
),
holds as (
    select church_id from {{ ref('stg_reviewed_holds') }}
),
directory as (
    select
        'church'::text as subject_type,
        c.church_id::text as subject_id,
        c.church_id,
        coalesce(rs.readiness_status, '') as current_status,
        m.muse_status,
        m.status_source_type,
        m.address_source_type,
        m.street_address,
        m.phone,
        m.phone_source_type,
        m.address_is_worship_location,
        m.checked_at,
        r.in_visit_ready_coverage,
        r.is_in_scope,
        r.verified_active,
        r.address_displayable,
        r.coords_ok,
        r.pin_check,
        r.proposed_pin_usable,
        r.proposed_pin_moves_m,
        null::boolean as pin_usable,
        r.phone_displayable,
        r.website_verified,
        r.fb_page_linkable,
        r.fb_page_fresh,
        h.church_id is not null as is_held,
        ck.status_verified,
        ck.address_verified,
        ck.phone_verified,
        ck.status_failed_at,
        ck.address_failed_at,
        ck.phone_failed_at,
        null::timestamptz as pin_failed_at
    from {{ ref('stg_churches') }} c
    join {{ ref('int_location_readiness') }} r using (church_id)
    left join {{ ref('stg_muse_results') }} m using (church_id)
    left join {{ ref('stg_readiness_status') }} rs using (church_id)
    left join checks ck
        on ck.subject_type = 'church' and ck.subject_id = c.church_id::text
    left join holds h on h.church_id = c.church_id
),
candidates as (
    select
        'candidate'::text as subject_type,
        c.candidate_id as subject_id,
        p.church_id,
        coalesce(rs.readiness_status, '') as current_status,
        c.muse_status,
        c.status_source_type,
        c.address_source_type,
        c.street_address,
        c.phone,
        c.phone_source_type,
        c.address_is_worship_location,
        c.checked_at,
        pr.in_visit_ready_coverage,
        pr.is_in_scope,
        pr.verified_active,
        pr.address_displayable,
        pr.coords_ok,
        null::text as pin_check,
        null::boolean as proposed_pin_usable,
        pr.proposed_pin_moves_m,
        cr.pin_usable,
        cr.phone_displayable,
        cr.website_verified,
        cr.fb_page_linkable,
        cr.fb_page_fresh,
        h.church_id is not null as is_held,
        ck.status_verified,
        ck.address_verified,
        ck.phone_verified,
        ck.status_failed_at,
        ck.address_failed_at,
        ck.phone_failed_at,
        coalesce(gi.geocoded_at, c.checked_at, (select as_of_date from asof)::timestamptz) as pin_failed_at
    from {{ ref('stg_muse_candidates') }} c
    left join {{ ref('stg_published_candidates') }} p using (candidate_id)
    left join {{ ref('stg_readiness_status') }} rs on rs.church_id = p.church_id
    left join {{ ref('int_published_candidate_readiness') }} pr using (candidate_id)
    left join {{ ref('int_candidate_readiness') }} cr using (candidate_id)
    left join {{ ref('int_geocodes') }} gi
        on gi.subject_type = 'candidate' and gi.subject_id = c.candidate_id
    left join checks ck
        on ck.subject_type = 'candidate' and ck.subject_id = c.candidate_id
    left join holds h on h.church_id = p.church_id
),
unioned as (
    select
        d.*,
        greatest(
            coalesce(case when d.muse_status = 'active' and d.status_source_type is not null
                               and not coalesce(d.status_verified, false)
                          then coalesce(d.status_failed_at, d.checked_at, (select as_of_date from asof)::timestamptz) end, '1970-01-01'::timestamptz),
            coalesce(case when d.address_source_type is not null and d.street_address is not null
                               and not coalesce(d.address_verified, false)
                          then coalesce(d.address_failed_at, d.checked_at, (select as_of_date from asof)::timestamptz) end, '1970-01-01'::timestamptz),
            coalesce(case when d.phone is not null and d.phone_source_type is not null
                               and not coalesce(d.phone_verified, false)
                          then coalesce(d.phone_failed_at, d.checked_at, (select as_of_date from asof)::timestamptz) end, '1970-01-01'::timestamptz),
            coalesce(d.pin_failed_at, '1970-01-01'::timestamptz)
        ) as failure_at,
        (
            (d.muse_status = 'active' and d.status_source_type is not null and not coalesce(d.status_verified, false))
            or (d.address_source_type is not null and d.street_address is not null and not coalesce(d.address_verified, false))
            or (d.phone is not null and d.phone_source_type is not null and not coalesce(d.phone_verified, false))
            or (d.subject_type = 'candidate' and d.current_status = 'visit_ready' and not coalesce(d.pin_usable, true))
        ) as any_protected_failure,
        (
            d.current_status = 'visit_ready'
            and d.is_in_scope
            and coalesce(d.muse_status, '') <> 'closed'
            and not d.is_held
            and not (coalesce(d.pin_check, 'unknown') = 'off' and not coalesce(d.proposed_pin_usable, false))
            and coalesce(d.proposed_pin_moves_m, 0) <= 1000
            and coalesce(d.coords_ok, true)
        ) as base_keep_ok,
        (
            d.current_status = 'visit_ready'
            and coalesce(d.muse_status, '') in ('unresolved', '')
            and d.status_source_type is null
        ) as status_unresolved_keep,
        (
            d.current_status = 'visit_ready'
            and d.is_in_scope
            and d.verified_active
            and d.address_displayable
            and d.coords_ok
            and (d.subject_type = 'candidate' or d.in_visit_ready_coverage)
            and (
                (d.subject_type = 'candidate' and coalesce(d.pin_usable, false))
                or (d.subject_type = 'church'
                    and not (coalesce(d.pin_check, 'unknown') = 'off'
                             and not coalesce(d.proposed_pin_usable, false)))
            )
            and coalesce(d.proposed_pin_moves_m, 0) <= 1000
            and (d.website_verified or (d.fb_page_linkable and d.fb_page_fresh) or d.phone_displayable)
            and coalesce(d.address_is_worship_location, '') <> 'yes'
            and not d.is_held
            and coalesce(d.muse_status, '') <> 'closed'
        ) as worship_only_keep
    from (
        select directory.* from directory
        union all
        select candidates.* from candidates
    ) d
),
final as (
    select
        subject_type,
        subject_id,
        church_id,
        current_status,
        any_protected_failure,
        failure_at,
        failure_at + interval '60 days' as grace_until,
        base_keep_ok,
        worship_only_keep,
        status_unresolved_keep,
        (
            base_keep_ok and (
                status_unresolved_keep
                or worship_only_keep
                or (any_protected_failure
                    and (failure_at + interval '60 days') >= (select as_of_date from asof)::timestamptz)
            )
        ) as keep_visit_ready,
        (
            base_keep_ok
            and not worship_only_keep
            and not status_unresolved_keep
            and any_protected_failure
            and (failure_at + interval '60 days') < (select as_of_date from asof)::timestamptz
        ) as move_to_call_first
    from unioned
)
select * from final
