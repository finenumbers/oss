CREATE SCHEMA IF NOT EXISTS block_numbering;

CREATE TABLE IF NOT EXISTS block_numbering.free_numbers (
    sort_key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    full_number TEXT NOT NULL,
    city TEXT,
    region TEXT,
    abc TEXT,
    local_number TEXT,
    purchase_price NUMERIC(12, 2),
    monthly_fee NUMERIC(12, 2),
    mask TEXT,
    mask_type TEXT,
    sale_price TEXT,
    premium_price INTEGER,
    operator TEXT,
    geography TEXT
);

CREATE INDEX IF NOT EXISTS idx_numbering_free_abc_sort
    ON block_numbering.free_numbers (abc ASC NULLS LAST, sort_key ASC);
CREATE INDEX IF NOT EXISTS idx_numbering_free_source
    ON block_numbering.free_numbers (source);
CREATE INDEX IF NOT EXISTS idx_numbering_free_city
    ON block_numbering.free_numbers (city);
CREATE INDEX IF NOT EXISTS idx_numbering_free_region
    ON block_numbering.free_numbers (region);
CREATE INDEX IF NOT EXISTS idx_numbering_free_mask
    ON block_numbering.free_numbers (mask);
CREATE INDEX IF NOT EXISTS idx_numbering_free_mask_type
    ON block_numbering.free_numbers (mask_type);
CREATE INDEX IF NOT EXISTS idx_numbering_free_purchase_price
    ON block_numbering.free_numbers (purchase_price);
CREATE INDEX IF NOT EXISTS idx_numbering_free_monthly_fee
    ON block_numbering.free_numbers (monthly_fee);
CREATE INDEX IF NOT EXISTS idx_numbering_free_operator
    ON block_numbering.free_numbers (operator);

CREATE INDEX IF NOT EXISTS idx_numbering_free_city_trgm
    ON block_numbering.free_numbers USING gin (city gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_numbering_free_region_trgm
    ON block_numbering.free_numbers USING gin (region gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_numbering_free_abc_trgm
    ON block_numbering.free_numbers USING gin (abc gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_numbering_free_local_trgm
    ON block_numbering.free_numbers USING gin (local_number gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_numbering_free_full_trgm
    ON block_numbering.free_numbers USING gin (full_number gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_numbering_free_mask_trgm
    ON block_numbering.free_numbers USING gin (mask gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_numbering_free_operator_trgm
    ON block_numbering.free_numbers USING gin (operator gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_numbering_free_geo_trgm
    ON block_numbering.free_numbers USING gin (geography gin_trgm_ops);

CREATE TABLE IF NOT EXISTS block_numbering.purchased_numbers (
    sort_key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    full_number TEXT NOT NULL,
    city TEXT,
    region TEXT,
    abc TEXT,
    local_number TEXT,
    purchase_price NUMERIC(12, 2),
    monthly_fee NUMERIC(12, 2),
    mask TEXT,
    mask_type TEXT,
    sale_price TEXT,
    premium_price INTEGER,
    operator TEXT,
    geography TEXT
);

CREATE INDEX IF NOT EXISTS idx_numbering_purchased_abc_sort
    ON block_numbering.purchased_numbers (abc ASC NULLS LAST, sort_key ASC);
CREATE INDEX IF NOT EXISTS idx_numbering_purchased_source
    ON block_numbering.purchased_numbers (source);
CREATE INDEX IF NOT EXISTS idx_numbering_purchased_city
    ON block_numbering.purchased_numbers (city);
CREATE INDEX IF NOT EXISTS idx_numbering_purchased_region
    ON block_numbering.purchased_numbers (region);
CREATE INDEX IF NOT EXISTS idx_numbering_purchased_mask
    ON block_numbering.purchased_numbers (mask);
CREATE INDEX IF NOT EXISTS idx_numbering_purchased_mask_type
    ON block_numbering.purchased_numbers (mask_type);
CREATE INDEX IF NOT EXISTS idx_numbering_purchased_purchase_price
    ON block_numbering.purchased_numbers (purchase_price);
CREATE INDEX IF NOT EXISTS idx_numbering_purchased_monthly_fee
    ON block_numbering.purchased_numbers (monthly_fee);
CREATE INDEX IF NOT EXISTS idx_numbering_purchased_operator
    ON block_numbering.purchased_numbers (operator);

CREATE INDEX IF NOT EXISTS idx_numbering_purchased_city_trgm
    ON block_numbering.purchased_numbers USING gin (city gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_numbering_purchased_region_trgm
    ON block_numbering.purchased_numbers USING gin (region gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_numbering_purchased_abc_trgm
    ON block_numbering.purchased_numbers USING gin (abc gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_numbering_purchased_local_trgm
    ON block_numbering.purchased_numbers USING gin (local_number gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_numbering_purchased_full_trgm
    ON block_numbering.purchased_numbers USING gin (full_number gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_numbering_purchased_mask_trgm
    ON block_numbering.purchased_numbers USING gin (mask gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_numbering_purchased_operator_trgm
    ON block_numbering.purchased_numbers USING gin (operator gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_numbering_purchased_geo_trgm
    ON block_numbering.purchased_numbers USING gin (geography gin_trgm_ops);

CREATE TABLE IF NOT EXISTS block_numbering.sync_stages (
    stage_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    target TEXT NOT NULL,
    stage_order INTEGER NOT NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL,
    progress TEXT,
    rows_loaded INTEGER,
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    duration_sec NUMERIC(10, 2),
    details TEXT
);

CREATE INDEX IF NOT EXISTS idx_numbering_sync_stages_source_order
    ON block_numbering.sync_stages (source, stage_order);
CREATE INDEX IF NOT EXISTS idx_numbering_sync_stages_status
    ON block_numbering.sync_stages (status);

CREATE TABLE IF NOT EXISTS block_numbering.sync_history (
    id BIGSERIAL PRIMARY KEY,
    run_id TEXT NOT NULL,
    source TEXT NOT NULL,
    target TEXT NOT NULL,
    stage_order INTEGER NOT NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL,
    progress TEXT,
    rows_loaded INTEGER,
    started_at TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ,
    duration_sec NUMERIC(10, 2),
    details TEXT
);

CREATE INDEX IF NOT EXISTS idx_numbering_sync_history_started
    ON block_numbering.sync_history (started_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_numbering_sync_history_source
    ON block_numbering.sync_history (source);
CREATE INDEX IF NOT EXISTS idx_numbering_sync_history_status
    ON block_numbering.sync_history (status);
