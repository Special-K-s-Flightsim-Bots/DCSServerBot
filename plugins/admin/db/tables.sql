CREATE TABLE nodestats (
    id SERIAL PRIMARY KEY,
    node TEXT NOT NULL,
    pool TEXT NOT NULL DEFAULT 'AsyncPool',
    pool_available INTEGER NOT NULL,
    requests_queued INTEGER NOT NULL,
    requests_wait_ms INTEGER NOT NULL,
    dcs_queue INTEGER NOT NULL,
    asyncio_queue INTEGER NOT NULL,
    time TIMESTAMP NOT NULL DEFAULT (NOW() AT TIME ZONE 'utc')
);
CREATE INDEX IF NOT EXISTS idx_nodestats_node ON nodestats(node);
CREATE INDEX IF NOT EXISTS idx_nodestats_time ON nodestats(time);
ALTER TABLE nodestats SET (autovacuum_vacuum_scale_factor = 0.05,
                           autovacuum_analyze_scale_factor = 0.02);
