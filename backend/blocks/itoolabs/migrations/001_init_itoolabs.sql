CREATE SCHEMA IF NOT EXISTS block_itoolabs;

CREATE TABLE IF NOT EXISTS block_itoolabs.domains (
    name TEXT PRIMARY KEY,
    client TEXT,
    status TEXT NOT NULL,
    billing_type TEXT,
    own_region TEXT,
    telnums_count INTEGER,
    accounts_count INTEGER,
    accounts_limit INTEGER,
    max_lines INTEGER,
    count_sip INTEGER,
    group_count INTEGER,
    ext_digits INTEGER,
    allowed_call_directions TEXT,
    services TEXT,
    active_crm TEXT,
    route TEXT,
    dialplan TEXT,
    record_expiration_days INTEGER,
    created_at TIMESTAMPTZ,
    disabled_at TIMESTAMPTZ,
    access_url TEXT
);

CREATE INDEX IF NOT EXISTS idx_itoolabs_domains_status
    ON block_itoolabs.domains (status);
CREATE INDEX IF NOT EXISTS idx_itoolabs_domains_billing_type
    ON block_itoolabs.domains (billing_type);
CREATE INDEX IF NOT EXISTS idx_itoolabs_domains_own_region
    ON block_itoolabs.domains (own_region);
CREATE INDEX IF NOT EXISTS idx_itoolabs_domains_route
    ON block_itoolabs.domains (route);
CREATE INDEX IF NOT EXISTS idx_itoolabs_domains_dialplan
    ON block_itoolabs.domains (dialplan);

CREATE INDEX IF NOT EXISTS idx_itoolabs_domains_name_trgm
    ON block_itoolabs.domains USING gin (name gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_itoolabs_domains_client_trgm
    ON block_itoolabs.domains USING gin (client gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_itoolabs_domains_services_trgm
    ON block_itoolabs.domains USING gin (services gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_itoolabs_domains_active_crm_trgm
    ON block_itoolabs.domains USING gin (active_crm gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_itoolabs_domains_access_url_trgm
    ON block_itoolabs.domains USING gin (access_url gin_trgm_ops);

CREATE TABLE IF NOT EXISTS block_itoolabs.numbers (
    row_key TEXT PRIMARY KEY,
    telnum TEXT NOT NULL,
    domain TEXT,
    client TEXT,
    status TEXT NOT NULL,
    gateways TEXT,
    location TEXT,
    main_phone BOOLEAN,
    is_fmc BOOLEAN,
    is_local BOOLEAN,
    route_type TEXT,
    work_target TEXT,
    other_target TEXT,
    responsible TEXT,
    crm TEXT,
    blocked_status TEXT,
    disabled BOOLEAN
);

CREATE INDEX IF NOT EXISTS idx_itoolabs_numbers_telnum
    ON block_itoolabs.numbers (telnum);
CREATE INDEX IF NOT EXISTS idx_itoolabs_numbers_domain
    ON block_itoolabs.numbers (domain);
CREATE INDEX IF NOT EXISTS idx_itoolabs_numbers_status
    ON block_itoolabs.numbers (status);
CREATE INDEX IF NOT EXISTS idx_itoolabs_numbers_location
    ON block_itoolabs.numbers (location);
CREATE INDEX IF NOT EXISTS idx_itoolabs_numbers_route_type
    ON block_itoolabs.numbers (route_type);
CREATE INDEX IF NOT EXISTS idx_itoolabs_numbers_crm
    ON block_itoolabs.numbers (crm);
CREATE INDEX IF NOT EXISTS idx_itoolabs_numbers_blocked_status
    ON block_itoolabs.numbers (blocked_status);

CREATE INDEX IF NOT EXISTS idx_itoolabs_numbers_telnum_trgm
    ON block_itoolabs.numbers USING gin (telnum gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_itoolabs_numbers_domain_trgm
    ON block_itoolabs.numbers USING gin (domain gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_itoolabs_numbers_client_trgm
    ON block_itoolabs.numbers USING gin (client gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_itoolabs_numbers_gateways_trgm
    ON block_itoolabs.numbers USING gin (gateways gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_itoolabs_numbers_responsible_trgm
    ON block_itoolabs.numbers USING gin (responsible gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_itoolabs_numbers_work_target_trgm
    ON block_itoolabs.numbers USING gin (work_target gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_itoolabs_numbers_other_target_trgm
    ON block_itoolabs.numbers USING gin (other_target gin_trgm_ops);
