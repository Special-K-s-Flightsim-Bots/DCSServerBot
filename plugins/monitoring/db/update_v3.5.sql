-- Per-table autovacuum thresholds for serverstats: vacuum at 5% changed, analyze at 2%.
ALTER TABLE serverstats SET (autovacuum_vacuum_scale_factor = 0.05,
                             autovacuum_analyze_scale_factor = 0.02);
