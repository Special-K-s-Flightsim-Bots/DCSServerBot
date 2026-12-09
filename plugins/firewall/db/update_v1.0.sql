-- ddos_blocks is the register of automatic blocks: one row per node and
-- address, applied_at the UTC time the block was applied. A row is the only
-- thing that makes an address in the shared 'DCS-blocked' rule expire; an
-- address in that rule without a row is a manual blacklist entry and stays.
CREATE TABLE IF NOT EXISTS ddos_blocks (
    id SERIAL PRIMARY KEY,
    node TEXT NOT NULL,
    ip TEXT NOT NULL,
    applied_at TIMESTAMP NOT NULL DEFAULT (NOW() AT TIME ZONE 'utc'),
    UNIQUE (node, ip)
);
CREATE INDEX IF NOT EXISTS idx_ddos_blocks_node ON ddos_blocks(node);
