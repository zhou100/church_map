{#
  Comparable street/city/ZIP keys. Spelling of street suffixes and direction
  words plus punctuation is ignored (St/St./Street, Ave/Av./Avenue, Rd/Dr/Blvd,
  N/North, S./South, ...), while the house number, street name, and city or ZIP
  still have to agree. Used to bind a Census pin to the address it was geocoded
  from and to match duplicate addresses.
#}
{% macro street_key(street) -%}
trim(regexp_replace(coalesce((
    select string_agg(
        case token
            when 'street' then 'st' when 'str' then 'st'
            when 'avenue' then 'ave' when 'av' then 'ave'
            when 'road' then 'rd' when 'drive' then 'dr'
            when 'boulevard' then 'blvd' when 'lane' then 'ln'
            when 'court' then 'ct' when 'place' then 'pl'
            when 'circle' then 'cir' when 'highway' then 'hwy'
            when 'parkway' then 'pkwy' when 'terrace' then 'ter'
            when 'trail' then 'trl' when 'square' then 'sq'
            when 'alley' then 'aly'
            when 'northeast' then 'ne' when 'northwest' then 'nw'
            when 'southeast' then 'se' when 'southwest' then 'sw'
            when 'north' then 'n' when 'south' then 's'
            when 'east' then 'e' when 'west' then 'w'
            else token
        end, ' ' order by ord)
    from unnest(string_to_array(
        trim(regexp_replace(lower(coalesce({{ street }}, '')), '[^a-z0-9]+', ' ', 'g')),
        ' ')) with ordinality as t(token, ord)
), ''), '\s+', ' ', 'g'))
{%- endmacro %}

{% macro street_name_key(street) -%}
trim(regexp_replace(
  regexp_replace(
    regexp_replace({{ street_key(street) }},
      '^[0-9]+[a-z]? ', ''),
    '\s+(st|ave|rd|dr|blvd|ln|ct|pl|cir|hwy|pkwy|ter|trl|sq|aly)$', ''),
  '\s+', ' ', 'g'))
{%- endmacro %}

{% macro city_key(city) -%}
trim(regexp_replace(lower(coalesce({{ city }}, '')), '[^a-z0-9]+', ' ', 'g'))
{%- endmacro %}

{% macro place_name_key(city) -%}
trim(regexp_replace(
  regexp_replace(
    regexp_replace(lower(coalesce({{ city }}, '')), '[^a-z0-9]+', ' ', 'g'),
    '\mst\M', 'saint', 'g'),
  '\s+', ' ', 'g'))
{%- endmacro %}

{% macro zip_key(zip) -%}
regexp_replace(lower(coalesce({{ zip }}::text, '')), '[^a-z0-9]+', '', 'g')
{%- endmacro %}

{% macro address_key(street, city, zip) -%}
{{ street_key(street) }} || '|' || {{ city_key(city) }} || '|' || {{ zip_key(zip) }}
{%- endmacro %}

{% macro address_same(street_a, city_a, zip_a, street_b, city_b, zip_b) -%}
(
  {{ street_key(street_a) }} <> ''
  and {{ street_key(street_a) }} = {{ street_key(street_b) }}
  and (
    ({{ zip_key(zip_a) }} <> '' and {{ zip_key(zip_a) }} = {{ zip_key(zip_b) }})
    or ({{ city_key(city_a) }} <> '' and {{ city_key(city_a) }} = {{ city_key(city_b) }})
  )
)
{%- endmacro %}
