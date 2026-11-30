CREATE TABLE IF NOT EXISTS squadron_applications (
    id SERIAL PRIMARY KEY,
    squadron_id INTEGER NOT NULL REFERENCES squadrons(id) ON DELETE CASCADE,
    player_ucid TEXT NOT NULL REFERENCES players(ucid) ON UPDATE CASCADE ON DELETE CASCADE,
    message TEXT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TIMESTAMP NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
    decided_at TIMESTAMP NULL,
    decided_by_ucid TEXT NULL,
    decision_note TEXT NULL,
    decided_via TEXT NULL
);
-- one PENDING application per pilot per squadron: a decided row stays as history, so a pilot may
-- apply again later without the earlier answer vanishing
CREATE UNIQUE INDEX IF NOT EXISTS idx_squadron_applications_pending
    ON squadron_applications (squadron_id, player_ucid) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS idx_squadron_applications_inbox
    ON squadron_applications (squadron_id, status, created_at DESC);
-- A database that already carries the column keeps it NULLABLE and without a default: ADD COLUMN
-- IF NOT EXISTS is then a no-op, so the rows and the column's own constraints are normalised here
-- or a fresh install and an upgraded one disagree on the same column.
ALTER TABLE squadrons ADD COLUMN IF NOT EXISTS image_url TEXT NOT NULL DEFAULT '';
UPDATE squadrons SET image_url = '' WHERE image_url IS NULL;
ALTER TABLE squadrons ALTER COLUMN image_url SET DEFAULT '';
ALTER TABLE squadrons ALTER COLUMN image_url SET NOT NULL;
