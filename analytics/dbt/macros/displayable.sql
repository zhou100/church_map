{#
  When may a Muse fact be shown? One rule for directory churches and new congregations:
  - from the church's own site or its denomination, and our re-check found the excerpt; or
  - from a church-published bulletin/newsletter/church-app host (BRIEF_v3 A1) that
    is in the exact allow-list below and whose page belongs to that church; or
  - (D-3) from its own Facebook Page, the subject is active and the Page posted within 12 months.
  Other sources (news, obituaries, directories, registries, aggregators) need review.
  Holds always win.
#}

{% macro url_host(url) -%}
coalesce(lower(substring(regexp_replace(regexp_replace(trim(coalesce({{ url }}, '')),
  '^[a-zA-Z][a-zA-Z0-9+.-]*://', ''), '^www[.]', '') from '^([^/?#:]+)')), '')
{%- endmacro %}

{% macro church_host_allowed(url) -%}
{{ url_host(url) }} ~ '(^|[.])(parishesonline[.]com|ecatholic[.]com|discovermass[.]com|church-bulletin[.]org|constantcontact[.]com|mailchi[.]mp|mcusercontent[.]com|wsimg[.]com|subsplash[.]com|subspla[.]sh|churchcenter[.]com|dq5pwpg1q8ru0[.]cloudfront[.]net)$'
{%- endmacro %}

{% macro church_page_belongs(url, name, official_url) -%}
{% set h = url_host(url) -%}
(
  {{ h }} !~ '(^|[.])(churchcenter[.]com|subspla[.]sh)$'
  or (
    {{ h }} ~ '^[a-zA-Z0-9-]+[.](churchcenter[.]com|subspla[.]sh)$'
    and split_part({{ h }}, '.', 1) <> 'www'
    and (
      regexp_replace(lower(coalesce({{ name }}, '')), '[^a-z0-9]', '', 'g')
        like '%' || split_part({{ h }}, '.', 1) || '%'
      or ({{ url_host(official_url) }} <> ''
          and split_part({{ url_host(official_url) }}, '.', 1) = split_part({{ h }}, '.', 1))
    )
  )
)
{%- endmacro %}

{% macro displayable(has_fact, source_type, verified, active, fb_fresh, hold='false',
                     source_url='null', name='null', official_url='null') -%}
(
    {{ has_fact }} and not {{ hold }} and (
        ({{ source_type }} in ('own_site', 'denomination') and {{ verified }})
        or ({{ source_type }} = 'other' and {{ verified }}
            and {{ church_host_allowed(source_url) }}
            and {{ church_page_belongs(source_url, name, official_url) }})
        or ({{ source_type }} = 'fb_page' and {{ active }} and {{ fb_fresh }})
    )
)
{%- endmacro %}
