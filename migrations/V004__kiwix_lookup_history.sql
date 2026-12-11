-- V004: lookup History (1.3.0). Every lookup is recorded, failures
-- included, with enough to check by hand what the plugin concluded:
-- the words sent to Kiwix, the books searched (by language group) and
-- the books left out with why, the top candidates, the decision and its
-- reason, the answer given, timings, and a "this answer was wrong" flag.
--
-- The existing feed reads the same rows (the columns it reads are
-- unchanged); every new column is nullable or has a default, so 1.2.x
-- code still runs against this schema. person_id is a soft reference to
-- the core's people (no foreign key across schemas) and is shown to
-- admins only; rows are reaped after "Lookup history (days)".

ALTER TABLE kiwix_lookups ADD COLUMN search_pattern  TEXT;
ALTER TABLE kiwix_lookups ADD COLUMN person_id       BIGINT;
-- {"groups": [{"language", "books": [{"uuid","name","title"}], "outcome"}],
--  "skipped": [{"name","title","reason"}]}
ALTER TABLE kiwix_lookups ADD COLUMN books           JSONB;
-- [{"title","book","book_uuid","path","snippet"}], best first, capped.
ALTER TABLE kiwix_lookups ADD COLUMN candidates      JSONB;
ALTER TABLE kiwix_lookups ADD COLUMN decision        TEXT;
ALTER TABLE kiwix_lookups ADD COLUMN decision_reason TEXT;
ALTER TABLE kiwix_lookups ADD COLUMN answer          TEXT;
ALTER TABLE kiwix_lookups ADD COLUMN summary_model   TEXT;
ALTER TABLE kiwix_lookups ADD COLUMN search_ms       INTEGER;
ALTER TABLE kiwix_lookups ADD COLUMN fetch_ms        INTEGER;
ALTER TABLE kiwix_lookups ADD COLUMN summary_ms      INTEGER;
ALTER TABLE kiwix_lookups ADD COLUMN wrong           BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE kiwix_lookups ADD COLUMN wrong_note      TEXT;
ALTER TABLE kiwix_lookups ADD COLUMN wrong_at        TIMESTAMPTZ;

CREATE INDEX idx_kiwix_lookups_room   ON kiwix_lookups (room_id, created_at DESC);
CREATE INDEX idx_kiwix_lookups_status ON kiwix_lookups (status, created_at DESC);
CREATE INDEX idx_kiwix_lookups_book   ON kiwix_lookups (book_name, created_at DESC);
