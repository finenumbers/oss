CREATE SCHEMA IF NOT EXISTS block_rtu_cdr;

CREATE TABLE IF NOT EXISTS block_rtu_cdr.ingested_files (
    id BIGSERIAL PRIMARY KEY,
    filename TEXT NOT NULL,
    spool_path TEXT NOT NULL,
    remote_ip TEXT,
    size_bytes BIGINT NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'received',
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

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_files_received_at
    ON block_rtu_cdr.ingested_files (received_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_files_status
    ON block_rtu_cdr.ingested_files (status);

-- Deduplicate only non-empty successfully loaded files by SHA-256 so that multiple empty files
-- from RTU ("Сохранять пустой файл" = enabled) are all recorded cleanly without collisions.
CREATE UNIQUE INDEX IF NOT EXISTS uq_rtu_cdr_files_nonempty_sha256
    ON block_rtu_cdr.ingested_files (sha256)
    WHERE status = 'loaded' AND rows_total > 0;

CREATE TABLE IF NOT EXISTS block_rtu_cdr.raw_columns (
    col_key TEXT PRIMARY KEY,
    header_name TEXT NOT NULL UNIQUE,
    col_position INTEGER NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_raw_columns_pos
    ON block_rtu_cdr.raw_columns (col_position ASC, col_key ASC);

CREATE TABLE IF NOT EXISTS block_rtu_cdr.raw_cdrs (
    id BIGSERIAL PRIMARY KEY,
    file_id BIGINT NOT NULL REFERENCES block_rtu_cdr.ingested_files(id) ON DELETE CASCADE,
    source_file TEXT NOT NULL,
    line_no INTEGER NOT NULL,
    loaded_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_raw_cdrs_file_id
    ON block_rtu_cdr.raw_cdrs (file_id);

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_raw_cdrs_loaded_at
    ON block_rtu_cdr.raw_cdrs (loaded_at DESC, id DESC);
