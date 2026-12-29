-- Drop redundant/high-overhead partial indexes on `block_rtu_cdr.cdr_details` added in 011:
-- 1. `idx_rtu_cdr_details_marking_oprs_network`: low-cardinality 4-value enum (~25% selectivity),
--    cannot satisfy Index-Only Scan with month `cdr_date` filter and adds write amplification.
-- 2. `idx_rtu_cdr_details_marking_b_operator_trgm`: heavy GIN trigram index on a column not in
--    `global_search_columns`, penalizing FTP ingest and marking recalculation updates.
-- Keep `idx_rtu_cdr_details_marking_date_id` (default sort + cursor scan) and the selective B-tree
-- partial indexes on `b_operator`, `marking_value`, and `mav_value`.

DROP INDEX IF EXISTS block_rtu_cdr.idx_rtu_cdr_details_marking_oprs_network;
DROP INDEX IF EXISTS block_rtu_cdr.idx_rtu_cdr_details_marking_b_operator_trgm;
