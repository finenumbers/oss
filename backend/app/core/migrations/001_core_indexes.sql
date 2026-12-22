-- Idempotent performance indexes for core schema tables.
-- Applied automatically via core migrations (scope='core') on startup.

CREATE INDEX IF NOT EXISTS idx_sync_commands_active_dedup
    ON core.sync_commands (block_id, action_id, id ASC)
    WHERE status IN ('pending', 'running');

CREATE INDEX IF NOT EXISTS idx_sync_commands_pending_id
    ON core.sync_commands (id ASC)
    WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS idx_sync_commands_finished_retention
    ON core.sync_commands (COALESCE(processed_at, created_at))
    WHERE status IN ('done', 'error');

CREATE INDEX IF NOT EXISTS idx_auth_sessions_user_id
    ON core.auth_sessions (user_id);
