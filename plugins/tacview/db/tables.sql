-- Replay index: one row per recording on disk and one row per aircraft in it.
-- root is the absolute export directory the recording was indexed from: one node can serve several
-- instances, each with its own directory, and each keeps its own rows.
-- A directory shared by two instances stays one set of rows; server_name then names whichever
-- instance wrote that row last.

CREATE TABLE IF NOT EXISTS tacview_recordings (
    id SERIAL PRIMARY KEY,
    node_name TEXT NOT NULL,
    -- NULL when the export directory is shared by several instances: the file cannot be attributed
    -- to one of them, and such a recording still belongs to the node's library (the page's scope
    -- admits it, the server filter never matches it).
    server_name TEXT,
    root TEXT NOT NULL,
    path TEXT NOT NULL,
    size BIGINT NOT NULL,
    mtime DOUBLE PRECISION NOT NULL,
    title TEXT,
    reference_time TIMESTAMP NOT NULL,
    recording_time TIMESTAMP,
    duration DOUBLE PRECISION NOT NULL DEFAULT 0,
    data_source TEXT,
    data_recorder TEXT,
    indexed_at TIMESTAMP NOT NULL DEFAULT (NOW() AT TIME ZONE 'utc'),
    -- two roots can hold the same relative path, so the root is part of the identity
    UNIQUE (node_name, root, path)
);
CREATE INDEX IF NOT EXISTS idx_tacview_recordings_server ON tacview_recordings (server_name);
CREATE INDEX IF NOT EXISTS idx_tacview_recordings_time ON tacview_recordings (reference_time DESC);
-- the moment a recording was made: what the replay list prints and sorts by
CREATE INDEX IF NOT EXISTS idx_tacview_recordings_recorded
    ON tacview_recordings ((COALESCE(recording_time, reference_time)) DESC);
CREATE INDEX IF NOT EXISTS idx_tacview_recordings_node ON tacview_recordings (node_name);

-- group_name is the ACMI Group property: GROUP is a reserved word in SQL.
CREATE TABLE IF NOT EXISTS tacview_aircraft (
    id SERIAL PRIMARY KEY,
    recording_id INTEGER NOT NULL,
    object_id BIGINT NOT NULL,
    type TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    pilot TEXT NOT NULL,
    -- the UCID the pilot name resolved to at the recording's own time; NULL when it cannot be
    -- resolved (an AI name, a nick two UCIDs carried, or a row written before resolution existed).
    -- No foreign key: players rows may be pruned and a recording must outlive that.
    player_ucid TEXT,
    group_name TEXT NOT NULL DEFAULT '',
    created_offset DOUBLE PRECISION NOT NULL,
    deleted_offset DOUBLE PRECISION NOT NULL,
    FOREIGN KEY (recording_id) REFERENCES tacview_recordings (id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_tacview_aircraft_recording ON tacview_aircraft (recording_id);
CREATE INDEX IF NOT EXISTS idx_tacview_aircraft_pilot ON tacview_aircraft (LOWER(pilot));

-- One row per interval boundary of a recording: the accumulated object state at that frame, so a clip
-- can resume the parse there instead of from the file's first byte. The primary key serves the
-- "nearest checkpoint at or before this offset" read, and the cascade answers every lifecycle event
-- (prune, rename, a row deleted by hand) in one clause.
CREATE TABLE IF NOT EXISTS tacview_checkpoints (
    recording_id INTEGER NOT NULL
        REFERENCES tacview_recordings (id) ON DELETE CASCADE,
    -- the frame's own offset, i.e. the time the state belongs to
    offset_seconds DOUBLE PRECISION NOT NULL,
    -- the frame header EXACTLY as it stands in the file ("#594.0"), the reader's anchor
    marker TEXT NOT NULL,
    -- zlib(payload): the merged object state, ordered; see core/tacview/checkpoint.py
    state BYTEA NOT NULL,
    -- the file this state is valid for. size is compared against the node's own total,
    -- fingerprint against the first 4096 bytes of the stored file.
    source_size BIGINT NOT NULL,
    source_fingerprint TEXT NOT NULL,
    PRIMARY KEY (recording_id, offset_seconds)
);
