-- Map Eltex SMG `release_side_mark = 'internal'` to the Russian label 'Шлюз'
-- for already-ingested rows in the monthly-partitioned `block_smg_cdr.cdr_details` table.

UPDATE block_smg_cdr.cdr_details
SET release_side = 'Шлюз'
WHERE lower(btrim(release_side)) = 'internal';
