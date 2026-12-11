-- V001: the kiwix plugin's schema (runs with search_path = plugin_kiwix, public).
--
-- Four tables:
--   kiwix_server    singleton — server registration + last-observed state
--                   (the jellyfin-blueprint row; zims_signature makes the
--                   ZIM file set part of the container drift signature).
--   kiwix_zims      local catalog cache, refreshed by the watchdog from
--                   /catalog/v2/entries — what search targets and the
--                   Library tab's shelf render from.
--   kiwix_lookups   voice/chat lookup audit: instant extract + (later)
--                   the background summary; retention-reaped.
--   kiwix_downloads the archive download queue (Range-resumable).
--
-- No foreign keys into core tables. desired_state / download status are
-- CHECKed where the set is closed and plugin-owned; observed server
-- status stays app-validated (open vocabulary, shared with the other
-- server plugins).

CREATE TABLE kiwix_server (
    id               SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),

    managed          BOOLEAN     NOT NULL DEFAULT TRUE,
    container_name   TEXT        NOT NULL DEFAULT 'domovoi-kiwix',
    image_tag        TEXT        NOT NULL DEFAULT 'ghcr.io/kiwix/kiwix-serve:latest',
    http_port        INTEGER     NOT NULL DEFAULT 9467,
    external_url     TEXT,
    zims_signature   TEXT,

    desired_state    TEXT        NOT NULL DEFAULT 'running'
                     CHECK (desired_state IN ('running', 'stopped')),

    status           TEXT        NOT NULL DEFAULT 'unknown',
    container_state  TEXT,
    book_count       INTEGER,
    last_error       TEXT,
    last_checked_at  TIMESTAMPTZ,
    last_online_at   TIMESTAMPTZ,

    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE kiwix_zims (
    name             TEXT PRIMARY KEY,       -- ZIM name = URL identity
    uuid             TEXT,
    title            TEXT NOT NULL DEFAULT '',
    description      TEXT NOT NULL DEFAULT '',
    language         TEXT NOT NULL DEFAULT '',
    category         TEXT NOT NULL DEFAULT '',
    tags             TEXT NOT NULL DEFAULT '',   -- semicolon-joined, verbatim
    has_fts          BOOLEAN NOT NULL DEFAULT TRUE,
    size_bytes       BIGINT NOT NULL DEFAULT 0,
    article_count    INTEGER NOT NULL DEFAULT 0,
    media_count      INTEGER NOT NULL DEFAULT 0,
    illustration_path TEXT NOT NULL DEFAULT '',
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE kiwix_lookups (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    room_id       TEXT,
    origin        TEXT NOT NULL DEFAULT 'voice',   -- app-validated: voice|chat|web
    question      TEXT NOT NULL,
    article_title TEXT,
    book_name     TEXT,
    article_path  TEXT,
    extract       TEXT,
    summary       TEXT,
    -- app-validated open set: extract_only|summarizing|done|failed|no_results
    status        TEXT NOT NULL DEFAULT 'extract_only',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX idx_kiwix_lookups_created ON kiwix_lookups (created_at DESC);

CREATE TABLE kiwix_downloads (
    id               BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    url              TEXT NOT NULL,
    book_name        TEXT NOT NULL,
    title            TEXT NOT NULL DEFAULT '',
    dest_filename    TEXT NOT NULL,
    total_bytes      BIGINT NOT NULL DEFAULT 0,
    downloaded_bytes BIGINT NOT NULL DEFAULT 0,
    status           TEXT NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending', 'active', 'done',
                                       'failed', 'cancelled')),
    error            TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX idx_kiwix_downloads_status ON kiwix_downloads (status, id);
