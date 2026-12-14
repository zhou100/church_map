-- Closing wrong-info reports (#160 follow-up to 0013). The owner marks an open
-- report resolved or dismissed through PATCH /api/admin/reports/{id}
-- (X-Crawl-Token). 0013's `note` is the visitor's words; the reviewer's note
-- gets its own column so neither overwrites the other. `closed_at` records
-- when the decision was made. Both stay NULL while a report is open.
--
-- Still no reviewer identity, IP address or contact detail: the crawl token is
-- the only admin credential and it names nobody.
ALTER TABLE church_reports
    ADD COLUMN IF NOT EXISTS resolution_note TEXT CHECK (char_length(resolution_note) <= 280),
    ADD COLUMN IF NOT EXISTS closed_at       TIMESTAMPTZ;

-- An open report has no decision; a closed one always has its time. NOT VALID:
-- the check binds every write from here on without failing the migration on a
-- row someone may have closed by hand before this column existed (no
-- closed_at is invented for it).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conname = 'church_reports_closed_at_matches_status') THEN
        ALTER TABLE church_reports
            ADD CONSTRAINT church_reports_closed_at_matches_status CHECK (
                (status = 'open' AND closed_at IS NULL AND resolution_note IS NULL)
                OR (status <> 'open' AND closed_at IS NOT NULL)) NOT VALID;
    END IF;
END
$$;
