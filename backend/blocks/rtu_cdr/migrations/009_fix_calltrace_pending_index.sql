-- Replace the unbounded calltrace pending index (which kept permanently exhausted
-- rows with calltrace_attempts >= 5 indefinitely) with a bounded partial index
-- covering only rows still eligible for VoIPmonitor lookup.
DROP INDEX IF EXISTS block_rtu_cdr.idx_rtu_cdr_details_calltrace_pending;

CREATE INDEX IF NOT EXISTS idx_rtu_cdr_details_calltrace_pending
    ON block_rtu_cdr.cdr_details (cdr_date ASC, cdr_id ASC)
    WHERE (calltrace_in IS NULL OR calltrace_out IS NULL)
      AND calltrace_attempts < 5;
