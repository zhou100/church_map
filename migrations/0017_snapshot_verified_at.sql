-- Expose the label row's last verified timestamp and the readiness label's own
-- last publication/verification date to the analytics snapshot. The 60-day
-- readiness keep falls back to those stored dates when a failure has no check
-- date. Additive only: appended columns, existing columns/owners/grants stay;
-- dates are text so the snapshot stays JSON-safe. The small partial index makes
-- the per-church label-date lookup bounded during snapshot capture.
SET LOCAL lock_timeout = '10s';

CREATE INDEX IF NOT EXISTS publish_log_readiness_church_idx
    ON public.publish_log (church_id, field, new_value, published_at DESC);

DO $$
BEGIN
    IF to_regclass('churchmap_snapshot.churches') IS NOT NULL THEN
        EXECUTE $view$
            CREATE OR REPLACE VIEW churchmap_snapshot.churches AS
            SELECT c.church_id,c.name,c.address,c.city,c.state,c.zip_code,c.latitude,c.longitude,
                   c.website,c.phone,c.source,c.external_id,c.denomination,
                   coalesce(btrim(c.google_address) <> '', false) AS has_google_address,
                   c.readiness_status,
                   to_char(c.verified_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') AS verified_at,
                   to_char((SELECT max(p.published_at)
                              FROM public.publish_log p
                             WHERE p.church_id = c.church_id
                               AND p.field = 'readiness_status'
                               AND p.new_value = c.readiness_status)
                           AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') AS label_verified_at
            FROM public.churches c
        $view$;
    END IF;
END
$$;
