-- port_traffic holds one row per monitored port and protocol per collection
-- tick. bytes_in/bytes_out are the bytes transferred during that tick, not a
-- running total: a cumulative counter never reaches the baseline.
CREATE TABLE IF NOT EXISTS port_traffic (
    id SERIAL PRIMARY KEY,
    node TEXT NOT NULL,
    server_name TEXT NOT NULL,
    port INTEGER NOT NULL,
    protocol TEXT NOT NULL,
    bytes_in BIGINT NOT NULL DEFAULT 0,      -- inbound bytes during this tick
    bytes_out BIGINT NOT NULL DEFAULT 0,     -- outbound bytes during this tick
    packets_in BIGINT NOT NULL DEFAULT 0,
    packets_out BIGINT NOT NULL DEFAULT 0,
    unique_ips INTEGER NOT NULL DEFAULT 0,
    non_player_udp_ips INTEGER NOT NULL DEFAULT 0,
    connections INTEGER NOT NULL DEFAULT 0,
    players INTEGER NOT NULL DEFAULT 0,
    under_attack BOOLEAN NOT NULL DEFAULT FALSE,
    time TIMESTAMP NOT NULL DEFAULT (NOW() AT TIME ZONE 'utc')
);
CREATE INDEX IF NOT EXISTS idx_port_traffic_server_port ON port_traffic(server_name, port);
CREATE INDEX IF NOT EXISTS idx_port_traffic_time ON port_traffic(time);
CREATE INDEX IF NOT EXISTS idx_port_traffic_under_attack ON port_traffic(under_attack);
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
