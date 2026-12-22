-- Final typed, indexed, monthly-partitioned schema for Satel RTU MTT 2.2 Raw CDRs.
-- All RTU timestamps are strictly UTC and stored as TIMESTAMP WITHOUT TIME ZONE verbatim
-- (matching block_rtu.active_calls — no timezone shift on read/write/filter).

DROP TABLE IF EXISTS block_rtu_cdr.raw_cdrs;
DROP TABLE IF EXISTS block_rtu_cdr.raw_columns;

CREATE TABLE block_rtu_cdr.raw_cdrs (
    id BIGSERIAL,
    file_id BIGINT NOT NULL REFERENCES block_rtu_cdr.ingested_files(id) ON DELETE CASCADE,
    source_file TEXT NOT NULL,
    line_no INTEGER NOT NULL,
    loaded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- 1..120: Canonical Satel RTU MTT 2.2 CDR columns (exact order & technical names)
    cdr_id TEXT NOT NULL,
    cdr_date TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    in_ani TEXT,
    in_dnis TEXT,
    out_ani TEXT,
    out_dnis TEXT,
    bill_ani TEXT,
    bill_dnis TEXT,
    sig_node_name TEXT,
    src_gatekeeper_address TEXT,
    remote_src_sig_address TEXT,
    remote_dst_sig_address TEXT,
    remote_src_media_address TEXT,
    remote_dst_media_address TEXT,
    local_src_sig_address TEXT,
    local_dst_sig_address TEXT,
    local_src_media_address TEXT,
    local_dst_media_address TEXT,
    in_leg_proto TEXT,
    out_leg_proto TEXT,
    conf_id TEXT,
    in_leg_call_id TEXT,
    out_leg_call_id TEXT,
    src_user TEXT,
    dst_user TEXT,
    radius_user TEXT,
    src_name TEXT,
    dst_name TEXT,
    dp_name TEXT,
    elapsed_time INTEGER,
    setup_time TIMESTAMP WITHOUT TIME ZONE,
    connect_time TIMESTAMP WITHOUT TIME ZONE,
    disconnect_time TIMESTAMP WITHOUT TIME ZONE,
    in_leg_codecs TEXT,
    out_leg_codecs TEXT,
    src_faststart_present BOOLEAN,
    dst_faststart_present BOOLEAN,
    src_tunneling_present BOOLEAN,
    dst_tunneling_present BOOLEAN,
    proxy_mode SMALLINT,
    lar_fault_reason INTEGER,
    route_retries SMALLINT,
    scd INTEGER,
    pdd INTEGER,
    media_group TEXT,
    src_media_bytes_in BIGINT,
    src_media_bytes_out BIGINT,
    dst_media_bytes_in BIGINT,
    dst_media_bytes_out BIGINT,
    src_media_packets INTEGER,
    dst_media_packets INTEGER,
    src_media_packets_late INTEGER,
    dst_media_packets_late INTEGER,
    src_media_packets_lost INTEGER,
    dst_media_packets_lost INTEGER,
    src_min_jitter_size INTEGER,
    src_max_jitter_size INTEGER,
    dst_min_jitter_size INTEGER,
    dst_max_jitter_size INTEGER,
    last_cdr BOOLEAN,
    in_cpc INTEGER,
    out_cpc INTEGER,
    in_zone TEXT,
    out_zone TEXT,
    disconnect_initiator SMALLINT,
    in_ani_type_of_number SMALLINT,
    in_dnis_type_of_number SMALLINT,
    out_ani_type_of_number SMALLINT,
    out_dnis_type_of_number SMALLINT,
    src_in_leg_conf_id TEXT,
    src_in_leg_call_id TEXT,
    src_out_leg_call_id TEXT,
    in_orig_dnis TEXT,
    out_orig_dnis TEXT,
    record_type TEXT,
    extradata TEXT,
    term_elapsed_time INTEGER,
    term_setup_time TIMESTAMP WITHOUT TIME ZONE,
    term_connect_time TIMESTAMP WITHOUT TIME ZONE,
    term_disconnect_time TIMESTAMP WITHOUT TIME ZONE,
    term_scd INTEGER,
    term_pdd INTEGER,
    external_router TEXT,
    radius_group TEXT,
    in_ani_screening SMALLINT,
    in_ani_presentation SMALLINT,
    out_ani_screening SMALLINT,
    out_ani_presentation SMALLINT,
    outgoing_pulses INTEGER,
    incoming_pulses INTEGER,
    in_lrn TEXT,
    retrieved_lrn TEXT,
    lrn TEXT,
    ext_lrn TEXT,
    out_lrn TEXT,
    lnp_server TEXT,
    in_leg_transport_proto SMALLINT,
    out_leg_transport_proto SMALLINT,
    sip_routing_group TEXT,
    looping_cycles SMALLINT,
    auth_dnis TEXT,
    ext_ani TEXT,
    ext_dnis TEXT,
    ext_sig_address TEXT,
    in_partner_id TEXT,
    out_partner_id TEXT,
    disconnect_code_string TEXT,
    disconnect_code_success BOOLEAN,
    src_disconnect_codes_string TEXT,
    dst_disconnect_codes_string TEXT,
    in_orig_dnis_type_of_number SMALLINT,
    out_orig_dnis_type_of_number SMALLINT,
    in_encryption SMALLINT,
    out_encryption SMALLINT,
    ext_ani_type_of_number SMALLINT,
    ext_dnis_type_of_number SMALLINT,
    ext_orig_dnis_type_of_number SMALLINT,
    src_disconnect_codes TEXT,
    dst_disconnect_codes TEXT,
    disconnect_code INTEGER,

    -- Future-proof overflow bucket for any non-standard/extra CSV headers
    extra_fields JSONB,

    PRIMARY KEY (cdr_date, id),
    CONSTRAINT uq_rtu_cdr_raw_date_cdr_id UNIQUE (cdr_date, cdr_id)
) PARTITION BY RANGE (cdr_date);

