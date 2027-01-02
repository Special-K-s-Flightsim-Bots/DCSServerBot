-- Evidence store for behavioural cheat detection. Append-only: a finding is never deleted,
-- a review decision is a status change.
CREATE TABLE IF NOT EXISTS ac_sessions (
    id SERIAL PRIMARY KEY,
    ucid TEXT NOT NULL,
    server_name TEXT NOT NULL,
    mission_name TEXT,
    started TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'utc'),
    ended TIMESTAMP,
    samples INTEGER NOT NULL DEFAULT 0,
    agent_state TEXT,
    agent_version TEXT,
    FOREIGN KEY (server_name) REFERENCES servers (server_name) ON UPDATE CASCADE ON DELETE CASCADE,
    FOREIGN KEY (ucid) REFERENCES players (ucid) ON UPDATE CASCADE ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_ac_sessions_ucid ON ac_sessions(ucid);
CREATE INDEX IF NOT EXISTS idx_ac_sessions_server ON ac_sessions(server_name, started);

CREATE TABLE IF NOT EXISTS ac_evidence (
    id SERIAL PRIMARY KEY,
    session_id INTEGER NOT NULL,
    detector TEXT NOT NULL,
    severity TEXT NOT NULL,
    mission_time DOUBLE PRECISION,
    created TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'utc'),
    measured JSONB,
    expected JSONB,
    detail TEXT,
    evidence_ref TEXT,
    FOREIGN KEY (session_id) REFERENCES ac_sessions(id) ON UPDATE CASCADE ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_ac_evidence_session ON ac_evidence(session_id);
CREATE INDEX IF NOT EXISTS idx_ac_evidence_detector ON ac_evidence(detector, created);

CREATE TABLE IF NOT EXISTS ac_flags (
    id SERIAL PRIMARY KEY,
    ucid TEXT NOT NULL,
    session_id INTEGER NOT NULL,
    severity TEXT NOT NULL,
    score DOUBLE PRECISION NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'open',
    opened TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'utc'),
    closed TIMESTAMP,
    reviewer TEXT,
    decision TEXT,
    note TEXT,
    review_note TEXT,
    FOREIGN KEY (ucid) REFERENCES players (ucid) ON UPDATE CASCADE ON DELETE CASCADE,
    FOREIGN KEY (session_id) REFERENCES ac_sessions(id) ON UPDATE CASCADE ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_ac_flags_open ON ac_flags(status, opened);
CREATE INDEX IF NOT EXISTS idx_ac_flags_ucid ON ac_flags(ucid);

-- Incidents that cannot be attributed to a player: ac_sessions and ac_flags both require a ucid.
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

CREATE TABLE IF NOT EXISTS ac_screenshots (
    id SERIAL PRIMARY KEY,
    session_id INTEGER NOT NULL,
    ucid TEXT NOT NULL,
    path TEXT,
    mission_time DOUBLE PRECISION,
    kind TEXT,
    evidence_id INTEGER,
    created TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'utc'),
    FOREIGN KEY (session_id) REFERENCES ac_sessions(id) ON UPDATE CASCADE ON DELETE CASCADE,
    FOREIGN KEY (evidence_id) REFERENCES ac_evidence(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_ac_screenshots_session ON ac_screenshots(session_id);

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
