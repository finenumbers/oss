-- Align `block_smg_syslog.events` sort indexes with QueryEngine default
-- `ORDER BY "event_time" DESC NULLS LAST, "id" ASC` (both per-node and per-10-min-slot)
-- so PostgreSQL uses an instant Index Scan instead of heap sort on large daily partitions.

DROP INDEX IF EXISTS block_smg_syslog.idx_smg_syslog_events_node_time;
DROP INDEX IF EXISTS block_smg_syslog.idx_smg_syslog_events_node_slot;

CREATE INDEX IF NOT EXISTS idx_smg_syslog_events_node_time_desc_id_asc
    ON block_smg_syslog.events (node_key, event_time DESC NULLS LAST, id ASC);

CREATE INDEX IF NOT EXISTS idx_smg_syslog_events_node_slot_time_desc_id_asc
    ON block_smg_syslog.events (node_key, slot_local_start, event_time DESC NULLS LAST, id ASC);
