-- Drop unused columns and their indexes from `block_itoolabs.domains` and `block_itoolabs.numbers`.

DROP INDEX IF EXISTS block_itoolabs.idx_itoolabs_domains_billing_type;
DROP INDEX IF EXISTS block_itoolabs.idx_itoolabs_domains_own_region;
DROP INDEX IF EXISTS block_itoolabs.idx_itoolabs_domains_services_trgm;
DROP INDEX IF EXISTS block_itoolabs.idx_itoolabs_domains_active_crm_trgm;
DROP INDEX IF EXISTS block_itoolabs.idx_itoolabs_domains_access_url_trgm;

ALTER TABLE block_itoolabs.domains
    DROP COLUMN IF EXISTS billing_type,
    DROP COLUMN IF EXISTS own_region,
    DROP COLUMN IF EXISTS max_lines,
    DROP COLUMN IF EXISTS count_sip,
    DROP COLUMN IF EXISTS allowed_call_directions,
    DROP COLUMN IF EXISTS services,
    DROP COLUMN IF EXISTS active_crm,
    DROP COLUMN IF EXISTS disabled_at,
    DROP COLUMN IF EXISTS access_url;

DROP INDEX IF EXISTS block_itoolabs.idx_itoolabs_numbers_route_type;
DROP INDEX IF EXISTS block_itoolabs.idx_itoolabs_numbers_crm;
DROP INDEX IF EXISTS block_itoolabs.idx_itoolabs_numbers_blocked_status;
DROP INDEX IF EXISTS block_itoolabs.idx_itoolabs_numbers_responsible_trgm;
DROP INDEX IF EXISTS block_itoolabs.idx_itoolabs_numbers_work_target_trgm;
DROP INDEX IF EXISTS block_itoolabs.idx_itoolabs_numbers_other_target_trgm;

ALTER TABLE block_itoolabs.numbers
    DROP COLUMN IF EXISTS route_type,
    DROP COLUMN IF EXISTS work_target,
    DROP COLUMN IF EXISTS other_target,
    DROP COLUMN IF EXISTS responsible,
    DROP COLUMN IF EXISTS crm,
    DROP COLUMN IF EXISTS blocked_status,
    DROP COLUMN IF EXISTS disabled;