-- Indexes propagated automatically to every monthly partition
CREATE INDEX idx_rtu_cdr_raw_date_id
    ON block_rtu_cdr.raw_cdrs (cdr_date DESC NULLS LAST, id ASC);

CREATE INDEX idx_rtu_cdr_raw_conf_id
    ON block_rtu_cdr.raw_cdrs (conf_id);

CREATE INDEX idx_rtu_cdr_raw_in_ani
    ON block_rtu_cdr.raw_cdrs (in_ani);

CREATE INDEX idx_rtu_cdr_raw_in_dnis
    ON block_rtu_cdr.raw_cdrs (in_dnis);

CREATE INDEX idx_rtu_cdr_raw_bill_ani
    ON block_rtu_cdr.raw_cdrs (bill_ani);

CREATE INDEX idx_rtu_cdr_raw_bill_dnis
    ON block_rtu_cdr.raw_cdrs (bill_dnis);

CREATE INDEX idx_rtu_cdr_raw_src_name
    ON block_rtu_cdr.raw_cdrs (src_name);

CREATE INDEX idx_rtu_cdr_raw_dst_name
    ON block_rtu_cdr.raw_cdrs (dst_name);

CREATE INDEX idx_rtu_cdr_raw_file_id
    ON block_rtu_cdr.raw_cdrs (file_id);

CREATE INDEX idx_rtu_cdr_raw_failed
    ON block_rtu_cdr.raw_cdrs (cdr_date DESC)
    WHERE disconnect_code_success IS FALSE;

-- Idempotent, concurrency-safe monthly partition creator
CREATE OR REPLACE FUNCTION block_rtu_cdr.ensure_raw_cdrs_partition(p_ts TIMESTAMP WITHOUT TIME ZONE)
RETURNS TEXT
LANGUAGE plpgsql
AS $$
DECLARE
    v_month_start TIMESTAMP WITHOUT TIME ZONE := date_trunc('month', p_ts);
    v_month_end   TIMESTAMP WITHOUT TIME ZONE := v_month_start + INTERVAL '1 month';
    v_part_name   TEXT := format('raw_cdrs_%s', to_char(v_month_start, 'YYYY_MM'));
    v_full_name   TEXT := format('block_rtu_cdr.%I', v_part_name);
BEGIN
    IF to_regclass(v_full_name) IS NOT NULL THEN
        RETURN v_part_name;
    END IF;

    PERFORM pg_advisory_xact_lock(hashtext('block_rtu_cdr.' || v_part_name));

    IF to_regclass(v_full_name) IS NULL THEN
        EXECUTE format(
            'CREATE TABLE %s PARTITION OF block_rtu_cdr.raw_cdrs FOR VALUES FROM (%L) TO (%L)',
            v_full_name,
            v_month_start,
            v_month_end
        );
    END IF;

    RETURN v_part_name;
END;
$$;

-- Pre-create partitions for the current UTC month and next month
SELECT block_rtu_cdr.ensure_raw_cdrs_partition((NOW() AT TIME ZONE 'UTC')::timestamp);
SELECT block_rtu_cdr.ensure_raw_cdrs_partition(((NOW() AT TIME ZONE 'UTC') + INTERVAL '1 month')::timestamp);

-- Upgrade existing Stage-1 files cleanly:
-- 1. Reclassify RTU FTP connection probe files (4-byte "Test") as 'probe'
UPDATE block_rtu_cdr.ingested_files
SET status = 'probe',
    headers_count = 0,
    headers_preview = NULL,
    headers_json = '[]'::jsonb,
    rows_total = 0,
    rows_inserted = 0,
    error_message = 'Тестовый файл проверки подключения FTP от РТУ',
    processed_at = COALESCE(processed_at, NOW())
WHERE status = 'empty'
  AND size_bytes <= 32
  AND (headers_preview = 'Test' OR filename ~* '^[0-9a-f]{32}\.txt$');

-- 2. Re-queue previously loaded/duplicate Stage-1 files so the worker automatically re-ingests
--    them from the archived CSV files into the new typed, partitioned table with zero data loss.
UPDATE block_rtu_cdr.ingested_files
SET status = 'received',
    rows_total = 0,
    rows_inserted = 0,
    error_message = NULL,
    processed_at = NULL
WHERE status IN ('loaded', 'duplicate');
