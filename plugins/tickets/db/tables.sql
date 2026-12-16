-- The ticket desk. First install only: an existing install moves through db/update_v<version>.sql.
-- The `tk_` prefix is not stylistic — plugins/tournament/db/tables.sql owns `tm_tickets`.

-- one conversation
CREATE TABLE IF NOT EXISTS tk_tickets (
    id                  SERIAL PRIMARY KEY,
    ticket_type         TEXT      NOT NULL,            -- a key of the config type list, frozen at open
    scope_token         TEXT,                          -- managed_by value; NULL = the untagged bucket
    site_key            TEXT,                          -- provenance/label only, never enforced
    server_name         TEXT,                          -- the server the ticket is about; NULL = none stated
    subject             TEXT      NOT NULL,
    reporter_key        TEXT      NOT NULL,            -- '<backend>:<subject>'
    reporter_discord_id BIGINT,                        -- filled when the backend is Discord
    reporter_name       TEXT      NOT NULL,            -- snapshot
    reporter_ucid       TEXT,                          -- snapshot; deliberately NO foreign key
    status              TEXT      NOT NULL DEFAULT 'open',   -- 'open' | 'accepted' | 'closed'
    opened_at           TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'utc'),
    updated_at          TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'utc'),
    accepted_at         TIMESTAMP,                     -- stamped by the first staff message
    accepted_by         TEXT,                          -- snapshot of that actor's name
    closed_at           TIMESTAMP,
    closed_by           TEXT,
    resolution          TEXT,
    resolution_hidden   BOOLEAN   NOT NULL DEFAULT FALSE,   -- keep the closing words from the reporter
    transcript          JSONB,                         -- frozen inside the close's own transaction
    discord_channel_id  BIGINT,
    discord_guild_id    BIGINT
);
CREATE INDEX IF NOT EXISTS tk_tickets_scope ON tk_tickets (scope_token, status);
CREATE INDEX IF NOT EXISTS tk_tickets_reporter ON tk_tickets (reporter_key, status);
CREATE UNIQUE INDEX IF NOT EXISTS tk_tickets_channel ON tk_tickets (discord_channel_id)
    WHERE discord_channel_id IS NOT NULL;

-- one message of the thread (the live record; the transcript is a render of these)
CREATE TABLE IF NOT EXISTS tk_ticket_messages (
    id                 SERIAL PRIMARY KEY,
    ticket_id          INTEGER   NOT NULL REFERENCES tk_tickets (id) ON DELETE CASCADE,
    author_key         TEXT      NOT NULL,
    author_name        TEXT      NOT NULL,   -- snapshot
    author_kind        TEXT      NOT NULL,   -- 'reporter' | 'staff' | 'system'
    hidden             BOOLEAN   NOT NULL DEFAULT FALSE,   -- a staff note: never rendered to a reporter
    body               TEXT      NOT NULL,
    source             TEXT      NOT NULL,   -- 'web' | 'console' | 'discord'
    discord_message_id BIGINT,
    created_at         TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'utc')
);
CREATE INDEX IF NOT EXISTS tk_ticket_messages_ticket ON tk_ticket_messages (ticket_id, created_at);
-- the mirror's idempotence: the bot inserts its own channel post WITH the id it got back, so
-- `ON CONFLICT (discord_message_id) WHERE discord_message_id IS NOT NULL DO NOTHING` skips it
-- instead of duplicating the thread
CREATE UNIQUE INDEX IF NOT EXISTS tk_ticket_messages_discord ON tk_ticket_messages (discord_message_id)
    WHERE discord_message_id IS NOT NULL;

-- one file of the thread: a row per upload, the bytes under <attachments.dir>/<ticket_id>/
CREATE TABLE IF NOT EXISTS tk_ticket_attachments (
    id            SERIAL PRIMARY KEY,
    ticket_id     INTEGER   NOT NULL REFERENCES tk_tickets (id) ON DELETE CASCADE,
    message_id    INTEGER   REFERENCES tk_ticket_messages (id) ON DELETE CASCADE,
    uploader_key  TEXT      NOT NULL,
    uploader_name TEXT      NOT NULL,   -- snapshot
    filename      TEXT      NOT NULL,   -- the ORIGINAL client name: what a download answers with
    stored_name   TEXT      NOT NULL,   -- uuid4 hex + the validated suffix: the name ON DISK
    size_bytes    BIGINT    NOT NULL,
    mime          TEXT,
    created_at    TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'utc'),
    wiped_at      TIMESTAMP             -- stamped when the ticket closed; the name is kept
);
CREATE INDEX IF NOT EXISTS tk_ticket_attachments_ticket ON tk_ticket_attachments (ticket_id, created_at);
CREATE INDEX IF NOT EXISTS tk_ticket_attachments_message ON tk_ticket_attachments (message_id);
CREATE UNIQUE INDEX IF NOT EXISTS tk_ticket_attachments_stored
    ON tk_ticket_attachments (ticket_id, stored_name);

-- who has seen which ticket (the unread badge)
CREATE TABLE IF NOT EXISTS tk_ticket_views (
    ticket_id  INTEGER   NOT NULL REFERENCES tk_tickets (id) ON DELETE CASCADE,
    viewer_key TEXT      NOT NULL,
    seen_at    TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'utc'),
    PRIMARY KEY (ticket_id, viewer_key)
);

-- the panel message per server, so the panel EDITS the posted one instead of stacking a second
CREATE TABLE IF NOT EXISTS tk_panels (
    server_name TEXT PRIMARY KEY,
    channel_id  BIGINT NOT NULL,
    message_id  BIGINT NOT NULL
);
