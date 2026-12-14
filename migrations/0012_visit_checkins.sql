-- After-visit fact check-ins (#160 part 1). Anonymous: a visitor answers
-- yes / no about the facts a profile lists (service time, address, kids
-- program, service language). A separate evidence class from signed-in
-- ratings (reviews) and from verified facts (church_fact_sources): nothing
-- here changes a church row or its Verified badge.
--
-- Each answer is bound to the exact listed value the API showed when the
-- visitor answered (the *_shown columns, read by the server, never sent by the
-- client), so a changed claim starts again from zero confirmations.
--
-- No account, IP address, user agent or free text is stored. Abuse limits are
-- the per-church daily cap below (counted on created_at) and an in-memory
-- per-client limiter in the API that is never written to the database.
CREATE TABLE IF NOT EXISTS visit_checkins (
    id                  BIGSERIAL   PRIMARY KEY,
    church_id           BIGINT      NOT NULL REFERENCES churches(church_id) ON DELETE CASCADE,
    service_time_ok     BOOLEAN,
    service_time_shown  TEXT,
    address_ok          BOOLEAN,
    address_shown       TEXT,
    kids_program_ok     BOOLEAN,
    kids_program_shown  TEXT,
    language_ok         BOOLEAN,
    language_shown      TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT visit_checkins_answered CHECK (
        COALESCE(service_time_ok, address_ok, kids_program_ok, language_ok) IS NOT NULL),
    -- An answer exists only for a fact that was listed.
    CONSTRAINT visit_checkins_bound CHECK (
            (service_time_ok IS NULL OR service_time_shown IS NOT NULL)
        AND (address_ok      IS NULL OR address_shown      IS NOT NULL)
        AND (kids_program_ok IS NULL OR kids_program_shown IS NOT NULL)
        AND (language_ok     IS NULL OR language_shown     IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS visit_checkins_church_created
    ON visit_checkins (church_id, created_at);

-- Same lockdown as migration 0008: RLS on, no Data API grants.
ALTER TABLE public.visit_checkins ENABLE ROW LEVEL SECURITY;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        EXECUTE 'REVOKE ALL ON public.visit_checkins FROM anon';
        EXECUTE 'REVOKE ALL ON SEQUENCE public.visit_checkins_id_seq FROM anon';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        EXECUTE 'REVOKE ALL ON public.visit_checkins FROM authenticated';
        EXECUTE 'REVOKE ALL ON SEQUENCE public.visit_checkins_id_seq FROM authenticated';
    END IF;
END
$$;
