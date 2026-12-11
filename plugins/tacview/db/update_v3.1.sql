-- Makes an existing Tacview installation (3.1) carry the replay checkpoints: one row per interval
-- boundary of a recording, holding the accumulated object state at that frame so a clip can resume
-- the parse there instead of from the file's first byte.
-- The primary key serves the "nearest checkpoint at or before this offset" read, and the cascade
-- answers every lifecycle event (prune, rename, a row deleted by hand) in one clause.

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
