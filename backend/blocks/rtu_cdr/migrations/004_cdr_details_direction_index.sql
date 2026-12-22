-- Add indexes on `call_type` and `direction` for fast faceting and filtering in "Трафик РТУ → Детализация".
-- Propagate automatically to all existing and future monthly partitions.

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_call_type
    ON block_rtu_cdr.cdr_details (call_type);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_direction
    ON block_rtu_cdr.cdr_details (direction);
