-- Per-table autovacuum thresholds for nodestats: vacuum at 5% changed, analyze at 2%.
-- nodestats is created by this plugin, and a hop may run before that: to_regclass keeps it safe.
DO $$
BEGIN
    IF to_regclass('nodestats') IS NOT NULL THEN
        ALTER TABLE nodestats SET (autovacuum_vacuum_scale_factor = 0.05,
                                   autovacuum_analyze_scale_factor = 0.02);
    END IF;
END
$$;
