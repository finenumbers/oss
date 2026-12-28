-- Schema for AntiFraud Parking server log entries read strictly read-only via SSH/SFTP.

CREATE SCHEMA IF NOT EXISTS block_smg_parking;

-- Persistent cursor tracking incremental byte offset and logrotate/truncation detection.
CREATE TABLE IF NOT EXISTS block_smg_parking.sync_cursor (
    id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    ssh_host TEXT NOT NULL,
    ssh_port INTEGER NOT NULL DEFAULT 22,
    log_path TEXT NOT NULL,
    byte_offset BIGINT NOT NULL DEFAULT 0,
    last_size BIGINT NOT NULL DEFAULT 0,
    last_mtime TIMESTAMPTZ,
    head_sha256 TEXT,
    head_len INTEGER NOT NULL DEFAULT 0,
    line_count BIGINT NOT NULL DEFAULT 0,
    initialized_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Stage 1 verbatim log entries (columns will be enriched in Stage 2 after inspecting live prod log format).
CREATE TABLE IF NOT EXISTS block_smg_parking.log_entries (
    id BIGSERIAL PRIMARY KEY,
    loaded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    line_no BIGINT NOT NULL,
    byte_offset BIGINT NOT NULL,
    source_file TEXT NOT NULL,
    raw_line TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_smg_parking_log_entries_loaded_id
    ON block_smg_parking.log_entries (loaded_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_smg_parking_log_entries_line_no
    ON block_smg_parking.log_entries (line_no DESC, id DESC);
