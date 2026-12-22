-- Additional performance indexes for Directories (numbering_resource & GRCHC GeoIP).
-- Note: grchc_* indexes are also mirrored in grchc_collector.py during blue-green staging swaps.

-- 1. block_directories.numbering_resource
-- Matches default ORDER BY code ASC NULLS LAST, id ASC pagination.
CREATE INDEX IF NOT EXISTS idx_num_res_code_id
    ON block_directories.numbering_resource (code ASC, id ASC);

CREATE INDEX IF NOT EXISTS idx_num_res_code_full_range
    ON block_directories.numbering_resource (code, full_from, full_to);

CREATE INDEX IF NOT EXISTS idx_num_res_operator
    ON block_directories.numbering_resource (operator);

CREATE INDEX IF NOT EXISTS idx_num_res_source_file
    ON block_directories.numbering_resource (source_file);

-- 2. block_directories.grchc_locations (exact facet equality & sorting)
CREATE INDEX IF NOT EXISTS idx_grchc_loc_country_name
    ON block_directories.grchc_locations (country_name);

CREATE INDEX IF NOT EXISTS idx_grchc_loc_region_name
    ON block_directories.grchc_locations (region_name);

CREATE INDEX IF NOT EXISTS idx_grchc_loc_city_name
    ON block_directories.grchc_locations (city_name);

-- 3. block_directories.grchc_unfiltered_facets (index-only lookup for single-column cached counts)
CREATE INDEX IF NOT EXISTS idx_grchc_facets_col_val_cnt
    ON block_directories.grchc_unfiltered_facets (col_key, val)
    INCLUDE (cnt);
