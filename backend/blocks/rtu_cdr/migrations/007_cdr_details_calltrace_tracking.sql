-- Track VoIPmonitor Calltrace enrichment attempts per CDR detail row so
-- fresh calls can be retried while permanently unmatchable legs (e.g. NULL out Call-ID
-- or purged retention) do not get re-polled indefinitely.
ALTER TABLE block_rtu_cdr.cdr_details
    ADD COLUMN IF NOT EXISTS calltrace_checked_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS calltrace_attempts SMALLINT NOT NULL DEFAULT 0;

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_calltrace_pending
    ON block_rtu_cdr.cdr_details (cdr_date)
    WHERE calltrace_in IS NULL OR calltrace_out IS NULL;
