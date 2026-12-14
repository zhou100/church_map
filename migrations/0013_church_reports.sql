-- Wrong-info reports (#160): a visitor flags a listed fact as wrong, out of
-- date, or the listing itself (closed, moved, not a church). No login. The
-- queue is read by the owner through GET /api/admin/reports (X-Crawl-Token);
-- a report never edits a church row and is not shown publicly.
--
-- Kept minimal: church, field, reason, an optional short note, time, status.
-- No IP address, user agent, account or contact detail. Abuse limits are a
-- per-church daily cap counted here and an in-memory per-connection limiter
-- in the API that is never written to the database.
CREATE TABLE IF NOT EXISTS church_reports (
    id          BIGSERIAL   PRIMARY KEY,
    church_id   BIGINT      NOT NULL REFERENCES churches(church_id) ON DELETE CASCADE,
    field       TEXT        NOT NULL CHECK (field IN (
                    'service_time', 'address', 'phone', 'website', 'kids_program',
                    'language', 'denomination', 'listing', 'other')),
    reason      TEXT        NOT NULL CHECK (reason IN (
                    'wrong', 'out_of_date', 'closed_or_moved', 'not_a_church', 'duplicate', 'other')),
    note        TEXT        CHECK (char_length(note) <= 280),
    status      TEXT        NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved', 'dismissed')),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS church_reports_status_created ON church_reports (status, created_at);
CREATE INDEX IF NOT EXISTS church_reports_church_created ON church_reports (church_id, created_at);

-- Same lockdown as migration 0008: RLS on, no Data API grants.
ALTER TABLE public.church_reports ENABLE ROW LEVEL SECURITY;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        EXECUTE 'REVOKE ALL ON public.church_reports FROM anon';
        EXECUTE 'REVOKE ALL ON SEQUENCE public.church_reports_id_seq FROM anon';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        EXECUTE 'REVOKE ALL ON public.church_reports FROM authenticated';
        EXECUTE 'REVOKE ALL ON SEQUENCE public.church_reports_id_seq FROM authenticated';
    END IF;
END
$$;
