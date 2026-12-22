CREATE SCHEMA IF NOT EXISTS block_rtu;

CREATE TABLE IF NOT EXISTS block_rtu.incoming_groups (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT,
    ignore_own_routes BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE INDEX IF NOT EXISTS idx_rtu_incoming_groups_name
    ON block_rtu.incoming_groups (name);

CREATE TABLE IF NOT EXISTS block_rtu.equipment (
    id INTEGER PRIMARY KEY,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    name TEXT NOT NULL,
    description TEXT,
    equipment_type_code INTEGER NOT NULL,
    equipment_type TEXT,
    endpoint_number TEXT,
    src_enable BOOLEAN NOT NULL DEFAULT FALSE,
    dst_enable BOOLEAN NOT NULL DEFAULT FALSE,
    protocol_code INTEGER,
    protocol TEXT,
    reg_enable BOOLEAN NOT NULL DEFAULT FALSE,
    reg_zone TEXT,
    src_address_list TEXT,
    src_port INTEGER,
    src_zone TEXT,
    src_capacity INTEGER,
    incoming_groups TEXT,
    dst_address_list TEXT,
    dst_port INTEGER,
    dst_zone TEXT,
    dst_capacity INTEGER,
    reg_login TEXT,
    reg_password TEXT,
    reg_address_list TEXT,
    updated_at_rtu TEXT
);

CREATE INDEX IF NOT EXISTS idx_rtu_equipment_type_reg_name
    ON block_rtu.equipment (equipment_type_code, reg_enable, name);
CREATE INDEX IF NOT EXISTS idx_rtu_equipment_incoming_groups
    ON block_rtu.equipment (incoming_groups);
CREATE INDEX IF NOT EXISTS idx_rtu_equipment_protocol
    ON block_rtu.equipment (protocol);
CREATE INDEX IF NOT EXISTS idx_rtu_equipment_endpoint_number
    ON block_rtu.equipment (endpoint_number);

CREATE INDEX IF NOT EXISTS idx_rtu_equipment_name_trgm
    ON block_rtu.equipment USING gin (name gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_rtu_equipment_desc_trgm
    ON block_rtu.equipment USING gin (description gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_rtu_equipment_endpoint_trgm
    ON block_rtu.equipment USING gin (endpoint_number gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_rtu_equipment_src_addr_trgm
    ON block_rtu.equipment USING gin (src_address_list gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_rtu_equipment_dst_addr_trgm
    ON block_rtu.equipment USING gin (dst_address_list gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_rtu_equipment_reg_login_trgm
    ON block_rtu.equipment USING gin (reg_login gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_rtu_equipment_reg_addr_trgm
    ON block_rtu.equipment USING gin (reg_address_list gin_trgm_ops);

CREATE OR REPLACE VIEW block_rtu.v_equipment_reg_trunks AS
SELECT
    id,
    name,
    description,
    endpoint_number,
    src_enable,
    dst_enable,
    reg_zone,
    incoming_groups,
    dst_capacity,
    reg_login,
    reg_password,
    reg_address_list
FROM block_rtu.equipment
WHERE equipment_type_code = 6 AND reg_enable = TRUE;

CREATE OR REPLACE VIEW block_rtu.v_equipment_noreg_trunks AS
SELECT
    id,
    name,
    description,
    endpoint_number,
    src_enable,
    dst_enable,
    src_address_list,
    src_port,
    src_zone,
    src_capacity,
    incoming_groups,
    dst_address_list,
    dst_port,
    dst_zone,
    dst_capacity
FROM block_rtu.equipment
WHERE equipment_type_code = 6 AND reg_enable = FALSE;

CREATE OR REPLACE VIEW block_rtu.v_equipment_gateways AS
SELECT
    id,
    name,
    description,
    src_enable,
    dst_enable,
    protocol,
    src_address_list,
    src_port,
    src_zone,
    src_capacity,
    incoming_groups,
    dst_address_list,
    dst_port,
    dst_zone,
    dst_capacity
FROM block_rtu.equipment
WHERE equipment_type_code = 1;
