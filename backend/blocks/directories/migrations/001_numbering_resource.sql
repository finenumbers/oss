CREATE SCHEMA IF NOT EXISTS block_directories;

CREATE TABLE IF NOT EXISTS block_directories.numbering_resource (
    id BIGSERIAL PRIMARY KEY,
    code VARCHAR(3) NOT NULL,
    range_from VARCHAR(7) NOT NULL,
    range_to VARCHAR(7) NOT NULL,
    capacity INTEGER NOT NULL,
    operator TEXT NOT NULL,
    gar_territory TEXT NOT NULL,
    inn VARCHAR(20) NOT NULL DEFAULT '',
    full_from BIGINT NOT NULL,
    full_to BIGINT NOT NULL,
    source_file VARCHAR(32) NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_num_res_full_range
    ON block_directories.numbering_resource (full_from, full_to);

CREATE INDEX IF NOT EXISTS idx_num_res_full_to
    ON block_directories.numbering_resource (full_to);

CREATE INDEX IF NOT EXISTS idx_num_res_code
    ON block_directories.numbering_resource (code);

CREATE INDEX IF NOT EXISTS idx_num_res_capacity
    ON block_directories.numbering_resource (capacity);

CREATE INDEX IF NOT EXISTS idx_num_res_inn
    ON block_directories.numbering_resource (inn);

CREATE INDEX IF NOT EXISTS idx_num_res_operator_trgm
    ON block_directories.numbering_resource USING gin (operator gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_num_res_gar_trgm
    ON block_directories.numbering_resource USING gin (gar_territory gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_num_res_inn_trgm
    ON block_directories.numbering_resource USING gin (inn gin_trgm_ops);

-- Exact O(10) check: does closed 10-digit integer interval [a, b] contain at least one
-- number matching a 10-char mask of digits ('0'-'9') and wildcards ('_')?
CREATE OR REPLACE FUNCTION block_directories.range_matches_mask(
    a BIGINT,
    b BIGINT,
    mask TEXT
) RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
STRICT
PARALLEL SAFE
AS $$
DECLARE
    a_str TEXT;
    res INT[];
    pat TEXT[];
    i INT;
    j INT;
    k INT;
    ch TEXT;
    a_digit INT;
    p_digit INT;
    next_val BIGINT;
BEGIN
    IF length(mask) <> 10 THEN
        RETURN TRUE;
    END IF;

    a_str := lpad(a::text, 10, '0');
    res := ARRAY[0, 0, 0, 0, 0, 0, 0, 0, 0, 0];
    pat := ARRAY['_', '_', '_', '_', '_', '_', '_', '_', '_', '_'];

    FOR i IN 1..10 LOOP
        pat[i] := substr(mask, i, 1);
    END LOOP;

    FOR i IN 1..10 LOOP
        ch := pat[i];
        a_digit := ascii(substr(a_str, i, 1)) - 48;

        IF ch = '_' THEN
            res[i] := a_digit;
        ELSE
            p_digit := ascii(ch) - 48;
            IF p_digit = a_digit THEN
                res[i] := p_digit;
            ELSIF p_digit > a_digit THEN
                res[i] := p_digit;
                FOR j IN (i + 1)..10 LOOP
                    res[j] := CASE WHEN pat[j] = '_' THEN 0 ELSE ascii(pat[j]) - 48 END;
                END LOOP;
                EXIT;
            ELSE
                k := i - 1;
                WHILE k >= 1 LOOP
                    IF pat[k] = '_' AND res[k] < 9 THEN
                        EXIT;
                    END IF;
                    k := k - 1;
                END LOOP;

                IF k < 1 THEN
                    RETURN FALSE;
                END IF;

                res[k] := res[k] + 1;
                FOR j IN (k + 1)..10 LOOP
                    res[j] := CASE WHEN pat[j] = '_' THEN 0 ELSE ascii(pat[j]) - 48 END;
                END LOOP;
                EXIT;
            END IF;
        END IF;
    END LOOP;

    next_val := 0;
    FOR i IN 1..10 LOOP
        next_val := next_val * 10 + res[i];
    END LOOP;

    RETURN next_val <= b;
END;
$$;
