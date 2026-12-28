-- Schema for Eltex SMG-1016M Syslog archives (permanent 10-minute blocks),
-- daily-partitioned indexed events (90-day retention), and permanent AntiFraud RADIUS transactions.

CREATE SCHEMA IF NOT EXISTS block_smg_syslog;

CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- 1. Permanent registry of 10-minute raw Syslog archive blocks per SMG node (in node's local timezone).
CREATE TABLE IF NOT EXISTS block_smg_syslog.archive_blocks (
    id BIGSERIAL PRIMARY KEY,
    node_key TEXT NOT NULL,
    source_marker TEXT,
    source_node_name TEXT,
    source_address TEXT,
    source_timezone TEXT NOT NULL DEFAULT 'UTC',
    remote_ip TEXT NOT NULL,
    slot_local_start TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    slot_year SMALLINT NOT NULL,
    slot_month SMALLINT NOT NULL,
    slot_day SMALLINT NOT NULL,
    slot_hour SMALLINT NOT NULL,
    slot_minute SMALLINT NOT NULL,
    slot_utc_start TIMESTAMPTZ NOT NULL,
    rel_path TEXT NOT NULL UNIQUE,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    is_compressed BOOLEAN NOT NULL DEFAULT FALSE,
    line_count BIGINT NOT NULL DEFAULT 0,
    raw_bytes BIGINT NOT NULL DEFAULT 0,
    compressed_bytes BIGINT,
    sha256 TEXT,
    first_received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    closed_at TIMESTAMPTZ,
    CONSTRAINT uq_smg_syslog_archive_node_slot UNIQUE (node_key, slot_local_start)
);

CREATE INDEX IF NOT EXISTS idx_smg_syslog_archive_hierarchy
    ON block_smg_syslog.archive_blocks (
        node_key,
        slot_year DESC,
        slot_month DESC,
        slot_day DESC,
        slot_hour DESC,
        slot_minute DESC
    );

CREATE INDEX IF NOT EXISTS idx_smg_syslog_archive_active
    ON block_smg_syslog.archive_blocks (is_active)
    WHERE is_active = TRUE;

CREATE INDEX IF NOT EXISTS idx_smg_syslog_archive_source_marker
    ON block_smg_syslog.archive_blocks (source_marker, slot_local_start DESC)
    WHERE source_marker IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_smg_syslog_archive_remote_ip
    ON block_smg_syslog.archive_blocks (remote_ip, slot_local_start DESC);

CREATE OR REPLACE VIEW block_smg_syslog.archive_blocks_view AS
SELECT
    a.id,
    a.node_key,
    COALESCE(s.source_marker, a.source_marker) AS source_marker,
    COALESCE(s.node_name, a.source_node_name, a.remote_ip) AS node_name,
    COALESCE(s.address, a.source_address, a.remote_ip) AS source_address,
    COALESCE(s.timezone, a.source_timezone) AS source_timezone,
    a.remote_ip,
    a.slot_local_start,
    a.slot_year,
    a.slot_month,
    a.slot_day,
    a.slot_hour,
    a.slot_minute,
    a.slot_utc_start,
    a.rel_path,
    a.is_active,
    a.is_compressed,
    a.line_count,
    a.raw_bytes,
    a.compressed_bytes,
    a.sha256,
    a.first_received_at,
    a.last_received_at,
    a.closed_at
FROM block_smg_syslog.archive_blocks a
INNER JOIN block_smg_cdr.sources s
  ON s.source_marker = a.source_marker;

-- 2. Daily-partitioned indexed Syslog events (default 90-day retention via partition drop).
CREATE TABLE IF NOT EXISTS block_smg_syslog.events (
    id BIGSERIAL,
    received_at TIMESTAMPTZ NOT NULL,
    event_time TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    slot_local_start TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    node_key TEXT NOT NULL,
    source_marker TEXT,
    source_node_name TEXT,
    source_timezone TEXT NOT NULL DEFAULT 'UTC',
    remote_ip TEXT NOT NULL,
    stream_type TEXT NOT NULL DEFAULT 'Трассировки',
    facility SMALLINT,
    severity SMALLINT,
    severity_label TEXT NOT NULL DEFAULT 'INFO',
    app_tag TEXT,
    subsystem TEXT,
    call_ctx TEXT,
    message TEXT NOT NULL,
    PRIMARY KEY (received_at, id)
) PARTITION BY RANGE (received_at);

CREATE INDEX IF NOT EXISTS idx_smg_syslog_events_node_time
    ON block_smg_syslog.events (node_key, event_time DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_smg_syslog_events_node_slot
    ON block_smg_syslog.events (node_key, slot_local_start, event_time ASC);

CREATE INDEX IF NOT EXISTS idx_smg_syslog_events_node_stream
    ON block_smg_syslog.events (node_key, stream_type);

CREATE INDEX IF NOT EXISTS idx_smg_syslog_events_node_subsystem
    ON block_smg_syslog.events (node_key, subsystem);

CREATE INDEX IF NOT EXISTS idx_smg_syslog_events_node_severity
    ON block_smg_syslog.events (node_key, severity_label);

CREATE INDEX IF NOT EXISTS idx_smg_syslog_events_call_ctx
    ON block_smg_syslog.events (node_key, call_ctx)
    WHERE call_ctx IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_smg_syslog_events_message_trgm
    ON block_smg_syslog.events USING GIN (message gin_trgm_ops);

CREATE OR REPLACE FUNCTION block_smg_syslog.ensure_events_partition(p_ts TIMESTAMPTZ)
RETURNS TEXT
LANGUAGE plpgsql
AS $$
DECLARE
    v_day_start TIMESTAMPTZ := date_trunc('day', p_ts AT TIME ZONE 'UTC') AT TIME ZONE 'UTC';
    v_day_end   TIMESTAMPTZ := v_day_start + INTERVAL '1 day';
    v_part_name TEXT := format('events_%s', to_char(v_day_start AT TIME ZONE 'UTC', 'YYYY_MM_DD'));
    v_full_name TEXT := format('block_smg_syslog.%I', v_part_name);
BEGIN
    IF to_regclass(v_full_name) IS NOT NULL THEN
        RETURN v_part_name;
    END IF;

    PERFORM pg_advisory_xact_lock(hashtext('block_smg_syslog.' || v_part_name));

    IF to_regclass(v_full_name) IS NULL THEN
        EXECUTE format(
            'CREATE TABLE %s PARTITION OF block_smg_syslog.events FOR VALUES FROM (%L) TO (%L)',
            v_full_name,
            v_day_start,
            v_day_end
        );
    END IF;

    RETURN v_part_name;
END;
$$;

CREATE OR REPLACE FUNCTION block_smg_syslog.drop_expired_events_partitions(p_retention_days INTEGER)
RETURNS INTEGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_days INTEGER := GREATEST(1, COALESCE(p_retention_days, 90));
    v_cutoff_date DATE := ((NOW() AT TIME ZONE 'UTC')::date - v_days);
    v_rec RECORD;
    v_part_date DATE;
    v_dropped INTEGER := 0;
BEGIN
    FOR v_rec IN
        SELECT c.relname
        FROM pg_inherits i
        JOIN pg_class c ON c.oid = i.inhrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE i.inhparent = 'block_smg_syslog.events'::regclass
          AND n.nspname = 'block_smg_syslog'
          AND c.relname ~ '^events_\d{4}_\d{2}_\d{2}$'
    LOOP
        BEGIN
            v_part_date := to_date(substring(v_rec.relname FROM '^events_(\d{4}_\d{2}_\d{2})$'), 'YYYY_MM_DD');
        EXCEPTION WHEN OTHERS THEN
            CONTINUE;
        END;

        IF v_part_date < v_cutoff_date THEN
            EXECUTE format('DROP TABLE IF EXISTS block_smg_syslog.%I', v_rec.relname);
            v_dropped := v_dropped + 1;
        END IF;
    END LOOP;

    RETURN v_dropped;
END;
$$;

SELECT block_smg_syslog.ensure_events_partition(NOW());
SELECT block_smg_syslog.ensure_events_partition(NOW() + INTERVAL '1 day');

CREATE OR REPLACE VIEW block_smg_syslog.events_view AS
SELECT
    e.id,
    e.received_at,
    e.event_time,
    e.slot_local_start,
    e.node_key,
    COALESCE(s.source_marker, e.source_marker) AS source_marker,
    COALESCE(s.node_name, e.source_node_name, e.remote_ip) AS node_name,
    COALESCE(s.timezone, e.source_timezone) AS source_timezone,
    e.remote_ip,
    e.stream_type,
    e.facility,
    e.severity,
    e.severity_label,
    e.app_tag,
    e.subsystem,
    e.call_ctx,
    e.message
FROM block_smg_syslog.events e
INNER JOIN block_smg_cdr.sources s
  ON s.source_marker = e.source_marker;

-- 3. Compact PERMANENT storage of AntiFraud RADIUS transactions extracted from SMG Syslog.
-- Retained permanently alongside CDR so "Трафик SMG -> Детализация" always opens full AntiFraud data.
CREATE TABLE IF NOT EXISTS block_smg_syslog.antifraud_transactions (
    id BIGSERIAL PRIMARY KEY,
    received_at TIMESTAMPTZ NOT NULL,
    event_time TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    slot_local_start TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    node_key TEXT NOT NULL,
    source_marker TEXT,
    remote_ip TEXT NOT NULL,
    call_ctx TEXT,
    request_id TEXT,
    packet_kind TEXT NOT NULL DEFAULT 'access',
    port_name TEXT,
    radius_server TEXT,
    radius_group SMALLINT,
    radius_server_idx SMALLINT,
    request_type TEXT,
    acct_session_id TEXT,
    h323_conf_id TEXT,
    calling_station_id TEXT,
    called_station_id TEXT,
    in_trunk TEXT,
    out_trunk TEXT,
    reply_status TEXT NOT NULL DEFAULT 'pending',
    reply_time_ms INTEGER,
    reply_message TEXT,
    release_cause TEXT,
    request_attrs JSONB NOT NULL DEFAULT '[]'::jsonb,
    reply_attrs JSONB NOT NULL DEFAULT '[]'::jsonb,
    raw_lines TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_smg_af_h323_conf_id
    ON block_smg_syslog.antifraud_transactions (h323_conf_id)
    WHERE h323_conf_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_smg_af_acct_session_id
    ON block_smg_syslog.antifraud_transactions (acct_session_id)
    WHERE acct_session_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_smg_af_node_time
    ON block_smg_syslog.antifraud_transactions (node_key, event_time DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_smg_af_source_marker_time
    ON block_smg_syslog.antifraud_transactions (source_marker, event_time DESC)
    WHERE source_marker IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_smg_af_node_ctx_req
    ON block_smg_syslog.antifraud_transactions (node_key, call_ctx, request_id)
    WHERE call_ctx IS NOT NULL;
