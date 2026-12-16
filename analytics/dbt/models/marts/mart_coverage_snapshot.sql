-- Grain: geo_scope x source, for one snapshot. The map-readiness funnel.
-- geo_scope: 'national' = every record; one scope per Muse manifest (from the manifest,
-- so a batch shows its pre-Muse baseline before its results arrive).
with manifest as (
    select church_id,
           case batch
               when 'A_calibration' then 'peninsula_pilot'
               when 'B_main'        then 'peninsula_pilot'
               when 'C_main'        then 'muse_C_smc_north_scc'
               when 'D_main'        then 'muse_D_sf_southbay_fremont'
               when 'F_main'        then 'muse_F_east_bay'
               else 'muse_' || batch
           end as geo_scope
    from {{ ref('muse_manifest') }}
),
r as (
    select
        'national'::text as geo_scope,
        source,
        in_muse,
        is_in_scope,
        scope_status,
        has_street_text,
        has_house_number,
        has_routable_directory_address,
        coords_ok,
        in_repeated_cluster,
        verified_active,
        address_displayable,
        kids_displayable,
        visit_ready
    from {{ ref('int_location_readiness') }}
    union all
    select
        'national'::text as geo_scope,
        source,
        in_muse,
        is_in_scope,
        scope_status,
        street_text is not null as has_street_text,
        has_house_number,
        has_routable_directory_address,
        coords_ok,
        false as in_repeated_cluster,
        verified_active,
        address_displayable,
        kids_displayable,
        visit_ready
    from {{ ref('int_published_candidate_readiness') }}
    union all
    select
        m.geo_scope,
        x.source,
        x.in_muse,
        x.is_in_scope,
        x.scope_status,
        x.has_street_text,
        x.has_house_number,
        x.has_routable_directory_address,
        x.coords_ok,
        x.in_repeated_cluster,
        x.verified_active,
        x.address_displayable,
        x.kids_displayable,
        x.visit_ready
    from {{ ref('int_location_readiness') }} x
    join manifest m using (church_id)
),
meta as (
    select snapshot_source, snapshot_taken_at from {{ source('raw', 'snapshot_meta') }}
)
select
    r.geo_scope,
    r.source,
    count(*)                                                    as records,
    count(*) filter (where in_muse)                             as muse_checked,
    count(*) filter (where is_in_scope)                         as in_scope,
    count(*) filter (where scope_status = 'in_scope_labeled')   as in_scope_labeled,
    count(*) filter (where not is_in_scope)                     as hidden_by_scope,
    count(*) filter (where has_street_text)                     as street_text,
    count(*) filter (where has_house_number)                    as house_numbered,
    count(*) filter (where has_routable_directory_address)      as routable_directory_address,
    count(*) filter (where coords_ok)                           as coords_ok,
    count(*) filter (where in_repeated_cluster)                 as in_repeated_cluster,
    count(*) filter (where verified_active)                     as verified_active,
    count(*) filter (where address_displayable)                 as verified_address,
    count(*) filter (where kids_displayable)                    as kids_program_shown,
    count(*) filter (where visit_ready)                         as visit_ready,
    '{{ var("visit_ready_coverage") }}'::text                   as visit_ready_coverage,
    meta.snapshot_source,
    meta.snapshot_taken_at,
    '{{ var("as_of_date") }}'::date                             as as_of_date
from r
cross join meta
group by r.geo_scope, r.source, meta.snapshot_source, meta.snapshot_taken_at
