-- Clean up phantom trailing "Колонка N" columns created by Eltex SMG-1016M trailing ';'
-- when completely NULL, trim trailing "Колонка N" from historical ingested_files metadata,
-- and backfill unassigned `empty` minute files by unique remote_ip -> sources.address match.

DO $$
DECLARE
    rec RECORD;
    has_data BOOLEAN;
    dropped_any BOOLEAN := FALSE;
    extra_select TEXT := '';
    trimmed JSONB;
    preview_txt TEXT;
BEGIN
    -- 1. Drop phantom "Колонка N" columns from raw_cdrs/raw_columns only if completely NULL
    FOR rec IN
        SELECT col_key
        FROM block_smg_cdr.raw_columns
        WHERE header_name ~ '^Колонка [0-9]+$'
        ORDER BY col_position ASC, col_key ASC
    LOOP
        IF EXISTS (
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = 'block_smg_cdr'
              AND table_name = 'raw_cdrs'
              AND column_name = rec.col_key
        ) THEN
            EXECUTE format(
                'SELECT EXISTS (SELECT 1 FROM block_smg_cdr.raw_cdrs WHERE %I IS NOT NULL)',
                rec.col_key
            ) INTO has_data;
        ELSE
            has_data := FALSE;
        END IF;

        IF NOT has_data THEN
            IF NOT dropped_any THEN
                DROP VIEW IF EXISTS block_smg_cdr.raw_cdrs_view;
                dropped_any := TRUE;
            END IF;
            EXECUTE format(
                'ALTER TABLE block_smg_cdr.raw_cdrs DROP COLUMN IF EXISTS %I',
                rec.col_key
            );
            DELETE FROM block_smg_cdr.raw_columns WHERE col_key = rec.col_key;
        END IF;
    END LOOP;

    IF dropped_any THEN
        SELECT COALESCE(
            string_agg(format(',%sr.%I', E'\n    ', col_key), '' ORDER BY col_position ASC, col_key ASC),
            ''
        )
        INTO extra_select
        FROM block_smg_cdr.raw_columns;

        EXECUTE format(
            'CREATE VIEW block_smg_cdr.raw_cdrs_view AS
SELECT
    r.id,
    r.file_id,
    r.source_marker,
    COALESCE(s.node_name, r.source_node_name) AS node_name,
    COALESCE(s.address, r.source_address) AS source_address,
    COALESCE(s.timezone, r.source_timezone) AS source_timezone,
    r.call_time,
    r.source_file,
    r.line_no,
    r.loaded_at%s
FROM block_smg_cdr.raw_cdrs r
LEFT JOIN block_smg_cdr.sources s
  ON s.source_marker = r.source_marker',
            extra_select
        );
    END IF;

    -- 2. Trim trailing "Колонка N" entries from historical ingested_files header metadata
    FOR rec IN
        SELECT id, headers_json
        FROM block_smg_cdr.ingested_files
        WHERE jsonb_typeof(headers_json) = 'array'
          AND jsonb_array_length(headers_json) > 1
          AND (headers_json ->> (jsonb_array_length(headers_json) - 1)) ~ '^Колонка [0-9]+$'
    LOOP
        trimmed := rec.headers_json;
        WHILE jsonb_array_length(trimmed) > 1
          AND (trimmed ->> (jsonb_array_length(trimmed) - 1)) ~ '^Колонка [0-9]+$'
        LOOP
            trimmed := trimmed - (jsonb_array_length(trimmed) - 1);
        END LOOP;

        SELECT string_agg(t.elem, ', ' ORDER BY t.ord)
        INTO preview_txt
        FROM jsonb_array_elements_text(trimmed) WITH ORDINALITY AS t(elem, ord);

        UPDATE block_smg_cdr.ingested_files
        SET headers_json = trimmed,
            headers_count = jsonb_array_length(trimmed),
            headers_preview = preview_txt
        WHERE id = rec.id;
    END LOOP;

    -- 3. Backfill unassigned `empty` files by unique remote_ip -> sources.address match
    WITH unique_addr_sources AS (
        SELECT
            lower(btrim(regexp_replace(address, '^::ffff:', ''))) AS norm_addr,
            (array_agg(source_marker))[1] AS source_marker,
            (array_agg(node_name))[1] AS node_name,
            (array_agg(address))[1] AS address,
            (array_agg(timezone))[1] AS timezone
        FROM block_smg_cdr.sources
        WHERE btrim(address) <> ''
        GROUP BY 1
        HAVING COUNT(*) = 1
    )
    UPDATE block_smg_cdr.ingested_files f
    SET source_marker = s.source_marker,
        source_node_name = s.node_name,
        source_address = s.address,
        source_timezone = s.timezone
    FROM unique_addr_sources s
    WHERE f.status = 'empty'
      AND f.source_marker IS NULL
      AND f.remote_ip IS NOT NULL
      AND lower(btrim(regexp_replace(f.remote_ip, '^::ffff:', ''))) = s.norm_addr;
END $$;
