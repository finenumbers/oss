-- Additional performance indexes for RTU CDR Details, Raw CDRs, and FTP Ingested Files.
-- Indexes on partitioned tables propagate automatically to all existing and future monthly partitions.

-- 1. block_rtu_cdr.cdr_details (filtering, faceting, sorting, and substring search)
CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_redirect_number
    ON block_rtu_cdr.cdr_details (redirect_number);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_dialpeer
    ON block_rtu_cdr.cdr_details (dialpeer);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_bill_minutes
    ON block_rtu_cdr.cdr_details (bill_minutes DESC);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_failed
    ON block_rtu_cdr.cdr_details (cdr_date DESC NULLS LAST, id ASC)
    WHERE disconnect_code_success IS FALSE;

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_a_party_trgm
    ON block_rtu_cdr.cdr_details USING gin (a_party gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_b_party_trgm
    ON block_rtu_cdr.cdr_details USING gin (b_party gin_trgm_ops);

-- 2. block_rtu_cdr.raw_cdrs (frequently filtered phone/SIP/routing columns)
CREATE INDEX IF NOT EXISTS idx_rtu_cdr_raw_out_ani
    ON block_rtu_cdr.raw_cdrs (out_ani);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_raw_out_dnis
    ON block_rtu_cdr.raw_cdrs (out_dnis);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_raw_dp_name
    ON block_rtu_cdr.raw_cdrs (dp_name);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_raw_disconnect_code
    ON block_rtu_cdr.raw_cdrs (disconnect_code);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_raw_remote_src_sig
    ON block_rtu_cdr.raw_cdrs (remote_src_sig_address);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_raw_remote_dst_sig
    ON block_rtu_cdr.raw_cdrs (remote_dst_sig_address);

-- 3. block_rtu_cdr.ingested_files (default files-view sort, pending worker queue, search)
CREATE INDEX IF NOT EXISTS idx_rtu_cdr_files_received_at_id_asc
    ON block_rtu_cdr.ingested_files (received_at DESC NULLS LAST, id ASC);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_files_pending_queue
    ON block_rtu_cdr.ingested_files (id ASC)
    WHERE status IN ('received', 'processing');

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_files_filename_trgm
    ON block_rtu_cdr.ingested_files USING gin (filename gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_files_remote_ip_trgm
    ON block_rtu_cdr.ingested_files USING gin (remote_ip gin_trgm_ops);
