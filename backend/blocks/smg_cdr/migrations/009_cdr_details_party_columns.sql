-- Add RTU equipment description party columns (`a_party`, `b_party`) to SMG CDR Details
-- across all nodes and monthly partitions, plus composite and trigram indexes for filtering.

ALTER TABLE block_smg_cdr.cdr_details
    ADD COLUMN IF NOT EXISTS a_party TEXT,
    ADD COLUMN IF NOT EXISTS b_party TEXT;

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_marker_a_party
    ON block_smg_cdr.cdr_details (source_marker, a_party);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_marker_b_party
    ON block_smg_cdr.cdr_details (source_marker, b_party);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_a_party_trgm
    ON block_smg_cdr.cdr_details USING gin (a_party gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_smg_cdr_details_b_party_trgm
    ON block_smg_cdr.cdr_details USING gin (b_party gin_trgm_ops);
