-- 1.0 -> 1.1: confirmed findings keep the Tacview clip of the player's whole flight.
CREATE TABLE IF NOT EXISTS ac_clips (
    id SERIAL PRIMARY KEY,
    flag_id INTEGER NOT NULL,
    session_id INTEGER NOT NULL,
    ucid TEXT NOT NULL,
    recording_id INTEGER,
    path TEXT NOT NULL,
    start_s DOUBLE PRECISION,
    end_s DOUBLE PRECISION,
    created TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'utc'),
    UNIQUE (flag_id, recording_id),
    FOREIGN KEY (flag_id) REFERENCES ac_flags(id) ON UPDATE CASCADE ON DELETE CASCADE,
    FOREIGN KEY (session_id) REFERENCES ac_sessions(id) ON UPDATE CASCADE ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_ac_clips_flag ON ac_clips(flag_id);

-- ac_incidents is already present in 1.0; repeated idempotently so the step stays complete.
CREATE TABLE IF NOT EXISTS ac_incidents (
    id SERIAL PRIMARY KEY,
    server_name TEXT NOT NULL,
    mission_name TEXT,
    detector TEXT NOT NULL,
    severity TEXT NOT NULL,
    mission_time DOUBLE PRECISION,
    created TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'utc'),
    payload JSONB,
    detail TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    FOREIGN KEY (server_name) REFERENCES servers (server_name) ON UPDATE CASCADE ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_ac_incidents_server ON ac_incidents(server_name, created);
