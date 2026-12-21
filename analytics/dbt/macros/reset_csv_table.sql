{#
  Refresh seeds in place when their columns still match.

  dbt's default --full-refresh seed path runs DROP TABLE ... CASCADE before
  every seed COPY. Each seed is upstream of ~100 views that other seeds also
  feed, so parallel seed threads can deadlock on the shared views, and an
  aborted build leaves those views missing (Mac intake, 2026-12-17 and
  2026-12-19).
  Mirroring the snapshot-reload fix (#191): TRUNCATE keeps the dependent views
  in place when no column changed, and only a real seed schema change falls
  back to the drop/recreate path. dbt still runs the full build afterward, so
  view definitions are refreshed as before.
#}
{% macro postgres__reset_csv_table(model, full_refresh, old_relation, agate_table) %}
  {% set existing_columns = adapter.get_columns_in_relation(old_relation) if old_relation is not none else [] %}
  {% set existing_names = [] %}
  {% for column in existing_columns %}
    {% do existing_names.append(column.name | lower) %}
  {% endfor %}
  {% set csv_names = [] %}
  {% for column in agate_table.column_names %}
    {% do csv_names.append(column | lower) %}
  {% endfor %}
  {% set same_schema = existing_names | sort == csv_names | sort %}
  {% set configured_types = model['config'].get('column_types', {}) or {} %}
  {% if same_schema and configured_types %}
    {% set type_aliases = {
      "timestamp with time zone": "timestamptz",
      "timestamp without time zone": "timestamp",
      "character varying": "varchar",
      "double precision": "float8",
      "boolean": "bool",
      "bigint": "int8",
      "integer": "int4",
      "smallint": "int2"
    } %}
    {% set mismatched_types = [] %}
    {% for column in existing_columns %}
      {% set name = column.name | lower %}
      {% if name in configured_types %}
        {% set actual_type = column.dtype | lower %}
        {% set expected_type = configured_types[name] | lower %}
        {% if type_aliases.get(actual_type, actual_type) != type_aliases.get(expected_type, expected_type) %}
          {% do mismatched_types.append(name) %}
        {% endif %}
      {% endif %}
    {% endfor %}
    {% if mismatched_types | length > 0 %}
      {% set same_schema = false %}
    {% endif %}
  {% endif %}
  {% if full_refresh and old_relation is not none and same_schema %}
    {{ adapter.truncate_relation(old_relation) }}
    {% set sql = "truncate table " ~ old_relation.render() %}
  {% elif full_refresh and old_relation is not none %}
    {{ adapter.drop_relation(old_relation) }}
    {% set sql = create_csv_table(model, agate_table) %}
  {% elif full_refresh %}
    {% set sql = create_csv_table(model, agate_table) %}
  {% else %}
    {{ adapter.truncate_relation(old_relation) }}
    {% set sql = "truncate table " ~ old_relation.render() %}
  {% endif %}
  {{ return(sql) }}
{% endmacro %}
