-- V003: concurrent downloads (1.2.3). A running download is claimed by
-- one core process (claimed_by: that process's run id) and kept alive by
-- its heartbeat (heartbeat_at, touched every downloader tick). A row left
-- 'active' by a process that is gone (its heartbeat is stale) goes back
-- to 'pending' and resumes from its .part file; a live claim is never
-- taken over, so no row runs twice.

ALTER TABLE kiwix_downloads ADD COLUMN claimed_by TEXT;
ALTER TABLE kiwix_downloads ADD COLUMN heartbeat_at TIMESTAMPTZ;
