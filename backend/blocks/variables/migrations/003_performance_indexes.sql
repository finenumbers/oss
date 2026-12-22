-- Additional performance indexes for Variables (marking, masks, tariffs).

-- 1. block_variables.marking
CREATE INDEX IF NOT EXISTS idx_variables_marking_equipment_id
    ON block_variables.marking (equipment_id)
    WHERE equipment_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_variables_marking_client_trgm
    ON block_variables.marking USING gin (client gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_variables_marking_supplier_trgm
    ON block_variables.marking USING gin (supplier gin_trgm_ops);

-- 2. block_variables.masks (matches default ORDER BY mask ASC NULLS LAST, id ASC)
CREATE INDEX IF NOT EXISTS idx_variables_masks_mask_id
    ON block_variables.masks (mask ASC, id ASC);

CREATE INDEX IF NOT EXISTS idx_variables_masks_premium_price
    ON block_variables.masks (premium_price)
    WHERE premium_price IS NOT NULL;

-- 3. block_variables.tariffs
CREATE INDEX IF NOT EXISTS idx_variables_tariffs_region
    ON block_variables.tariffs (region);

CREATE INDEX IF NOT EXISTS idx_variables_tariffs_price
    ON block_variables.tariffs (price);

CREATE INDEX IF NOT EXISTS idx_variables_tariffs_region_trgm
    ON block_variables.tariffs USING gin (region gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_variables_tariffs_direction_trgm
    ON block_variables.tariffs USING gin (direction gin_trgm_ops);
