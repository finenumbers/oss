-- GIN trigram indexes for fast substring search (ILIKE '%...%') on SMG CDR Details
-- phone number columns. Propagated automatically by PostgreSQL to all monthly partitions.

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_a_number_trgm
    ON block_smg_cdr.cdr_details USING gin (a_number gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_b_number_trgm
    ON block_smg_cdr.cdr_details USING gin (b_number gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_redirect_trgm
    ON block_smg_cdr.cdr_details USING gin (redirect_number gin_trgm_ops);
