-- Drop unused columns (`junction_type`, `e1_cic`, `sip_call_id`) and index
-- from the monthly-partitioned `block_smg_cdr.cdr_details` table.
-- PostgreSQL automatically propagates DROP INDEX and ALTER TABLE ... DROP COLUMN
-- from the partitioned parent table to all existing child partitions.

DROP INDEX IF EXISTS block_smg_cdr.idx_smg_cdr_details_sip_call_id;

ALTER TABLE block_smg_cdr.cdr_details
    DROP COLUMN IF EXISTS junction_type,
    DROP COLUMN IF EXISTS e1_cic,
    DROP COLUMN IF EXISTS sip_call_id;
