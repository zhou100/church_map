"""Provenance-logged OSM fills and their revert (#133, migration 0011).

Sync psycopg: used by ``scripts/osm_min_profile.py``, never by a route.

* :meth:`OsmFillRepository.apply_fill` writes one field in ONE statement: the
  UPDATE only touches the row while the column is still NULL/blank, and the
  ``osm_fills`` provenance row is inserted from the UPDATE's RETURNING, so a
  field is never written without its log row and never overwrites a value.
* :meth:`OsmFillRepository.revert_run` puts back the logged ``prior_value``
  (NULL, ``''`` or blanks, exactly as it was) only where the column still holds
  exactly what the run wrote; a value someone changed since is kept. Either way the log row is marked reverted, so attribution stops.

Column names come only from :data:`backend.osm.fields.FIELD_COLUMNS` and are
quoted with ``psycopg.sql.Identifier``; every value is a ``%s`` parameter.
"""
from __future__ import annotations

from typing import Any, Mapping

import psycopg
from psycopg import sql

from backend.osm.fields import FIELD_COLUMNS


def _column(field: str) -> sql.Identifier:
    if field not in FIELD_COLUMNS:
        raise ValueError(f"unknown OSM fill field: {field}")
    return sql.Identifier(FIELD_COLUMNS[field])


class OsmFillRepository:
    def __init__(self, con: psycopg.Connection):
        self.con = con

    def current_values(self, church_ids: list[int]) -> dict[int, dict[str, Any]]:
        """Current value of every fillable column, for a dry-run diff. Read via
        to_jsonb(c) so the diff also runs before migration 0011 adds
        opening_hours / wheelchair (a missing column reads as NULL)."""
        cols = sql.SQL(", ").join(
            sql.SQL("to_jsonb(c)->>{lit} AS {ident}").format(lit=sql.Literal(c), ident=sql.Identifier(c))
            for c in sorted(set(FIELD_COLUMNS.values())))
        query = sql.SQL("SELECT church_id, {cols} FROM churches c WHERE church_id = ANY(%s)").format(cols=cols)
        cur = self.con.execute(query, (church_ids,))
        names = [d.name for d in cur.description]
        return {row[0]: dict(zip(names, row)) for row in cur.fetchall()}

    def apply_fill(self, run_id: str, fill: Mapping[str, Any]) -> bool:
        """Write one field if still empty; True when written (and logged)."""
        col = _column(fill["field"])
        # `old` locks the row and keeps the exact prior value ('' and blanks
        # included; UPDATE ... RETURNING only sees the new one) so a revert can
        # put back precisely what was there. The UPDATE re-checks emptiness.
        query = sql.SQL("""
            WITH old AS (
                SELECT church_id, {col} AS prior_value
                  FROM churches
                 WHERE church_id = %(church_id)s
                   AND ({col} IS NULL OR BTRIM({col}) = '')
                   AND NOT EXISTS (SELECT 1 FROM osm_fills f
                                    WHERE f.church_id = %(church_id)s
                                      AND f.field = %(field)s
                                      AND f.reverted_at IS NULL)
                   FOR UPDATE
            ),
            upd AS (
                UPDATE churches c
                   SET {col} = %(value)s
                  FROM old
                 WHERE c.church_id = old.church_id
                   AND (c.{col} IS NULL OR BTRIM(c.{col}) = '')
             RETURNING c.church_id, old.prior_value
            )
            INSERT INTO osm_fills (run_id, church_id, field, value, prior_value, osm_type, osm_id,
                                   osm_version, osm_timestamp, extract_timestamp, osm_tag,
                                   match_method, match_confidence)
            SELECT %(run_id)s, church_id, %(field)s, %(value)s, prior_value, %(osm_type)s, %(osm_id)s,
                   %(osm_version)s, %(osm_timestamp)s, %(extract_timestamp)s, %(osm_tag)s,
                   %(match_method)s, %(match_confidence)s
              FROM upd
            RETURNING id
        """).format(col=col)
        params = {
            "run_id": run_id,
            "church_id": int(fill["church_id"]),
            "field": fill["field"],
            "value": fill["value"],
            "osm_type": fill["osm_type"],
            "osm_id": int(fill["osm_id"]),
            "osm_version": fill.get("osm_version"),
            "osm_timestamp": fill.get("osm_timestamp"),
            "extract_timestamp": fill.get("extract_timestamp"),
            "osm_tag": fill["osm_tag"],
            "match_method": fill["match_method"],
            "match_confidence": float(fill["match_confidence"]),
        }
        return self.con.execute(query, params).fetchone() is not None

    def run_summary(self, run_id: str) -> dict[str, dict[str, int]]:
        """field -> {active, reverted} for one run."""
        rows = self.con.execute(
            """
            SELECT field,
                   COUNT(*) FILTER (WHERE reverted_at IS NULL) AS active,
                   COUNT(*) FILTER (WHERE reverted_at IS NOT NULL) AS reverted
              FROM osm_fills
             WHERE run_id = %s
             GROUP BY field
             ORDER BY field
            """,
            (run_id,),
        ).fetchall()
        return {field: {"active": active, "reverted": reverted} for field, active, reverted in rows}

    def revert_run(self, run_id: str) -> dict[str, dict[str, int]]:
        """Undo one run: field -> {restored, kept_changed}."""
        out: dict[str, dict[str, int]] = {}
        for field in FIELD_COLUMNS:
            col = _column(field)
            query = sql.SQL("""
                WITH f AS (
                    SELECT id, church_id, value, prior_value
                      FROM osm_fills
                     WHERE run_id = %(run_id)s AND field = %(field)s AND reverted_at IS NULL
                       FOR UPDATE
                ),
                upd AS (
                    UPDATE churches c
                       SET {col} = f.prior_value
                      FROM f
                     WHERE c.church_id = f.church_id AND c.{col} = f.value
                 RETURNING c.church_id
                ),
                marked AS (
                    UPDATE osm_fills o
                       SET reverted_at = now()
                      FROM f
                     WHERE o.id = f.id
                 RETURNING o.church_id
                )
                SELECT (SELECT COUNT(*) FROM upd), (SELECT COUNT(*) FROM marked)
            """).format(col=col)
            restored, marked = self.con.execute(query, {"run_id": run_id, "field": field}).fetchone()
            if marked:
                out[field] = {"restored": restored, "kept_changed": marked - restored}
        return out
