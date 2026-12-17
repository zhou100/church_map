-- Separate readiness status for Proposal 3 ("call first") congregations.
-- Additive only: one nullable column on public.churches, so no column is
-- dropped or retyped, no view (including churchmap_snapshot.churches) is
-- affected, and the app works before and after this migration and with the
-- CALL_FIRST_ENABLED setting off.
--
-- Values:
--   NULL          not assigned a readiness status (legacy / default / setting off)
--   'visit_ready' active with dated proof and all visit-ready checks passing
--   'call_first'  own_site verified worship address & service times, usable pin
--                 within 1 km, verified contact, in scope, not stale/conflicted,
--                 but no dated proof of activity in the last 12 months
SET LOCAL lock_timeout = '10s';

ALTER TABLE churches
    ADD COLUMN IF NOT EXISTS readiness_status TEXT;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conname = 'churches_readiness_status_check') THEN
        ALTER TABLE churches
            ADD CONSTRAINT churches_readiness_status_check
            CHECK (readiness_status IS NULL OR readiness_status IN ('visit_ready', 'call_first'));
    END IF;
END $$;

-- Preserve least-privilege column grants where the dedicated publisher role exists.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'churchmap_publisher') THEN
        GRANT UPDATE (readiness_status) ON public.churches TO churchmap_publisher;
    END IF;
END $$;
