-- Add AntiFraud correlation & status columns to `block_smg_cdr.cdr_details`
-- so each call row displays its AntiFraud verdict and links 1:1 to `block_smg_syslog.antifraud_transactions`.

ALTER TABLE block_smg_cdr.cdr_details
    ADD COLUMN IF NOT EXISTS radius_acct_session_id TEXT,
    ADD COLUMN IF NOT EXISTS rejecting_radius_server TEXT,
    ADD COLUMN IF NOT EXISTS antifraud_status TEXT NOT NULL DEFAULT 'Нет';

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_radius_sid
    ON block_smg_cdr.cdr_details (radius_acct_session_id)
    WHERE radius_acct_session_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_marker_antifraud
    ON block_smg_cdr.cdr_details (source_marker, antifraud_status);
