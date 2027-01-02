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

{% macro url_key(url) -%}
coalesce(regexp_replace(regexp_replace(regexp_replace(regexp_replace(lower(trim(coalesce({{ url }}, ''))),
  '^[a-zA-Z][a-zA-Z0-9+.-]*://', ''), '^www[.]', ''), '[?#].*$', ''), '/+$', ''), '')
{%- endmacro %}

{% macro shared_url_host(url) -%}
(
  {{ url_host(url) }} ~ '(^|[.])(sites[.]google[.]com|facebook[.]com|fb[.]com|wixsite[.]com|weebly[.]com|wordpress[.]com|squarespace[.]com|blogspot[.]com|blogger[.]com|tumblr[.]com|jimdofree[.]com|jimdo[.]com|strikingly[.]com|webflow[.]io|github[.]io|netlify[.]app|vercel[.]app|godaddysites[.]com|sharepoint[.]com|notion[.]site|carrd[.]co|linktr[.]ee|pccweb[.]ca|local[.]churchofjesuschrist[.]org|churchofjesuschrist[.]org|lds[.]org)$'
)
{%- endmacro %}

{#
  R4 same-host label support: a checked fact on the official host shows the site
  worked. Shared platforms and denomination hosts never pass on host alone; the
  normalised host and path must match. Label support alone never publishes a
  website (B2): website_confirmed keeps the earlier URL-evidence/live rule.
#}
{% macro same_host_fact(verified, source_url, official_url) -%}
(
  coalesce({{ verified }}, false)
  and {{ url_host(official_url) }} <> ''
  and {{ url_host(official_url) }} = {{ url_host(source_url) }}
  and (not {{ shared_url_host(official_url) }}
       or {{ url_key(official_url) }} = {{ url_key(source_url) }})
)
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
