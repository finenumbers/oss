-- Drop low-cardinality unused B-tree index on ip_version (cardinality=2, ~172 MB on prod, idx_scan=0).
-- Unfiltered facets are served directly from block_directories.grchc_unfiltered_facets.
DROP INDEX IF EXISTS block_directories.idx_grchc_ip_version;
