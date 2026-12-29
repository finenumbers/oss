-- Materialized marking enrichment columns on `block_rtu_cdr.cdr_details` and filtered
-- read-only view `block_rtu_cdr.cdr_marking_view` for "Трафик РТУ -> Маркировка".
-- Columns are populated exclusively for outgoing mobile calls with status Успешный / Неуспешный.

ALTER TABLE block_rtu_cdr.cdr_details
    ADD COLUMN IF NOT EXISTS b_operator TEXT,
    ADD COLUMN IF NOT EXISTS oprs_network TEXT,
    ADD COLUMN IF NOT EXISTS marking_value TEXT,
    ADD COLUMN IF NOT EXISTS mav_value TEXT;

-- Partial indexes scoped strictly to the Marking slice (propagated to all monthly partitions)
CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_marking_date_id
    ON block_rtu_cdr.cdr_details (cdr_date DESC NULLS LAST, id ASC)
    WHERE category = 'Исходящий'
      AND call_type = 'Мобильный'
      AND call_status IN ('Успешный', 'Неуспешный');

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_marking_oprs_network
    ON block_rtu_cdr.cdr_details (oprs_network)
    WHERE category = 'Исходящий'
      AND call_type = 'Мобильный'
      AND call_status IN ('Успешный', 'Неуспешный');

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_marking_b_operator
    ON block_rtu_cdr.cdr_details (b_operator)
    WHERE category = 'Исходящий'
      AND call_type = 'Мобильный'
      AND call_status IN ('Успешный', 'Неуспешный');

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_marking_value
    ON block_rtu_cdr.cdr_details (marking_value)
    WHERE category = 'Исходящий'
      AND call_type = 'Мобильный'
      AND call_status IN ('Успешный', 'Неуспешный');

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_marking_mav_value
    ON block_rtu_cdr.cdr_details (mav_value)
    WHERE category = 'Исходящий'
      AND call_type = 'Мобильный'
      AND call_status IN ('Успешный', 'Неуспешный');

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_marking_b_operator_trgm
    ON block_rtu_cdr.cdr_details USING gin (b_operator gin_trgm_ops)
    WHERE category = 'Исходящий'
      AND call_type = 'Мобильный'
      AND call_status IN ('Успешный', 'Неуспешный');

CREATE OR REPLACE VIEW block_rtu_cdr.cdr_marking_view AS
SELECT
    id,
    file_id,
    cdr_id,
    cdr_date,
    call_date,
    call_time,
    category,
    call_type,
    call_status,
    a_number,
    a_party,
    b_number,
    b_party,
    redirect_number,
    oprs_network,
    b_operator,
    marking_value,
    mav_value,
    duration_sec,
    src_device,
    dst_device,
    dialpeer,
    disconnect_code,
    calltrace_in,
    calltrace_out,
    last_cdr,
    disconnect_code_success
FROM block_rtu_cdr.cdr_details
WHERE category = 'Исходящий'
  AND call_type = 'Мобильный'
  AND call_status IN ('Успешный', 'Неуспешный');
