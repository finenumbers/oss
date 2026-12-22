-- Add index on `call_status` for fast faceting and filtering in "Трафик РТУ → Детализация".
-- Propagates automatically to all existing and future monthly partitions.

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_call_status
    ON block_rtu_cdr.cdr_details (call_status);
