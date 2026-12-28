-- Optimize `block_smg_syslog.events` index footprint (~75% smaller indexes, faster COPY ingestion)
-- and lower the default hot SQL index retention to 7 days (10-min `.log.gz` archives and
-- `antifraud_transactions` remain permanently stored).

DROP INDEX IF EXISTS block_smg_syslog.idx_smg_syslog_events_message_trgm;
DROP INDEX IF EXISTS block_smg_syslog.idx_smg_syslog_events_node_stream;
DROP INDEX IF EXISTS block_smg_syslog.idx_smg_syslog_events_node_subsystem;
DROP INDEX IF EXISTS block_smg_syslog.idx_smg_syslog_events_node_severity;

CREATE OR REPLACE FUNCTION block_smg_syslog.drop_expired_events_partitions(p_retention_days INTEGER)
RETURNS INTEGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_days INTEGER := GREATEST(1, COALESCE(p_retention_days, 7));
    v_cutoff_date DATE := ((NOW() AT TIME ZONE 'UTC')::date - v_days);
    v_rec RECORD;
    v_part_date DATE;
    v_dropped INTEGER := 0;
BEGIN
    FOR v_rec IN
        SELECT c.relname
        FROM pg_inherits i
        JOIN pg_class c ON c.oid = i.inhrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE i.inhparent = 'block_smg_syslog.events'::regclass
          AND n.nspname = 'block_smg_syslog'
          AND c.relname ~ '^events_\d{4}_\d{2}_\d{2}$'
    LOOP
        BEGIN
            v_part_date := to_date(substring(v_rec.relname FROM '^events_(\d{4}_\d{2}_\d{2})$'), 'YYYY_MM_DD');
        EXCEPTION WHEN OTHERS THEN
            CONTINUE;
        END;

        IF v_part_date < v_cutoff_date THEN
            EXECUTE format('DROP TABLE IF EXISTS block_smg_syslog.%I', v_rec.relname);
            v_dropped := v_dropped + 1;
        END IF;
    END LOOP;

    RETURN v_dropped;
END;
$$;
