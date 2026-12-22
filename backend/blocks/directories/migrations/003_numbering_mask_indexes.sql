-- Optimize arbitrary 10-digit phone mask lookups on block_directories.numbering_resource.
-- Every row belongs to a single 3-digit ABC/DEF code and a 7-digit local interval [0..9999999].
-- A GiST index on the 7-digit local int4range enables millisecond lookups for both single
-- contiguous local prefixes (e.g. (XXX) 777-77-XX via && int4range) and 1-2 wildcard patterns
-- (e.g. (XXX) X77-77-XX or (XXX) XX7-77-XX via && int4multirange).

CREATE INDEX IF NOT EXISTS idx_num_res_local_range_gist
    ON block_directories.numbering_resource
    USING gist (int4range((full_from % 10000000)::integer, (full_to % 10000000)::integer, '[]'));

-- Pure integer-only exact check for rare scattered-hole 7-digit local masks (>=3 wildcards
-- across multiple non-contiguous runs). Zero string conversions, zero array allocations.
-- fixed_bits: 7-bit mask where bit (6 - i) is 1 if position i (0..6) is a fixed digit.
-- target_num: 7-digit integer with fixed digits in place and 0 in wildcard positions.
CREATE OR REPLACE FUNCTION block_directories.range_matches_local_mask(
    a INTEGER,
    b INTEGER,
    fixed_bits INTEGER,
    target_num INTEGER
) RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
STRICT
PARALLEL SAFE
COST 1000
AS $$
DECLARE
    p INTEGER := 1000000;
    bit_val INTEGER := 64;
    last_inc_p INTEGER := 0;
    a_d INTEGER;
    t_d INTEGER;
    next_val INTEGER;
BEGIN
    IF a > b THEN
        RETURN FALSE;
    END IF;
    IF fixed_bits = 0 OR (b - a) >= 9999999 THEN
        RETURN TRUE;
    END IF;

    WHILE p >= 1 LOOP
        a_d := (a / p) % 10;
        IF (fixed_bits & bit_val) <> 0 THEN
            t_d := (target_num / p) % 10;
            IF t_d > a_d THEN
                next_val := (a / (p * 10)) * (p * 10) + t_d * p + (target_num % p);
                RETURN next_val <= b;
            ELSIF t_d < a_d THEN
                IF last_inc_p = 0 THEN
                    RETURN FALSE;
                END IF;
                next_val := (a / last_inc_p + 1) * last_inc_p + (target_num % last_inc_p);
                RETURN next_val <= b;
            END IF;
        ELSE
            IF a_d < 9 THEN
                last_inc_p := p;
            END IF;
        END IF;
        p := p / 10;
        bit_val := bit_val >> 1;
    END LOOP;

    RETURN TRUE;
END;
$$;

ANALYZE block_directories.numbering_resource;
