-- Keep policy for an existing visit_ready label.
--
-- Every keep ends after at most 60 days from the first failed check after the
-- last successful check of that fact (first_failure_at from recheck history);
-- a repeated failure, a new geocode or a new build never moves that date. If no
-- failure date exists, the label's own last verified date (readiness label
-- publication date, row verified_at, or last stored successful check) is used;
-- if that is missing too the row is held for review, never kept by rule.
-- Baseline: current label visit_ready and rules do not qualify now; in coverage
-- and scope; not closed/held; usable pin within 1 km; displayable address (or a
-- stored successful address check and not office 'no'); office 'no' is never
-- kept. Manually read active rows keep only through their stored successful
-- status evidence and the same 60-day end. When a keep ends the mart falls back
-- to call_first if its own conditions hold, otherwise clears the label.
with asof as (
    select '{{ var("as_of_date") }}'::date as as_of_date
),
checks as (
    select
        subject_type,
        subject_id,
        bool_or(fact_group = 'status')                                       as has_status_check,
        bool_or(fact_group = 'address')                                      as has_address_check,
        bool_or(fact_group = 'phone')                                        as has_phone_check,
        bool_or(fact_group = 'status' and is_verified)                       as status_verified,
        bool_or(fact_group = 'address' and is_verified)                      as address_verified,
        bool_or(fact_group = 'phone' and is_verified)                        as phone_verified,
        bool_or(fact_group = 'status' and not is_verified and is_technical_failure)  as status_technical_failure,
        bool_or(fact_group = 'address' and not is_verified and is_technical_failure) as address_technical_failure,
        bool_or(fact_group = 'phone' and not is_verified and is_technical_failure)   as phone_technical_failure,
        max(case when fact_group = 'status' and not is_verified then first_failure_at end)  as status_first_failure_at,
        max(case when fact_group = 'address' and not is_verified then first_failure_at end) as address_first_failure_at,
        max(case when fact_group = 'phone' and not is_verified then first_failure_at end)   as phone_first_failure_at,
        max(last_success_at)                                                 as any_last_success_at,
        max(case when fact_group = 'address' then last_success_at end)       as address_last_success_at
    from {{ ref('stg_source_checks') }}
    group by 1, 2
),
hist as (
    select subject_type, subject_id, max(last_success_at) as any_last_success_at,
           max(case when fact_group = 'address' then last_success_at end) as address_last_success_at
    from {{ ref('stg_check_history') }}
    group by 1, 2
),
holds as (
    select church_id from {{ ref('stg_reviewed_holds') }}
),
directory as (
    select
        'church'::text                                                       as subject_type,
        c.church_id::text                                                    as subject_id,
        c.church_id,
        coalesce(rs.readiness_status, '')                                    as current_status,
        coalesce(r.visit_ready, false)                                       as rule_visit_ready,
        r.muse_status,
        m.status_source_type,
        r.address_source_type,
        r.address_is_worship_location,
        coalesce(r.in_visit_ready_coverage, false)                           as in_visit_ready_coverage,
        coalesce(r.is_in_scope, false)                                       as is_in_scope,
        coalesce(r.verified_active, false)                                   as verified_active,
        coalesce(r.address_displayable, false)                               as address_displayable,
        coalesce(r.coords_ok, false)                                         as coords_ok,
        (
            (coalesce(r.pin_check, 'unknown') <> 'off' or coalesce(r.proposed_pin_usable, false))
            and coalesce(r.proposed_pin_moves_m, 0) <= 1000
        )                                                                    as pin_ok,
        coalesce(r.muse_has_phone, false)                                    as has_phone,
        r.phone_source_type,
        (
            coalesce(r.website_verified, false)
            or (coalesce(r.fb_page_linkable, false) and coalesce(r.fb_page_fresh, false))
            or coalesce(r.phone_displayable, false)
        )                                                                    as contact_ok,
        h.church_id is not null                                              as is_held,
        rs.verified_at,
        rs.label_verified_at,
        coalesce(ck.has_status_check, false)                                 as has_status_check,
        coalesce(ck.has_address_check, false)                                as has_address_check,
        coalesce(ck.has_phone_check, false)                                  as has_phone_check,
        coalesce(ck.status_verified, false)                                  as status_verified,
        coalesce(ck.address_verified, false)                                 as address_verified,
        coalesce(ck.status_technical_failure, false)                         as status_technical_failure,
        coalesce(ck.address_technical_failure, false)                        as address_technical_failure,
        coalesce(ck.phone_technical_failure, false)                          as phone_technical_failure,
        ck.status_first_failure_at,
        ck.address_first_failure_at,
        ck.phone_first_failure_at,
        coalesce(ck.any_last_success_at, '1970-01-01'::timestamptz)          as any_check_success_at,
        coalesce(hi.any_last_success_at, '1970-01-01'::timestamptz)          as any_history_success_at,
        greatest(coalesce(ck.address_last_success_at, '1970-01-01'::timestamptz),
                 coalesce(hi.address_last_success_at, '1970-01-01'::timestamptz)) as address_last_success_at
    from {{ ref('int_location_readiness') }} r
    join {{ ref('stg_churches') }} c using (church_id)
    left join {{ ref('stg_muse_results') }} m using (church_id)
    left join {{ ref('stg_readiness_status') }} rs using (church_id)
    left join checks ck on ck.subject_type = 'church' and ck.subject_id = c.church_id::text
    left join hist hi on hi.subject_type = 'church' and hi.subject_id = c.church_id::text
    left join holds h on h.church_id = c.church_id
),
candidates as (
    select
        'candidate'::text                                                    as subject_type,
        p.candidate_id                                                       as subject_id,
        p.church_id,
        coalesce(rs.readiness_status, '')                                    as current_status,
        coalesce(pr.visit_ready, false)                                      as rule_visit_ready,
        cr.muse_status,
        cr.status_source_type,
        cr.address_source_type,
        cr.address_is_worship_location,
        coalesce(pr.in_visit_ready_coverage, false)                          as in_visit_ready_coverage,
        coalesce(pr.is_in_scope, false)                                      as is_in_scope,
        coalesce(pr.verified_active, false)                                  as verified_active,
        coalesce(pr.address_displayable, false)                              as address_displayable,
        coalesce(pr.coords_ok, false)                                        as coords_ok,
        coalesce(pr.coords_ok, false) and coalesce(pr.proposed_pin_moves_m, 0) <= 1000 as pin_ok,
        cr.phone is not null                                                 as has_phone,
        cr.phone_source_type,
        (
            coalesce(cr.website_verified, false)
            or (coalesce(cr.fb_page_linkable, false) and coalesce(cr.fb_page_fresh, false))
            or coalesce(cr.phone_displayable, false)
        )                                                                    as contact_ok,
        h.church_id is not null                                              as is_held,
        rs.verified_at,
        rs.label_verified_at,
        coalesce(ck.has_status_check, false)                                 as has_status_check,
        coalesce(ck.has_address_check, false)                                as has_address_check,
        coalesce(ck.has_phone_check, false)                                  as has_phone_check,
        coalesce(ck.status_verified, false)                                  as status_verified,
        coalesce(ck.address_verified, false)                                 as address_verified,
        coalesce(ck.status_technical_failure, false)                         as status_technical_failure,
        coalesce(ck.address_technical_failure, false)                        as address_technical_failure,
        coalesce(ck.phone_technical_failure, false)                          as phone_technical_failure,
        ck.status_first_failure_at,
        ck.address_first_failure_at,
        ck.phone_first_failure_at,
        coalesce(ck.any_last_success_at, '1970-01-01'::timestamptz)          as any_check_success_at,
        coalesce(hi.any_last_success_at, '1970-01-01'::timestamptz)          as any_history_success_at,
        greatest(coalesce(ck.address_last_success_at, '1970-01-01'::timestamptz),
                 coalesce(hi.address_last_success_at, '1970-01-01'::timestamptz)) as address_last_success_at
    from {{ ref('stg_published_candidates') }} p
    left join {{ ref('int_published_candidate_readiness') }} pr using (candidate_id)
    left join {{ ref('int_candidate_readiness') }} cr using (candidate_id)
    left join {{ ref('stg_readiness_status') }} rs on rs.church_id = p.church_id
    left join checks ck on ck.subject_type = 'candidate' and ck.subject_id = p.candidate_id
    left join hist hi on hi.subject_type = 'candidate' and hi.subject_id = p.candidate_id
    left join holds h on h.church_id = p.church_id
),
unioned as (
    select directory.* from directory
    union all
    select candidates.* from candidates
),
prepared as (
    select
        u.*,
        nullif(greatest(
            coalesce(u.label_verified_at, u.verified_at, '1970-01-01'::timestamptz),
            u.any_check_success_at,
            u.any_history_success_at
        ), '1970-01-01'::timestamptz)                                        as label_last_verified_at,
        lower(coalesce(u.address_is_worship_location, ''))                  as worship_answer,
        (
            coalesce(u.address_last_success_at, '1970-01-01'::timestamptz) > '1970-01-01'::timestamptz
        )                                                                    as has_address_success,
        (
            u.current_status = 'visit_ready' and not u.rule_visit_ready
            and u.in_visit_ready_coverage and u.is_in_scope
            and coalesce(u.muse_status, '') <> 'closed'
            and not u.is_held and u.coords_ok and u.pin_ok
        )                                                                    as baseline_ok
    from unioned u
),
reasons as (
    select
        p.*,
        case
            when p.verified_active then null
            when coalesce(p.muse_status, '') in ('', 'unresolved') then 'unresolved_or_blank_status'
            when coalesce(p.muse_status, '') = 'active' then
                case
                    when coalesce(p.status_source_type, '') = '' then 'missing_status_proof'
                    when p.status_verified then 'blocked'
                    when p.status_technical_failure then 'technical_status_failure'
                    when p.has_status_check then 'status_check_failure'
                    else 'missing_status_proof'
                end
            else 'blocked'
        end                                                                 as status_reason,
        case
            when p.address_displayable then null
            when p.address_verified then 'blocked'
            when not p.has_address_success then 'blocked'
            when p.address_technical_failure then 'technical_address_failure'
            when p.has_address_check then 'address_check_failure'
            else 'missing_address_proof'
        end                                                                 as address_reason,
        case
            when p.worship_answer = 'yes' then null
            when p.worship_answer in ('no', 'office', 'mailing') then 'blocked'
            else 'unconfirmed_worship_location'
        end                                                                 as worship_reason,
        case
            when p.contact_ok then null
            when p.has_phone and coalesce(p.phone_source_type, '') <> ''
                 and p.phone_technical_failure then 'technical_phone_failure'
            when p.has_phone and coalesce(p.phone_source_type, '') <> ''
                 and not p.has_phone_check then 'missing_phone_proof'
            else null
        end                                                                 as phone_reason
    from prepared p
),
dated as (
    select
        r.*,
        case when r.status_reason is not null then coalesce(r.status_first_failure_at, r.label_last_verified_at) end as status_start_at,
        case when r.address_reason is not null then coalesce(r.address_first_failure_at, r.label_last_verified_at) end as address_start_at,
        case when r.worship_reason is not null then r.label_last_verified_at end as worship_start_at,
        case when r.phone_reason is not null then coalesce(r.phone_first_failure_at, r.label_last_verified_at) end as phone_start_at
    from reasons r
),
assessed as (
    select
        d.*,
        (
            d.baseline_ok
            and coalesce(d.status_reason, '') <> 'blocked'
            and coalesce(d.address_reason, '') <> 'blocked'
            and coalesce(d.worship_reason, '') <> 'blocked'
        )                                                                   as components_allowed,
        (
            (case when d.status_reason is not null then 1 else 0 end)
            + (case when d.address_reason is not null then 1 else 0 end)
            + (case when d.worship_reason is not null then 1 else 0 end)
            + (case when d.phone_reason is not null then 1 else 0 end)
        )                                                                   as reason_count,
        (
            (case when d.status_reason is not null and d.status_start_at is null then 1 else 0 end)
            + (case when d.address_reason is not null and d.address_start_at is null then 1 else 0 end)
            + (case when d.worship_reason is not null and d.worship_start_at is null then 1 else 0 end)
            + (case when d.phone_reason is not null and d.phone_start_at is null then 1 else 0 end)
        )                                                                   as missing_start_count,
        least(
            coalesce(d.status_start_at, '9999-12-31'::timestamptz),
            coalesce(d.address_start_at, '9999-12-31'::timestamptz),
            coalesce(d.worship_start_at, '9999-12-31'::timestamptz),
            coalesce(d.phone_start_at, '9999-12-31'::timestamptz)
        )                                                                   as keep_start_at
    from dated d
)
select
    subject_type,
    subject_id,
    church_id,
    current_status,
    rule_visit_ready,
    (
        components_allowed and reason_count > 0 and missing_start_count = 0
        and (keep_start_at::date + 60) >= (select as_of_date from asof)
    )                                                                       as keep_visit_ready,
    case
        when components_allowed and reason_count > 0 and missing_start_count = 0
             and (keep_start_at::date + 60) >= (select as_of_date from asof) then
            case
                when status_reason = 'unresolved_or_blank_status' then 'unresolved_or_blank_status'
                when status_reason = 'technical_status_failure' then 'technical_status_failure'
                when status_reason = 'status_check_failure' then 'status_check_failure'
                when status_reason = 'missing_status_proof' then 'missing_status_proof'
                when address_reason = 'technical_address_failure' then 'technical_address_failure'
                when address_reason = 'address_check_failure' then 'address_check_failure'
                when address_reason = 'missing_address_proof' then 'missing_address_proof'
                when worship_reason = 'unconfirmed_worship_location' then 'unconfirmed_worship_location'
                when phone_reason = 'technical_phone_failure' then 'technical_phone_failure'
                when phone_reason = 'missing_phone_proof' then 'missing_phone_proof'
            end
    end                                                                     as keep_reason,
    case
        when components_allowed and reason_count > 0 and missing_start_count = 0
             and (keep_start_at::date + 60) >= (select as_of_date from asof)
        then keep_start_at
    end                                                                     as keep_started_at,
    case
        when components_allowed and reason_count > 0 and missing_start_count = 0
             and (keep_start_at::date + 60) >= (select as_of_date from asof)
        then (keep_start_at::date + 60)::date
    end                                                                     as grace_until,
    (
        components_allowed and reason_count > 0 and missing_start_count > 0
    )                                                                       as held_for_review,
    case
        when components_allowed and reason_count > 0 and missing_start_count > 0
        then 'missing_keep_start_date'::text
    end                                                                     as review_reason
from assessed
