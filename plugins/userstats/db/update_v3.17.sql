CREATE MATERIALIZED VIEW IF NOT EXISTS mv_player_first_seen AS
    SELECT m.server_name,
           s.player_ucid,
           MIN(s.hop_on) AS first_seen
      FROM statistics s
      JOIN missions m ON s.mission_id = m.id
     GROUP BY 1, 2;
CREATE UNIQUE INDEX IF NOT EXISTS idx_mv_player_first_seen ON mv_player_first_seen (server_name, player_ucid);
