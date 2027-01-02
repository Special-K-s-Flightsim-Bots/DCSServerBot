-- A screenshot records the capture that triggered it: takeoff, or a detector finding and its evidence.
ALTER TABLE ac_screenshots ADD COLUMN IF NOT EXISTS kind TEXT;
ALTER TABLE ac_screenshots ADD COLUMN IF NOT EXISTS evidence_id INTEGER
    REFERENCES ac_evidence(id) ON DELETE SET NULL;
