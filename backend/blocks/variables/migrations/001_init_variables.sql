CREATE SCHEMA IF NOT EXISTS block_variables;

-- 1. Маркировка и МАВ (состав номеров и клиентов синхронизируется с оконечным оборудованием РТУ)
CREATE TABLE IF NOT EXISTS block_variables.marking (
    phone_number TEXT PRIMARY KEY,
    equipment_id INTEGER,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    client TEXT,
    supplier TEXT,
    marking_mts TEXT,
    marking_megafon TEXT,
    marking_beeline TEXT,
    marking_t2 TEXT,
    mav_mts TEXT,
    mav_megafon TEXT,
    mav_beeline TEXT,
    mav_t2 TEXT
);

CREATE INDEX IF NOT EXISTS idx_variables_marking_client
    ON block_variables.marking (client);
CREATE INDEX IF NOT EXISTS idx_variables_marking_supplier
    ON block_variables.marking (supplier);
CREATE INDEX IF NOT EXISTS idx_variables_marking_enabled
    ON block_variables.marking (enabled);

-- 2. Маски и типы (полная матрица 5-, 6- и 7-разрядных цифрокомбинаций + переопределения по ABC)
CREATE TABLE IF NOT EXISTS block_variables.masks (
    id BIGSERIAL PRIMARY KEY,
    digits SMALLINT NOT NULL,
    category TEXT NOT NULL,
    abc TEXT,
    mask TEXT NOT NULL,
    mask_type TEXT,
    purchase_price TEXT,
    premium_price INTEGER
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_variables_masks_key
    ON block_variables.masks (digits, category, COALESCE(abc, ''), mask);
CREATE INDEX IF NOT EXISTS idx_variables_masks_order
    ON block_variables.masks (mask ASC, digits ASC, category ASC);
CREATE INDEX IF NOT EXISTS idx_variables_masks_digits
    ON block_variables.masks (digits);
CREATE INDEX IF NOT EXISTS idx_variables_masks_category
    ON block_variables.masks (category);
CREATE INDEX IF NOT EXISTS idx_variables_masks_type
    ON block_variables.masks (mask_type);
CREATE INDEX IF NOT EXISTS idx_variables_masks_abc
    ON block_variables.masks (abc);

-- 3. Тарификация (таблица тарифов на исходящую связь и форматов номеров)
CREATE TABLE IF NOT EXISTS block_variables.tariffs (
    id BIGSERIAL PRIMARY KEY,
    direction TEXT NOT NULL,
    region TEXT,
    abc TEXT NOT NULL,
    digits TEXT,
    numbering SMALLINT,
    tariff_type TEXT NOT NULL,
    price NUMERIC(12, 2)
);

CREATE INDEX IF NOT EXISTS idx_variables_tariffs_abc
    ON block_variables.tariffs (abc);
CREATE INDEX IF NOT EXISTS idx_variables_tariffs_type
    ON block_variables.tariffs (tariff_type);
CREATE INDEX IF NOT EXISTS idx_variables_tariffs_numbering
    ON block_variables.tariffs (numbering);
CREATE INDEX IF NOT EXISTS idx_variables_tariffs_direction
    ON block_variables.tariffs (direction);
