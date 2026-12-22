-- Expose `enabled` flag on equipment views and registrations table so disabled RTU trunks
-- remain visible in lists and can be styled in muted gray (`tone="muted"`).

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
    reg_address_list,
    enabled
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
    dst_capacity,
    enabled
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
    dst_capacity,
    enabled
FROM block_rtu.equipment
WHERE equipment_type_code = 1;

ALTER TABLE block_rtu.registrations
    ADD COLUMN IF NOT EXISTS enabled BOOLEAN NOT NULL DEFAULT TRUE;

UPDATE block_rtu.registrations AS r
SET enabled = e.enabled
FROM block_rtu.equipment AS e
WHERE r.gateway_id = e.id;
