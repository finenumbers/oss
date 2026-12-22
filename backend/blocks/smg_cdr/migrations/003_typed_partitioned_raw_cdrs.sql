-- Canonical typed, indexed, monthly-partitioned schema for Eltex SMG-1016M (ECSS-10) Raw CDRs.
-- Call timestamps (`call_time`, `setup_time`, `connect_time`, `disconnect_time`) are stored
-- strictly as `TIMESTAMP WITHOUT TIME ZONE` in each gateway's unmodified local wall-clock time
-- (NEVER shifted to UTC or another timezone).

DROP VIEW IF EXISTS block_smg_cdr.raw_cdrs_view;
DROP TABLE IF EXISTS block_smg_cdr.raw_cdrs;
DROP TABLE IF EXISTS block_smg_cdr.raw_columns;

CREATE TABLE block_smg_cdr.raw_cdrs (
    id BIGSERIAL,
    file_id BIGINT NOT NULL REFERENCES block_smg_cdr.ingested_files(id) ON DELETE CASCADE,
    source_marker TEXT NOT NULL,
    source_node_name TEXT NOT NULL,
    source_address TEXT NOT NULL,
    source_timezone TEXT NOT NULL,
    call_time TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    record_uid TEXT NOT NULL,
    source_file TEXT NOT NULL,
    line_no INTEGER NOT NULL,
    loaded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- 1..52: Canonical Eltex SMG-1016M (ECSS-10) CDR columns in native export order
    device_sign TEXT,
    setup_time TIMESTAMP WITHOUT TIME ZONE,
    connect_time TIMESTAMP WITHOUT TIME ZONE,
    disconnect_time TIMESTAMP WITHOUT TIME ZONE,
    duration INTEGER,
    release_cause INTEGER,
    call_release_info TEXT,
    incoming_ip_address TEXT,
    incoming_type TEXT,
    incoming_description TEXT,
    outgoing_ip_address TEXT,
    outgoing_type TEXT,
    outgoing_description TEXT,
    incoming_cgpn TEXT,
    outgoing_cgpn TEXT,
    incoming_cdpn TEXT,
    outgoing_cdpn TEXT,
    redirecting_mark TEXT,
    pickup_mark TEXT,
    release_side_mark TEXT,
    incoming_ss7_cic INTEGER,
    incoming_sip_call_id TEXT,
    outgoing_ss7_cic INTEGER,
    outgoing_sip_call_id TEXT,
    incoming_ss7_category SMALLINT,
    incoming_cpc_rus SMALLINT,
    outgoing_ss7_category SMALLINT,
    outgoing_cpc_rus SMALLINT,
    incoming_e1_stream SMALLINT,
    incoming_e1_channel SMALLINT,
    outgoing_e1_stream SMALLINT,
    outgoing_e1_channel SMALLINT,
    sequence_number TEXT,
    incoming_redirecting_number TEXT,
    outgoing_redirecting_number TEXT,
    radius_acct_session_id TEXT,
    global_callref TEXT,
    incoming_numplan SMALLINT,
    outgoing_numplan SMALLINT,
    unique_tag_id TEXT,
    calling_nai SMALLINT,
    called_nai SMALLINT,
    incoming_redirecting_nai SMALLINT,
    outgoing_redirecting_nai SMALLINT,
    call_transfer_mark TEXT,
    call_record_path TEXT,
    ivr_call_record_path TEXT,
    rejecting_radius_server TEXT,
    calling_nai_original SMALLINT,
    called_nai_original SMALLINT,
    time_in_queue INTEGER,
    redirection_type TEXT,

    -- Future-proof overflow bucket for any non-standard/extra CSV headers
    extra_fields JSONB,

    PRIMARY KEY (call_time, id),
    CONSTRAINT uq_smg_cdr_raw_time_marker_uid UNIQUE (call_time, source_marker, record_uid)
) PARTITION BY RANGE (call_time);

-- Indexes automatically propagated to every monthly partition
CREATE INDEX idx_smg_cdr_raw_marker_time_id
    ON block_smg_cdr.raw_cdrs (source_marker, call_time DESC, id DESC);

CREATE INDEX idx_smg_cdr_raw_file_id
    ON block_smg_cdr.raw_cdrs (file_id);

CREATE INDEX idx_smg_cdr_raw_in_cgpn
    ON block_smg_cdr.raw_cdrs (source_marker, incoming_cgpn);

CREATE INDEX idx_smg_cdr_raw_out_cgpn
    ON block_smg_cdr.raw_cdrs (source_marker, outgoing_cgpn);

CREATE INDEX idx_smg_cdr_raw_in_cdpn
    ON block_smg_cdr.raw_cdrs (source_marker, incoming_cdpn);

CREATE INDEX idx_smg_cdr_raw_out_cdpn
    ON block_smg_cdr.raw_cdrs (source_marker, outgoing_cdpn);

CREATE INDEX idx_smg_cdr_raw_in_desc
    ON block_smg_cdr.raw_cdrs (source_marker, incoming_description);

CREATE INDEX idx_smg_cdr_raw_out_desc
    ON block_smg_cdr.raw_cdrs (source_marker, outgoing_description);

