-- GIN trigram indexes for fast substring search on RTU registrations and active calls.

CREATE INDEX IF NOT EXISTS idx_rtu_registrations_phone_trgm
    ON block_rtu.registrations USING gin (phone_number gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_rtu_registrations_ip_trgm
    ON block_rtu.registrations USING gin (ip_address gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_rtu_active_calls_a_num_trgm
    ON block_rtu.active_calls USING gin (a_number gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_rtu_active_calls_b_num_trgm
    ON block_rtu.active_calls USING gin (b_number gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_rtu_active_calls_init_addr_trgm
    ON block_rtu.active_calls USING gin (initiator_addr gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_rtu_active_calls_term_addr_trgm
    ON block_rtu.active_calls USING gin (terminator_addr gin_trgm_ops);
