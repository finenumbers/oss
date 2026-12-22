-- GIN trigram indexes for fast substring search on Variables technical keys (phone, mask, ABC).

CREATE INDEX IF NOT EXISTS idx_variables_marking_phone_trgm
    ON block_variables.marking USING gin (phone_number gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_variables_masks_abc_trgm
    ON block_variables.masks USING gin (abc gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_variables_masks_mask_trgm
    ON block_variables.masks USING gin (mask gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_variables_tariffs_abc_trgm
    ON block_variables.tariffs USING gin (abc gin_trgm_ops);
