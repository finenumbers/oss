-- Stage 2: Structured FreeRADIUS detail packets for AntiFraud Parking logs.
-- Existing block_smg_parking.sync_cursor is intentionally preserved so incremental
-- reading continues strictly from newly appended packets without historical backfill.

ALTER TABLE block_smg_parking.log_entries
    ADD COLUMN IF NOT EXISTS packet_time_utc TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS smg_node_name TEXT,
    ADD COLUMN IF NOT EXISTS smg_source_marker TEXT,
    ADD COLUMN IF NOT EXISTS smg_timezone TEXT,
    ADD COLUMN IF NOT EXISTS packet_type TEXT,
    ADD COLUMN IF NOT EXISTS src_ip TEXT,
    ADD COLUMN IF NOT EXISTS dst_ip TEXT,
    ADD COLUMN IF NOT EXISTS src_port INTEGER,
    ADD COLUMN IF NOT EXISTS dst_port INTEGER,
    ADD COLUMN IF NOT EXISTS user_name TEXT,
    ADD COLUMN IF NOT EXISTS calling_station_id TEXT,
    ADD COLUMN IF NOT EXISTS called_station_id TEXT,
    ADD COLUMN IF NOT EXISTS src_number_in TEXT,
    ADD COLUMN IF NOT EXISTS dst_number_in TEXT,
    ADD COLUMN IF NOT EXISTS src_number_out TEXT,
    ADD COLUMN IF NOT EXISTS dst_number_out TEXT,
    ADD COLUMN IF NOT EXISTS in_trunk TEXT,
    ADD COLUMN IF NOT EXISTS out_trunk TEXT,
    ADD COLUMN IF NOT EXISTS remote_id TEXT,
    ADD COLUMN IF NOT EXISTS call_origin TEXT,
    ADD COLUMN IF NOT EXISTS call_type TEXT,
    ADD COLUMN IF NOT EXISTS request_type TEXT,
    ADD COLUMN IF NOT EXISTS nas_ip_address TEXT,
    ADD COLUMN IF NOT EXISTS nas_port TEXT,
    ADD COLUMN IF NOT EXISTS nas_port_type TEXT,
    ADD COLUMN IF NOT EXISTS framed_ip_address TEXT,
    ADD COLUMN IF NOT EXISTS acct_session_id TEXT,
    ADD COLUMN IF NOT EXISTS h323_conf_id TEXT,
    ADD COLUMN IF NOT EXISTS h323_gw_id TEXT,
    ADD COLUMN IF NOT EXISTS h323_gw_address TEXT,
    ADD COLUMN IF NOT EXISTS eltex_avpair TEXT,
    ADD COLUMN IF NOT EXISTS unix_timestamp BIGINT,
    ADD COLUMN IF NOT EXISTS attributes_json JSONB NOT NULL DEFAULT '[]'::jsonb;

CREATE INDEX IF NOT EXISTS idx_smg_parking_log_entries_packet_time_id
    ON block_smg_parking.log_entries (packet_time_utc DESC NULLS LAST, id DESC);

CREATE INDEX IF NOT EXISTS idx_smg_parking_log_entries_node_time
    ON block_smg_parking.log_entries (smg_node_name, packet_time_utc DESC NULLS LAST, id DESC);

CREATE INDEX IF NOT EXISTS idx_smg_parking_log_entries_calling
    ON block_smg_parking.log_entries (calling_station_id);

CREATE INDEX IF NOT EXISTS idx_smg_parking_log_entries_called
    ON block_smg_parking.log_entries (called_station_id);

CREATE INDEX IF NOT EXISTS idx_smg_parking_log_entries_conf_id
    ON block_smg_parking.log_entries (h323_conf_id);
