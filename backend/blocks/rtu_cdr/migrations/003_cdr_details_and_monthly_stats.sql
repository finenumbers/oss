-- Partitioned CDR Details view-table (`block_rtu_cdr.cdr_details`) and per-month fast counter cache
-- (`block_rtu_cdr.monthly_stats`) for all sections of the "Трафик РТУ" data block group.
-- All RTU timestamps are strictly UTC without timezone shift.

CREATE TABLE IF NOT EXISTS block_rtu_cdr.monthly_stats (
    view_key TEXT NOT NULL,
    month_key TEXT NOT NULL,
    row_count BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (view_key, month_key)
);

CREATE TABLE IF NOT EXISTS block_rtu_cdr.cdr_details (
    id BIGSERIAL,
    file_id BIGINT NOT NULL REFERENCES block_rtu_cdr.ingested_files(id) ON DELETE CASCADE,
    cdr_id TEXT NOT NULL,
    cdr_date TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    call_date DATE NOT NULL,
    call_time TEXT NOT NULL,
    category TEXT NOT NULL,
    call_type TEXT,
    call_status TEXT,
    a_number TEXT,
    a_party TEXT,
    b_number TEXT,
    b_party TEXT,
    redirect_number TEXT,
    direction TEXT,
    duration_sec INTEGER NOT NULL DEFAULT 0,
    bill_minutes INTEGER NOT NULL DEFAULT 0,
    cost NUMERIC(14, 4),
    src_device TEXT,
    dst_device TEXT,
    dialpeer TEXT,
    disconnect_code TEXT,
    calltrace_in TEXT,
    calltrace_out TEXT,
    last_cdr BOOLEAN,
    disconnect_code_success BOOLEAN,

    PRIMARY KEY (cdr_date, id),
    CONSTRAINT uq_rtu_cdr_details_date_cdr_id UNIQUE (cdr_date, cdr_id)
) PARTITION BY RANGE (cdr_date);

-- Indexes propagated automatically to every monthly partition
CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_date_id
    ON block_rtu_cdr.cdr_details (cdr_date DESC NULLS LAST, id ASC);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_call_date
    ON block_rtu_cdr.cdr_details (call_date);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_category
    ON block_rtu_cdr.cdr_details (category);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_a_number
    ON block_rtu_cdr.cdr_details (a_number);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_b_number
    ON block_rtu_cdr.cdr_details (b_number);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_a_party
    ON block_rtu_cdr.cdr_details (a_party);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_b_party
    ON block_rtu_cdr.cdr_details (b_party);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_duration
    ON block_rtu_cdr.cdr_details (duration_sec DESC);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_cost
    ON block_rtu_cdr.cdr_details (cost DESC);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_src_device
    ON block_rtu_cdr.cdr_details (src_device);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_dst_device
    ON block_rtu_cdr.cdr_details (dst_device);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_disconnect
    ON block_rtu_cdr.cdr_details (disconnect_code);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_file_id
    ON block_rtu_cdr.cdr_details (file_id);

-- Idempotent, concurrency-safe monthly partition creator for cdr_details
CREATE OR REPLACE FUNCTION block_rtu_cdr.ensure_cdr_details_partition(p_ts TIMESTAMP WITHOUT TIME ZONE)
RETURNS TEXT
LANGUAGE plpgsql
AS $$
DECLARE
    v_month_start TIMESTAMP WITHOUT TIME ZONE := date_trunc('month', p_ts);
    v_month_end   TIMESTAMP WITHOUT TIME ZONE := v_month_start + INTERVAL '1 month';
    v_part_name   TEXT := format('cdr_details_%s', to_char(v_month_start, 'YYYY_MM'));
    v_full_name   TEXT := format('block_rtu_cdr.%I', v_part_name);
BEGIN
    IF to_regclass(v_full_name) IS NOT NULL THEN
        RETURN v_part_name;
    END IF;

    PERFORM pg_advisory_xact_lock(hashtext('block_rtu_cdr.' || v_part_name));

    IF to_regclass(v_full_name) IS NULL THEN
        EXECUTE format(
            'CREATE TABLE %s PARTITION OF block_rtu_cdr.cdr_details FOR VALUES FROM (%L) TO (%L)',
            v_full_name,
            v_month_start,
            v_month_end
        );
    END IF;

    RETURN v_part_name;
END;
$$;

-- Pre-create partitions for the current UTC month and next month
SELECT block_rtu_cdr.ensure_cdr_details_partition((NOW() AT TIME ZONE 'UTC')::timestamp);
SELECT block_rtu_cdr.ensure_cdr_details_partition(((NOW() AT TIME ZONE 'UTC') + INTERVAL '1 month')::timestamp);

-- Seed monthly_stats for existing raw_cdrs and ingested_files (strictly UTC)
INSERT INTO block_rtu_cdr.monthly_stats (view_key, month_key, row_count, updated_at)
SELECT 'raw', to_char(date_trunc('month', cdr_date), 'YYYY-MM'), COUNT(*)::bigint, NOW()
FROM block_rtu_cdr.raw_cdrs
GROUP BY 1, 2
ON CONFLICT (view_key, month_key) DO UPDATE SET
    row_count = EXCLUDED.row_count,
    updated_at = EXCLUDED.updated_at;

INSERT INTO block_rtu_cdr.monthly_stats (view_key, month_key, row_count, updated_at)
SELECT 'files', to_char(date_trunc('month', received_at AT TIME ZONE 'UTC'), 'YYYY-MM'), COUNT(*)::bigint, NOW()
FROM block_rtu_cdr.ingested_files
GROUP BY 1, 2
ON CONFLICT (view_key, month_key) DO UPDATE SET
    row_count = EXCLUDED.row_count,
    updated_at = EXCLUDED.updated_at;
