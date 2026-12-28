CREATE TABLE IF NOT EXISTS block_management.rtu_actions (
    id BIGSERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    full_number TEXT NOT NULL,
    client TEXT,
    equipment_name TEXT NOT NULL,
    equipment_id INTEGER NOT NULL,
    status_before TEXT,
    status_after TEXT,
    result TEXT NOT NULL,
    details TEXT
);

CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_actions_created_at
    ON block_management.rtu_actions (created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_actions_full_number
    ON block_management.rtu_actions (full_number);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_actions_equipment_id
    ON block_management.rtu_actions (equipment_id);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_actions_result
    ON block_management.rtu_actions (result);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_actions_actor
    ON block_management.rtu_actions (actor);

CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_actions_number_trgm
    ON block_management.rtu_actions USING gin (full_number gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_actions_client_trgm
    ON block_management.rtu_actions USING gin (client gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_actions_eq_name_trgm
    ON block_management.rtu_actions USING gin (equipment_name gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mgmt_rtu_actions_details_trgm
    ON block_management.rtu_actions USING gin (details gin_trgm_ops);
