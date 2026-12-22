-- Monthly-partitioned CDR Details table (`block_smg_cdr.cdr_details`) for Eltex SMG-1016M (ECSS-10).
-- Call timestamps (`call_time`, `call_date`, `call_hms`) are stored strictly in each gateway's
-- unmodified local wall-clock time (NEVER shifted to UTC or another timezone).

CREATE TABLE IF NOT EXISTS block_smg_cdr.cdr_details (
    id BIGSERIAL,
    file_id BIGINT NOT NULL REFERENCES block_smg_cdr.ingested_files(id) ON DELETE CASCADE,
    source_marker TEXT NOT NULL,
    call_time TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    record_uid TEXT NOT NULL,

    -- 16 human-readable detail columns
    call_date DATE NOT NULL,
    call_hms TEXT NOT NULL,
    category TEXT NOT NULL,
    call_status TEXT NOT NULL,
    a_number TEXT,
    b_number TEXT,
    redirect_number TEXT,
    duration_sec INTEGER NOT NULL DEFAULT 0,
    wait_sec INTEGER,
    in_trunk TEXT,
    out_trunk TEXT,
    junction_type TEXT,
    e1_cic TEXT,
    release_code TEXT,
    release_side TEXT,
    sip_call_id TEXT,

    -- Highlight helper (true iff release_cause = 16)
    release_success BOOLEAN NOT NULL DEFAULT TRUE,

    PRIMARY KEY (call_time, id),
    CONSTRAINT uq_smg_cdr_details_time_marker_uid UNIQUE (call_time, source_marker, record_uid)
) PARTITION BY RANGE (call_time);

-- Indexes propagated automatically to every monthly partition
CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_marker_time_id
    ON block_smg_cdr.cdr_details (source_marker, call_time DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_file_id
    ON block_smg_cdr.cdr_details (file_id);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_marker_date
    ON block_smg_cdr.cdr_details (source_marker, call_date);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_marker_category
    ON block_smg_cdr.cdr_details (source_marker, category);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_marker_status
    ON block_smg_cdr.cdr_details (source_marker, call_status);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_marker_a_num
    ON block_smg_cdr.cdr_details (source_marker, a_number);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_marker_b_num
    ON block_smg_cdr.cdr_details (source_marker, b_number);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_marker_in_trunk
    ON block_smg_cdr.cdr_details (source_marker, in_trunk);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_marker_out_trunk
    ON block_smg_cdr.cdr_details (source_marker, out_trunk);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_marker_duration
    ON block_smg_cdr.cdr_details (source_marker, duration_sec DESC);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_sip_call_id
    ON block_smg_cdr.cdr_details (sip_call_id)
    WHERE sip_call_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_non_normal
    ON block_smg_cdr.cdr_details (source_marker, call_time DESC)
    WHERE NOT release_success;

-- Idempotent, concurrency-safe monthly partition creator (by unmodified SMG local wall-clock month)
CREATE OR REPLACE FUNCTION block_smg_cdr.ensure_cdr_details_partition(p_ts TIMESTAMP WITHOUT TIME ZONE)
RETURNS TEXT
LANGUAGE plpgsql
AS $$
DECLARE
    v_month_start TIMESTAMP WITHOUT TIME ZONE := date_trunc('month', p_ts);
    v_month_end   TIMESTAMP WITHOUT TIME ZONE := v_month_start + INTERVAL '1 month';
    v_part_name   TEXT := format('cdr_details_%s', to_char(v_month_start, 'YYYY_MM'));
    v_full_name   TEXT := format('block_smg_cdr.%I', v_part_name);
BEGIN
    IF to_regclass(v_full_name) IS NOT NULL THEN
        RETURN v_part_name;
    END IF;

    PERFORM pg_advisory_xact_lock(hashtext('block_smg_cdr.' || v_part_name));

    IF to_regclass(v_full_name) IS NULL THEN
        EXECUTE format(
            'CREATE TABLE %s PARTITION OF block_smg_cdr.cdr_details FOR VALUES FROM (%L) TO (%L)',
            v_full_name,
            v_month_start,
            v_month_end
        );
    END IF;

    RETURN v_part_name;
END;
$$;

-- Pre-create partitions for the current month and next month
SELECT block_smg_cdr.ensure_cdr_details_partition((NOW() AT TIME ZONE 'UTC')::timestamp);
SELECT block_smg_cdr.ensure_cdr_details_partition(((NOW() AT TIME ZONE 'UTC') + INTERVAL '1 month')::timestamp);
