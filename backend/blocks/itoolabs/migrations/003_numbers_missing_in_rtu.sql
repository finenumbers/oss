ALTER TABLE block_itoolabs.numbers
    ADD COLUMN IF NOT EXISTS missing_in_rtu TEXT;

CREATE INDEX IF NOT EXISTS idx_itoolabs_numbers_missing_in_rtu
    ON block_itoolabs.numbers (missing_in_rtu);
