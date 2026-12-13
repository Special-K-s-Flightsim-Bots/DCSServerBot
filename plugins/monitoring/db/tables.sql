CREATE TABLE IF NOT EXISTS serverstats (
    id SERIAL PRIMARY KEY,
    node TEXT NOT NULL,
    server_name TEXT NOT NULL,
    mission_id INTEGER NOT NULL,
    users INTEGER NOT NULL,
    status TEXT NOT NULL,
    mission_time INTEGER,
    cpu NUMERIC(7,2) NOT NULL,
    mem_total NUMERIC NOT NULL,
    mem_ram NUMERIC NOT NULL,
    read_bytes NUMERIC NOT NULL,
    write_bytes NUMERIC NOT NULL,
    bytes_sent NUMERIC NOT NULL,
    bytes_recv NUMERIC NOT NULL,
    fps NUMERIC(7,2) NOT NULL,
    ping NUMERIC NULL,
    time TIMESTAMP NOT NULL DEFAULT (NOW() AT TIME ZONE 'utc'),
    FOREIGN KEY (server_name) REFERENCES servers (server_name) ON UPDATE CASCADE ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_serverstats_server_name ON serverstats(server_name);
CREATE INDEX IF NOT EXISTS idx_serverstats_server_time ON serverstats(time);
ALTER TABLE serverstats SET (autovacuum_vacuum_scale_factor = 0.05,
                             autovacuum_analyze_scale_factor = 0.02);