CREATE INDEX idx_smg_cdr_raw_in_call_id
    ON block_smg_cdr.raw_cdrs (incoming_sip_call_id)
    WHERE incoming_sip_call_id IS NOT NULL;

CREATE INDEX idx_smg_cdr_raw_out_call_id
    ON block_smg_cdr.raw_cdrs (outgoing_sip_call_id)
    WHERE outgoing_sip_call_id IS NOT NULL;

CREATE INDEX idx_smg_cdr_raw_non_normal_cause
    ON block_smg_cdr.raw_cdrs (source_marker, call_time DESC)
    WHERE release_cause IS DISTINCT FROM 16;

-- Idempotent, concurrency-safe monthly partition creator (by unmodified SMG local wall-clock month)
CREATE OR REPLACE FUNCTION block_smg_cdr.ensure_raw_cdrs_partition(p_ts TIMESTAMP WITHOUT TIME ZONE)
RETURNS TEXT
LANGUAGE plpgsql
AS $$
DECLARE
    v_month_start TIMESTAMP WITHOUT TIME ZONE := date_trunc('month', p_ts);
    v_month_end   TIMESTAMP WITHOUT TIME ZONE := v_month_start + INTERVAL '1 month';
    v_part_name   TEXT := format('raw_cdrs_%s', to_char(v_month_start, 'YYYY_MM'));
    v_full_name   TEXT := format('block_smg_cdr.%I', v_part_name);
BEGIN
    IF to_regclass(v_full_name) IS NOT NULL THEN
        RETURN v_part_name;
    END IF;

    PERFORM pg_advisory_xact_lock(hashtext('block_smg_cdr.' || v_part_name));

    IF to_regclass(v_full_name) IS NULL THEN
        EXECUTE format(
            'CREATE TABLE %s PARTITION OF block_smg_cdr.raw_cdrs FOR VALUES FROM (%L) TO (%L)',
            v_full_name,
            v_month_start,
            v_month_end
        );
    END IF;

    RETURN v_part_name;
END;
$$;

-- Pre-create partitions for the current month and next month
SELECT block_smg_cdr.ensure_raw_cdrs_partition((NOW() AT TIME ZONE 'UTC')::timestamp);
SELECT block_smg_cdr.ensure_raw_cdrs_partition(((NOW() AT TIME ZONE 'UTC') + INTERVAL '1 month')::timestamp);

-- Read-only view joining live gateway metadata (`sources`) and exposing `release_success` for row highlighting
CREATE OR REPLACE VIEW block_smg_cdr.raw_cdrs_view AS
SELECT
    r.id,
    r.file_id,
    r.source_marker,
    COALESCE(s.node_name, r.source_node_name) AS node_name,
    COALESCE(s.address, r.source_address) AS source_address,
    COALESCE(s.timezone, r.source_timezone) AS source_timezone,
    r.call_time,
    r.record_uid,
    (r.release_cause IS NOT DISTINCT FROM 16) AS release_success,
    r.device_sign,
    r.setup_time,
    r.connect_time,
    r.disconnect_time,
    r.duration,
    r.release_cause,
    r.call_release_info,
    r.incoming_ip_address,
    r.incoming_type,
    r.incoming_description,
    r.outgoing_ip_address,
    r.outgoing_type,
    r.outgoing_description,
    r.incoming_cgpn,
    r.outgoing_cgpn,
    r.incoming_cdpn,
    r.outgoing_cdpn,
    r.redirecting_mark,
    r.pickup_mark,
    r.release_side_mark,
    r.incoming_ss7_cic,
    r.incoming_sip_call_id,
    r.outgoing_ss7_cic,
    r.outgoing_sip_call_id,
    r.incoming_ss7_category,
    r.incoming_cpc_rus,
    r.outgoing_ss7_category,
    r.outgoing_cpc_rus,
    r.incoming_e1_stream,
    r.incoming_e1_channel,
    r.outgoing_e1_stream,
    r.outgoing_e1_channel,
    r.sequence_number,
    r.incoming_redirecting_number,
    r.outgoing_redirecting_number,
    r.radius_acct_session_id,
    r.global_callref,
    r.incoming_numplan,
    r.outgoing_numplan,
    r.unique_tag_id,
    r.calling_nai,
    r.called_nai,
    r.incoming_redirecting_nai,
    r.outgoing_redirecting_nai,
    r.call_transfer_mark,
    r.call_record_path,
    r.ivr_call_record_path,
    r.rejecting_radius_server,
    r.calling_nai_original,
    r.called_nai_original,
    r.time_in_queue,
    r.redirection_type,
    r.source_file,
    r.line_no,
    r.loaded_at,
    r.extra_fields
FROM block_smg_cdr.raw_cdrs r
LEFT JOIN block_smg_cdr.sources s
  ON s.source_marker = r.source_marker;

-- Clear stale Stage-1 raw stats and re-queue previously loaded/duplicate Stage-1 files so the worker
-- automatically re-ingests every archived CSV into the new typed partitioned table with zero data loss.
DELETE FROM block_smg_cdr.monthly_node_stats WHERE view_key = 'raw';

UPDATE block_smg_cdr.ingested_files
SET status = 'received',
    rows_total = 0,
    rows_inserted = 0,
    error_message = NULL,
    processed_at = NULL
WHERE status IN ('loaded', 'duplicate');
