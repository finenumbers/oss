-- GIN trigram index on `full_number` for fast substring search across ABC + local number.

CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_numbers_full_trgm
    ON block_management.rtu_numbers USING gin (full_number gin_trgm_ops);
