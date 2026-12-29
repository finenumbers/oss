-- Drop 3 redundant descending sort indexes superseded by QueryEngine-aligned
-- `(..., <time> DESC NULLS LAST, id ASC)` indexes added in migration 008.
-- On PostgreSQL partitioned tables, dropping the parent index automatically drops
-- the corresponding index on every child monthly partition.

DROP INDEX IF EXISTS block_smg_cdr.idx_smg_cdr_details_marker_time_id;
DROP INDEX IF EXISTS block_smg_cdr.idx_smg_cdr_raw_marker_time_id;
DROP INDEX IF EXISTS block_smg_cdr.idx_smg_cdr_files_received_at;
