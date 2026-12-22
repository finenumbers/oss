CREATE SCHEMA IF NOT EXISTS block_rtu;

CREATE TABLE IF NOT EXISTS block_rtu.registrations (
    reg_id TEXT PRIMARY KEY,
    gateway_id INTEGER,
    phone_number TEXT NOT NULL,
    capacity INTEGER,
    description TEXT,
    state TEXT,
    ip_address TEXT,
    ip_host TEXT,
    user_agent TEXT,
    country TEXT,
    city TEXT,
    telecom_operator TEXT
);

CREATE INDEX IF NOT EXISTS idx_rtu_registrations_phone_number
    ON block_rtu.registrations (phone_number);
CREATE INDEX IF NOT EXISTS idx_rtu_registrations_state
    ON block_rtu.registrations (state);
CREATE INDEX IF NOT EXISTS idx_rtu_registrations_country
    ON block_rtu.registrations (country);
CREATE INDEX IF NOT EXISTS idx_rtu_registrations_city
    ON block_rtu.registrations (city);
CREATE INDEX IF NOT EXISTS idx_rtu_registrations_telecom_operator
    ON block_rtu.registrations (telecom_operator);

CREATE INDEX IF NOT EXISTS idx_rtu_registrations_phone_trgm
    ON block_rtu.registrations USING gin (phone_number gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_rtu_registrations_desc_trgm
    ON block_rtu.registrations USING gin (description gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_rtu_registrations_ip_trgm
    ON block_rtu.registrations USING gin (ip_address gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_rtu_registrations_ua_trgm
    ON block_rtu.registrations USING gin (user_agent gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_rtu_registrations_country_trgm
    ON block_rtu.registrations USING gin (country gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_rtu_registrations_city_trgm
    ON block_rtu.registrations USING gin (city gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_rtu_registrations_operator_trgm
    ON block_rtu.registrations USING gin (telecom_operator gin_trgm_ops);
