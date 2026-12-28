ALTER TABLE block_variables.marking
    ADD COLUMN IF NOT EXISTS missing_mintsifry BOOLEAN NOT NULL DEFAULT FALSE;

CREATE INDEX IF NOT EXISTS idx_variables_marking_missing_mintsifry
    ON block_variables.marking (missing_mintsifry);
