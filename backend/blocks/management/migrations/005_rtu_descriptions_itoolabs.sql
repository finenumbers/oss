ALTER TABLE block_management.rtu_descriptions
    ADD COLUMN IF NOT EXISTS itoolabs TEXT;

CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_itoolabs
    ON block_management.rtu_descriptions (itoolabs);
