CREATE SCHEMA IF NOT EXISTS block_directories;

CREATE TABLE IF NOT EXISTS block_directories.grchc_locations (
    geoname_id INTEGER PRIMARY KEY,
    country_iso_code VARCHAR(8),
    country_name TEXT,
    region_name TEXT,
    city_name TEXT
);

CREATE INDEX IF NOT EXISTS idx_grchc_loc_country_iso
    ON block_directories.grchc_locations (country_iso_code);

CREATE INDEX IF NOT EXISTS idx_grchc_loc_country_trgm
    ON block_directories.grchc_locations USING gin (country_name gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_grchc_loc_region_trgm
    ON block_directories.grchc_locations USING gin (region_name gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_grchc_loc_city_trgm
    ON block_directories.grchc_locations USING gin (city_name gin_trgm_ops);

CREATE TABLE IF NOT EXISTS block_directories.grchc_asns (
    asn INTEGER PRIMARY KEY,
    as_org TEXT
);

CREATE INDEX IF NOT EXISTS idx_grchc_asns_org_trgm
    ON block_directories.grchc_asns USING gin (as_org gin_trgm_ops);

CREATE TABLE IF NOT EXISTS block_directories.grchc_ip_blocks (
    id BIGINT PRIMARY KEY,
    ip_version VARCHAR(4) NOT NULL,
    network CIDR NOT NULL,
    geoname_id INTEGER,
    asn INTEGER
);

CREATE INDEX IF NOT EXISTS idx_grchc_ip_network_spgist
    ON block_directories.grchc_ip_blocks USING spgist (network inet_ops);

CREATE INDEX IF NOT EXISTS idx_grchc_ip_geoname
    ON block_directories.grchc_ip_blocks (geoname_id);

CREATE INDEX IF NOT EXISTS idx_grchc_ip_asn
    ON block_directories.grchc_ip_blocks (asn);

CREATE INDEX IF NOT EXISTS idx_grchc_ip_version
    ON block_directories.grchc_ip_blocks (ip_version);

CREATE TABLE IF NOT EXISTS block_directories.grchc_unfiltered_facets (
    col_key VARCHAR(32) NOT NULL,
    val TEXT,
    cnt BIGINT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_grchc_facets_col_cnt
    ON block_directories.grchc_unfiltered_facets (col_key, cnt DESC, val ASC);

CREATE INDEX IF NOT EXISTS idx_grchc_facets_val_trgm
    ON block_directories.grchc_unfiltered_facets USING gin (val gin_trgm_ops);

CREATE TABLE IF NOT EXISTS block_directories.grchc_sync_meta (
    id SMALLINT PRIMARY KEY DEFAULT 1,
    city_filename TEXT NOT NULL DEFAULT '',
    city_filedate TEXT NOT NULL DEFAULT '',
    asn_filename TEXT NOT NULL DEFAULT '',
    asn_filedate TEXT NOT NULL DEFAULT '',
    row_count BIGINT NOT NULL DEFAULT 0,
    loaded_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE OR REPLACE VIEW block_directories.grchc_ip_view AS
SELECT
    b.id,
    b.network,
    b.ip_version,
    l.country_iso_code,
    l.country_name,
    l.region_name,
    l.city_name,
    b.asn,
    a.as_org
FROM block_directories.grchc_ip_blocks b
LEFT JOIN block_directories.grchc_locations l ON l.geoname_id = b.geoname_id
LEFT JOIN block_directories.grchc_asns a ON a.asn = b.asn;
