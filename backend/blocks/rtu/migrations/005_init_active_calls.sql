-- Active (real-time) transit calls snapshot for Satel RTU MTT 2.2 (strictly read-only).
-- Joined 1:1 by conf_id = ts_conf_id from:
--   08.2519.01 "Транзитные вызовы (ПУпр)"
--   08.2516.01 "Транзитные вызовы (ПКомм)"
-- Timestamps are stored as TIMESTAMP WITHOUT TIME ZONE to preserve exact API values verbatim.

CREATE TABLE IF NOT EXISTS block_rtu.active_calls (
    conf_id TEXT PRIMARY KEY,
    category TEXT,
    call_state TEXT NOT NULL,
    setup_time TIMESTAMP WITHOUT TIME ZONE,
    connect_time TIMESTAMP WITHOUT TIME ZONE,
    a_number TEXT,
    a_party TEXT,
    b_number TEXT,
    b_party TEXT,
    direction TEXT,
    duration_sec INTEGER,
    incoming_device TEXT,
    outgoing_device TEXT,
    dialpeer TEXT,
    initiator_addr TEXT,
    terminator_addr TEXT
);

CREATE INDEX IF NOT EXISTS idx_rtu_active_calls_setup_time
    ON block_rtu.active_calls (setup_time DESC NULLS LAST, conf_id ASC);
CREATE INDEX IF NOT EXISTS idx_rtu_active_calls_call_state
    ON block_rtu.active_calls (call_state);
CREATE INDEX IF NOT EXISTS idx_rtu_active_calls_a_number
    ON block_rtu.active_calls (a_number);
CREATE INDEX IF NOT EXISTS idx_rtu_active_calls_b_number
    ON block_rtu.active_calls (b_number);
