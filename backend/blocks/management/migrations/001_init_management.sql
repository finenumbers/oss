CREATE SCHEMA IF NOT EXISTS block_management;

CREATE TABLE IF NOT EXISTS block_management.rtu_numbers (
    sort_key TEXT PRIMARY KEY,
    equipment_id INTEGER NOT NULL,
    full_number TEXT NOT NULL,
    city TEXT,
    region TEXT,
    abc TEXT,
    local_number TEXT,
    client TEXT,
    channels INTEGER,
    mask TEXT,
    mask_type TEXT,
    sale_price TEXT,
    premium_price INTEGER,
    operator TEXT,
    geography TEXT,
    equipment_name TEXT NOT NULL,
    status TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_numbers_abc_sort
    ON block_management.rtu_numbers (abc ASC NULLS LAST, sort_key ASC);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_numbers_city
    ON block_management.rtu_numbers (city);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_numbers_region
    ON block_management.rtu_numbers (region);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_numbers_mask
    ON block_management.rtu_numbers (mask);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_numbers_mask_type
    ON block_management.rtu_numbers (mask_type);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_numbers_status
    ON block_management.rtu_numbers (status);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_numbers_channels
    ON block_management.rtu_numbers (channels);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_numbers_operator
    ON block_management.rtu_numbers (operator);

CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_numbers_city_trgm
    ON block_management.rtu_numbers USING gin (city gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_numbers_region_trgm
    ON block_management.rtu_numbers USING gin (region gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_numbers_abc_trgm
    ON block_management.rtu_numbers USING gin (abc gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_numbers_local_trgm
    ON block_management.rtu_numbers USING gin (local_number gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_numbers_client_trgm
    ON block_management.rtu_numbers USING gin (client gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_numbers_mask_trgm
    ON block_management.rtu_numbers USING gin (mask gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_numbers_operator_trgm
    ON block_management.rtu_numbers USING gin (operator gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_numbers_geo_trgm
    ON block_management.rtu_numbers USING gin (geography gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_numbers_eq_name_trgm
    ON block_management.rtu_numbers USING gin (equipment_name gin_trgm_ops);
