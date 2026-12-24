ALTER TABLE block_numbering.purchased_numbers
    ADD COLUMN IF NOT EXISTS client TEXT;

CREATE INDEX IF NOT EXISTS idx_numbering_purchased_client
    ON block_numbering.purchased_numbers (client);

CREATE INDEX IF NOT EXISTS idx_numbering_purchased_client_trgm
    ON block_numbering.purchased_numbers USING gin (client gin_trgm_ops);
