-- Additional performance indexes for SMG CDR Details, Raw CDRs, and FTP Ingested Files.
-- Indexes on partitioned tables propagate automatically to all existing and future monthly partitions.

-- 1. block_smg_cdr.cdr_details
-- Matches QueryEngine default ORDER BY call_time DESC NULLS LAST, id ASC scoped by source_marker.
CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_marker_time_desc_id_asc
    ON block_smg_cdr.cdr_details (source_marker, call_time DESC NULLS LAST, id ASC);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_marker_redirect
    ON block_smg_cdr.cdr_details (source_marker, redirect_number);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_marker_release_code
    ON block_smg_cdr.cdr_details (source_marker, release_code);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_marker_release_side
    ON block_smg_cdr.cdr_details (source_marker, release_side);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_marker_wait_sec
    ON block_smg_cdr.cdr_details (source_marker, wait_sec DESC);

-- 2. block_smg_cdr.raw_cdrs
-- Matches QueryEngine default ORDER BY call_time DESC NULLS LAST, id ASC scoped by source_marker.
CREATE INDEX IF NOT EXISTS idx_smg_cdr_raw_marker_time_desc_id_asc
    ON block_smg_cdr.raw_cdrs (source_marker, call_time DESC NULLS LAST, id ASC);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_raw_marker_duration
    ON block_smg_cdr.raw_cdrs (source_marker, duration DESC);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_raw_marker_release_cause
    ON block_smg_cdr.raw_cdrs (source_marker, release_cause);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_raw_marker_in_ip
    ON block_smg_cdr.raw_cdrs (source_marker, incoming_ip_address);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_raw_marker_out_ip
    ON block_smg_cdr.raw_cdrs (source_marker, outgoing_ip_address);

-- 3. block_smg_cdr.ingested_files
CREATE INDEX IF NOT EXISTS idx_smg_cdr_files_received_at_id_asc
    ON block_smg_cdr.ingested_files (received_at DESC NULLS LAST, id ASC);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_files_pending_queue
    ON block_smg_cdr.ingested_files (id ASC)
    WHERE status IN ('received', 'processing', 'unknown_source');

CREATE INDEX IF NOT EXISTS idx_smg_cdr_files_marker_named_id_desc
    ON block_smg_cdr.ingested_files (source_marker, id DESC)
    WHERE source_node_name IS NOT NULL AND btrim(source_node_name) <> '';

CREATE INDEX IF NOT EXISTS idx_smg_cdr_files_filename_trgm
    ON block_smg_cdr.ingested_files USING gin (filename gin_trgm_ops);
