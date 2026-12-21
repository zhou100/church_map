-- Expose the published readiness label to the analytics snapshot so the public
-- call-first count reflects what the site actually labels, including manual
-- review exclusions, instead of re-deriving eligibility from the marts.
-- Additive only: the column is appended to the existing snapshot view; all
-- existing columns, owners and grants stay in place.
SET LOCAL lock_timeout = '10s';

DO $$
BEGIN
    IF to_regclass('churchmap_snapshot.churches') IS NOT NULL THEN
        EXECUTE $view$
            CREATE OR REPLACE VIEW churchmap_snapshot.churches AS
            SELECT church_id,name,address,city,state,zip_code,latitude,longitude,
                   website,phone,source,external_id,denomination,
                   coalesce(btrim(google_address) <> '', false) AS has_google_address,
                   readiness_status
            FROM public.churches
        $view$;
    END IF;
END
$$;
