-- 4. Сети ОПРС (ручное ведение «Сеть» + «ИНН» через XLSX, «Оператор связи» заполняется через DaData API)
CREATE TABLE IF NOT EXISTS block_variables.oprs_networks (
    id BIGSERIAL PRIMARY KEY,
    network TEXT NOT NULL,
    inn TEXT NOT NULL,
    operator TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_variables_oprs_networks_network_id
    ON block_variables.oprs_networks (network ASC, id ASC);
CREATE INDEX IF NOT EXISTS idx_variables_oprs_networks_inn
    ON block_variables.oprs_networks (inn);
CREATE INDEX IF NOT EXISTS idx_variables_oprs_networks_operator
    ON block_variables.oprs_networks (operator);

CREATE INDEX IF NOT EXISTS idx_variables_oprs_networks_network_trgm
    ON block_variables.oprs_networks USING gin (network gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_variables_oprs_networks_inn_trgm
    ON block_variables.oprs_networks USING gin (inn gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_variables_oprs_networks_operator_trgm
    ON block_variables.oprs_networks USING gin (operator gin_trgm_ops);
