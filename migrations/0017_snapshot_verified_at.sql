-- Expose the stored first-seen verified timestamp and the readiness label's own
-- last publication date to the analytics snapshot. The 60-day readiness keep
-- falls back to those stored dates when a failure has no check date; publishing
-- another field later must not move either date. Additive only: appended
-- columns, existing columns/owners/grants stay; dates are text so the snapshot
-- stays JSON-safe. The partial index covers only readiness_status publish_log
-- rows, so the per-church label-date lookup stays bounded during snapshot
-- capture. It is built non-concurrently: lock_timeout only bounds waiting for
-- the lock, not the brief write block while the index builds (expected well
-- under a second at the current roughly 267k publish_log rows).
SET LOCAL lock_timeout = '10s';

ALTER TABLE public.churches
    ADD COLUMN IF NOT EXISTS readiness_verified_at timestamptz;

-- Existing labels: capture the verified date as it is when this policy first
-- sees it. The trigger below keeps it for labels created or changed later.
UPDATE public.churches
   SET readiness_verified_at = verified_at
 WHERE readiness_status IS NOT NULL
   AND readiness_verified_at IS NULL
   AND verified_at IS NOT NULL;

CREATE OR REPLACE FUNCTION public.church_readiness_verified_at()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.readiness_status IS NOT NULL THEN
        IF TG_OP = 'INSERT' OR OLD.readiness_status IS NULL THEN
            NEW.readiness_verified_at := COALESCE(NEW.verified_at, NEW.readiness_verified_at);
        ELSIF OLD.readiness_status IS DISTINCT FROM NEW.readiness_status THEN
            NEW.readiness_verified_at := COALESCE(OLD.readiness_verified_at, NEW.verified_at);
        END IF;
    END IF;
    RETURN NEW;
END
$$;

DROP TRIGGER IF EXISTS churches_readiness_verified_at ON public.churches;
CREATE TRIGGER churches_readiness_verified_at
BEFORE INSERT OR UPDATE ON public.churches
FOR EACH ROW EXECUTE FUNCTION public.church_readiness_verified_at();

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'churchmap_publisher') THEN
        GRANT UPDATE (readiness_verified_at) ON public.churches TO churchmap_publisher;
    END IF;
END
$$;

CREATE INDEX IF NOT EXISTS publish_log_readiness_church_idx
    ON public.publish_log (church_id, field, new_value, published_at DESC)
    WHERE field = 'readiness_status';

DO $$
BEGIN
    IF to_regclass('churchmap_snapshot.churches') IS NOT NULL THEN
        EXECUTE $view$
            CREATE OR REPLACE VIEW churchmap_snapshot.churches AS
            SELECT c.church_id,c.name,c.address,c.city,c.state,c.zip_code,c.latitude,c.longitude,
                   c.website,c.phone,c.source,c.external_id,c.denomination,
                   coalesce(btrim(c.google_address) <> '', false) AS has_google_address,
                   c.readiness_status,
                   to_char(COALESCE(c.readiness_verified_at, c.verified_at)
                           AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') AS verified_at,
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
