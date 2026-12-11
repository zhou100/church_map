-- OpenStreetMap minimum profile (#133). Additive only.
--
-- 1. Two nullable columns OSM can fill that the table had no honest place for:
--    `opening_hours` (OSM opening_hours: building/office hours, never shown as
--    service times) and `wheelchair` (OSM yes/limited/no). google_wheelchair is
--    left alone: an OSM value written there would claim Google as its source.
-- 2. `osm_fills`: one row per field a run wrote, with its provenance (source
--    'osm', element type/id/version/timestamp, extract timestamp, the tag, match
--    method and confidence). The API reads the active rows to show OpenStreetMap
--    attribution next to those fields; `scripts/osm_min_profile.py revert`
--    reads them to undo a run, restoring `prior_value`. A field filled once stays filled once: the
--    partial unique index allows one active (not reverted) row per church+field.
--
-- No column is dropped or retyped, so no view (churchmap_snapshot.churches or
-- any other) can depend on what changes. ADD COLUMN without a default is a
-- catalog-only change, but it still needs a brief ACCESS EXCLUSIVE lock on
-- churches: give up after 10 s rather than queue live reads behind a crawl
-- transaction; the deploy then fails and can be retried.
SET LOCAL lock_timeout = '10s';

ALTER TABLE churches ADD COLUMN IF NOT EXISTS opening_hours TEXT;
ALTER TABLE churches ADD COLUMN IF NOT EXISTS wheelchair TEXT;

CREATE TABLE IF NOT EXISTS osm_fills (
    id                BIGSERIAL PRIMARY KEY,
    run_id            TEXT        NOT NULL,
    church_id         BIGINT      NOT NULL REFERENCES churches(church_id),
    field             TEXT        NOT NULL CHECK (field IN (
                          'service_times', 'opening_hours', 'phone', 'website',
                          'denomination', 'wheelchair', 'street')),
    value             TEXT        NOT NULL,
    -- What the column held just before the fill: NULL, '' or blanks only (a
    -- fill never replaces anything else). Revert puts exactly this back.
    prior_value       TEXT,
    source            TEXT        NOT NULL DEFAULT 'osm' CHECK (source = 'osm'),
    osm_type          TEXT        NOT NULL CHECK (osm_type IN ('node', 'way', 'relation')),
    osm_id            BIGINT      NOT NULL,
    osm_version       INTEGER,
    osm_timestamp     TIMESTAMPTZ,
    extract_timestamp TIMESTAMPTZ,
    osm_tag           TEXT        NOT NULL,
    match_method      TEXT        NOT NULL CHECK (match_method IN ('id_anchor', 'spatial')),
    match_confidence  REAL        NOT NULL,
    applied_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    reverted_at       TIMESTAMPTZ,
    UNIQUE (run_id, church_id, field)
);

CREATE UNIQUE INDEX IF NOT EXISTS osm_fills_active_field
    ON osm_fills (church_id, field) WHERE reverted_at IS NULL;
CREATE INDEX IF NOT EXISTS osm_fills_run ON osm_fills (run_id);

-- Same treatment 0008 gave the other app-only tables: RLS on (the owner the
-- app connects as bypasses it), and no Data API access for anon/authenticated
-- where those Supabase roles exist.
ALTER TABLE osm_fills ENABLE ROW LEVEL SECURITY;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon')
       AND EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE ALL ON TABLE public.osm_fills FROM anon, authenticated;
        REVOKE ALL ON SEQUENCE public.osm_fills_id_seq FROM anon, authenticated;
    END IF;
END $$;
