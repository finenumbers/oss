-- Multi-server AntiFraud RADIUS support:
-- 1. Configurable RADIUS server directory (IP -> human name + delay column role) stored in DB, never hardcoded.
-- 2. Per-transaction attempt/retry tracking and normalized call-level `unique_tag` for 100% failover chain correlation.

CREATE TABLE IF NOT EXISTS block_smg_syslog.antifraud_servers (
    id BIGSERIAL PRIMARY KEY,
    server_name TEXT NOT NULL,
    address TEXT NOT NULL UNIQUE,
    role TEXT NOT NULL DEFAULT 'other',
    sort_order INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_smg_af_servers_order
    ON block_smg_syslog.antifraud_servers (sort_order ASC, server_name ASC);

ALTER TABLE block_smg_syslog.antifraud_transactions
    ADD COLUMN IF NOT EXISTS send_count INTEGER NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS attempts JSONB NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS retries_exhausted BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS call_released BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS unique_tag TEXT;

-- Backfill normalized 32-char lowercase hex `unique_tag` from existing `h323_conf_id` (excluding zero-suffix placeholders).
UPDATE block_smg_syslog.antifraud_transactions
SET unique_tag = lower(regexp_replace(h323_conf_id, '[^0-9a-fA-F]', '', 'g'))
WHERE unique_tag IS NULL
  AND h323_conf_id IS NOT NULL
  AND length(regexp_replace(h323_conf_id, '[^0-9a-fA-F]', '', 'g')) = 32
  AND substring(lower(regexp_replace(h323_conf_id, '[^0-9a-fA-F]', '', 'g')) FROM 9) <> repeat('0', 24);

CREATE INDEX IF NOT EXISTS idx_smg_af_unique_tag
    ON block_smg_syslog.antifraud_transactions (unique_tag)
    WHERE unique_tag IS NOT NULL;
