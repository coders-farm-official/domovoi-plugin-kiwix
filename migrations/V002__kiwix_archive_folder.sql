-- V002: where the managed server's archives live, as the watchdog last saw
-- the "Archive folder" setting (~ expanded). The Library tab names it in
-- the empty-library line ("drop .zim files into <folder>"); it is read by
-- the household-tier overview only, never by an open route or a realtime
-- snapshot. NULL until the first reconcile, and while Domovoi doesn't
-- manage the server.

ALTER TABLE kiwix_server ADD COLUMN archive_folder TEXT;
