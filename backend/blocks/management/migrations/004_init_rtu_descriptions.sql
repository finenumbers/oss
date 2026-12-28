CREATE TABLE IF NOT EXISTS block_management.rtu_description_manual (
    full_number TEXT PRIMARY KEY,
    category TEXT,
    supplier TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_manual_category
    ON block_management.rtu_description_manual (category);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_manual_supplier
    ON block_management.rtu_description_manual (supplier);

CREATE TABLE IF NOT EXISTS block_management.rtu_descriptions (
    sort_key TEXT PRIMARY KEY,
    equipment_id INTEGER NOT NULL,
    full_number TEXT NOT NULL,
    category TEXT,
    supplier TEXT,
    source TEXT NOT NULL,
    city TEXT,
    region TEXT,
    abc TEXT,
    local_number TEXT,
    client TEXT,
    channels INTEGER,
    operator TEXT,
    geography TEXT,
    equipment_name TEXT NOT NULL,
    status TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_abc_sort
    ON block_management.rtu_descriptions (abc ASC NULLS LAST, sort_key ASC);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_full_number
    ON block_management.rtu_descriptions (full_number);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_equipment_id
    ON block_management.rtu_descriptions (equipment_id);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_category
    ON block_management.rtu_descriptions (category);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_supplier
    ON block_management.rtu_descriptions (supplier);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_source
    ON block_management.rtu_descriptions (source);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_city
    ON block_management.rtu_descriptions (city);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_region
    ON block_management.rtu_descriptions (region);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_channels
    ON block_management.rtu_descriptions (channels);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_operator
    ON block_management.rtu_descriptions (operator);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_status
    ON block_management.rtu_descriptions (status);

CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_category_trgm
    ON block_management.rtu_descriptions USING gin (category gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_supplier_trgm
    ON block_management.rtu_descriptions USING gin (supplier gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_source_trgm
    ON block_management.rtu_descriptions USING gin (source gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_city_trgm
    ON block_management.rtu_descriptions USING gin (city gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_region_trgm
    ON block_management.rtu_descriptions USING gin (region gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_abc_trgm
    ON block_management.rtu_descriptions USING gin (abc gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_local_trgm
    ON block_management.rtu_descriptions USING gin (local_number gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_full_trgm
    ON block_management.rtu_descriptions USING gin (full_number gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_client_trgm
    ON block_management.rtu_descriptions USING gin (client gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_operator_trgm
    ON block_management.rtu_descriptions USING gin (operator gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_geo_trgm
    ON block_management.rtu_descriptions USING gin (geography gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_desc_eq_name_trgm
    ON block_management.rtu_descriptions USING gin (equipment_name gin_trgm_ops);
