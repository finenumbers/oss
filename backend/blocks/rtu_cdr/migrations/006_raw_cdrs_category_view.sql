-- Read-only view exposing `cdr_details.category` alongside all raw CDR columns
-- so "Трафик РТУ → Сырые данные" can highlight rows (e.g. Категория = Фантомный)
-- without mutating the canonical 120-column `raw_cdrs` table or altering its visible columns.

CREATE OR REPLACE VIEW block_rtu_cdr.raw_cdrs_view AS
SELECT
    r.*,
    d.category
FROM block_rtu_cdr.raw_cdrs r
LEFT JOIN block_rtu_cdr.cdr_details d
    ON d.cdr_date = r.cdr_date
   AND d.cdr_id = r.cdr_id;
