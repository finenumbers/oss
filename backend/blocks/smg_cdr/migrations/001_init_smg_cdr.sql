-- Initial schema for the "Трафик SMG" (Eltex SMG-1016M) data block group.
-- Call timestamps are stored strictly in each gateway's unmodified wall-clock time
-- (`TIMESTAMP WITHOUT TIME ZONE`) without any timezone conversion.

CREATE SCHEMA IF NOT EXISTS block_smg_cdr;

CREATE TABLE IF NOT EXISTS block_smg_cdr.sources (
    source_marker TEXT PRIMARY KEY,
    node_name TEXT NOT NULL UNIQUE,
    address TEXT NOT NULL,
    timezone TEXT NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_sources_order
    ON block_smg_cdr.sources (sort_order ASC, node_name ASC);

CREATE TABLE IF NOT EXISTS block_smg_cdr.ingested_files (
    id BIGSERIAL PRIMARY KEY,
    filename TEXT NOT NULL,
    spool_path TEXT NOT NULL,
    remote_ip TEXT,
    size_bytes BIGINT NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'received',
    source_marker TEXT,
    source_node_name TEXT,
    source_address TEXT,
    source_timezone TEXT,
    file_header_line TEXT,
    detected_encoding TEXT,
    detected_delimiter TEXT,
    headers_count INTEGER NOT NULL DEFAULT 0,
    headers_preview TEXT,
    headers_json JSONB,
    rows_total INTEGER NOT NULL DEFAULT 0,
    rows_inserted INTEGER NOT NULL DEFAULT 0,
    error_message TEXT,
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    processed_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_files_received_at
    ON block_smg_cdr.ingested_files (received_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_files_status
    ON block_smg_cdr.ingested_files (status);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_files_source_marker
    ON block_smg_cdr.ingested_files (source_marker);

CREATE UNIQUE INDEX IF NOT EXISTS uq_smg_cdr_files_nonempty_sha256
    ON block_smg_cdr.ingested_files (sha256)
    WHERE status = 'loaded' AND rows_total > 0;

CREATE TABLE IF NOT EXISTS block_smg_cdr.raw_columns (
    col_key TEXT PRIMARY KEY,
    header_name TEXT NOT NULL UNIQUE,
    col_position INTEGER NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_raw_columns_pos
    ON block_smg_cdr.raw_columns (col_position ASC, col_key ASC);

CREATE TABLE IF NOT EXISTS block_smg_cdr.raw_cdrs (
    id BIGSERIAL PRIMARY KEY,
    file_id BIGINT NOT NULL REFERENCES block_smg_cdr.ingested_files(id) ON DELETE CASCADE,
    source_marker TEXT NOT NULL,
    source_node_name TEXT NOT NULL,
    source_address TEXT NOT NULL,
    source_timezone TEXT NOT NULL,
    call_time TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    source_file TEXT NOT NULL,
    line_no INTEGER NOT NULL,
    loaded_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_raw_cdrs_marker_time
    ON block_smg_cdr.raw_cdrs (source_marker, call_time DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_raw_cdrs_file_id
    ON block_smg_cdr.raw_cdrs (file_id);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_raw_cdrs_loaded_at
    ON block_smg_cdr.raw_cdrs (loaded_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS block_smg_cdr.monthly_node_stats (
    view_key TEXT NOT NULL,
    month_key TEXT NOT NULL,
    source_marker TEXT NOT NULL DEFAULT '',
    row_count BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (view_key, month_key, source_marker)
);

CREATE OR REPLACE VIEW block_smg_cdr.raw_cdrs_view AS
SELECT
    r.id,
    r.file_id,
    r.source_marker,
    COALESCE(s.node_name, r.source_node_name) AS node_name,
    COALESCE(s.address, r.source_address) AS source_address,
    COALESCE(s.timezone, r.source_timezone) AS source_timezone,
    r.call_time,
    r.source_file,
    r.line_no,
    r.loaded_at
FROM block_smg_cdr.raw_cdrs r
LEFT JOIN block_smg_cdr.sources s
  ON s.source_marker = r.source_marker;

CREATE OR REPLACE VIEW block_smg_cdr.ingested_files_view AS
SELECT
    f.id,
    f.filename,
    f.spool_path,
    f.remote_ip,
    f.size_bytes,
    f.sha256,
    f.status,
    f.source_marker,
    COALESCE(s.node_name, f.source_node_name) AS node_name,
    COALESCE(s.address, f.source_address) AS source_address,
    COALESCE(s.timezone, f.source_timezone) AS source_timezone,
    (s.source_marker IS NOT NULL) AS is_known_source,
    f.file_header_line,
    f.detected_encoding,
    f.detected_delimiter,
    f.headers_count,
    f.headers_preview,
    f.headers_json,
    f.rows_total,
    f.rows_inserted,
    f.error_message,
    f.received_at,
    f.processed_at
FROM block_smg_cdr.ingested_files f
LEFT JOIN block_smg_cdr.sources s
  ON s.source_marker = f.source_marker;
