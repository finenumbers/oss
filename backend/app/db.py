from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

import asyncpg

logger = logging.getLogger(__name__)

BLOCK_UPDATED_CHANNEL = "oss_block_updated"
WORKER_COMMAND_CHANNEL = "oss_worker_cmd"
MAX_NOTIFY_ERROR_LENGTH = 500


def _truncate_notify_error(err: str | None) -> str | None:
    if not err:
        return None
    if len(err) <= MAX_NOTIFY_ERROR_LENGTH:
        return err
    return err[: MAX_NOTIFY_ERROR_LENGTH - 1] + "…"

CORE_BOOTSTRAP_SQL = """
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE SCHEMA IF NOT EXISTS core;

CREATE TABLE IF NOT EXISTS core.schema_migrations (
    scope TEXT NOT NULL,
    version TEXT NOT NULL,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (scope, version)
);

CREATE TABLE IF NOT EXISTS core.block_state (
    block_id TEXT PRIMARY KEY,
    data_version BIGINT NOT NULL DEFAULT 0,
    sync_status TEXT NOT NULL DEFAULT 'idle',
    last_synced_at TIMESTAMPTZ,
    last_error TEXT,
    row_count_estimate BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS core.sync_commands (
    id BIGSERIAL PRIMARY KEY,
    block_id TEXT NOT NULL,
    action_id TEXT NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    status TEXT NOT NULL DEFAULT 'pending',
    result JSONB,
    error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    processed_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_sync_commands_pending
    ON core.sync_commands (status, created_at)
    WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS core.block_group_settings (
    group_id TEXT NOT NULL,
    setting_key TEXT NOT NULL,
    value TEXT NOT NULL DEFAULT '',
    is_secret BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (group_id, setting_key)
);

CREATE TABLE IF NOT EXISTS core.auth_users (
    id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS core.auth_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id SMALLINT NOT NULL REFERENCES core.auth_users(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL,
    ip_address TEXT,
    user_agent TEXT
);

CREATE INDEX IF NOT EXISTS idx_auth_sessions_expires_at
    ON core.auth_sessions (expires_at);
"""


class Database:
    def __init__(
        self,
        dsn: str,
        *,
        command_timeout: float | None = 30.0,
        min_size: int = 2,
        max_size: int = 20,
    ) -> None:
        self.dsn = dsn
        self.command_timeout = command_timeout
        self.min_size = max(1, int(min_size))
        self.max_size = max(self.min_size, int(max_size))
        self.pool: asyncpg.Pool | None = None

    async def connect(self) -> None:
        if self.pool is not None:
            return
        self.pool = await asyncpg.create_pool(
            dsn=self.dsn,
            min_size=self.min_size,
            max_size=self.max_size,
            command_timeout=self.command_timeout,
        )
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(742911, hashtext('core:bootstrap'))"
                )
                await conn.execute(CORE_BOOTSTRAP_SQL)
        logger.info("Connected to PostgreSQL and verified core schema")

    async def close(self) -> None:
        if self.pool is not None:
            await self.pool.close()
            self.pool = None

    def require_pool(self) -> asyncpg.Pool:
        if self.pool is None:
            raise RuntimeError("Database pool is not initialized")
        return self.pool

    async def bump_block_version(
        self,
        block_id: str,
        *,
        sync_status: str = "ok",
        row_count_estimate: int | None = None,
        last_error: str | None = None,
        conn: asyncpg.Connection | None = None,
    ) -> int:
        """Atomically increment block data_version and broadcast PG NOTIFY."""
        pool = self.require_pool()

        async def _execute(c: asyncpg.Connection) -> int:
            now = datetime.now(timezone.utc)
            version: int = await c.fetchval(
                """
                INSERT INTO core.block_state (
                    block_id, data_version, sync_status, last_synced_at, last_error, row_count_estimate, updated_at
                )
                VALUES ($1, 1, $2, $3, $4, COALESCE($5, 0), $3)
                ON CONFLICT (block_id) DO UPDATE SET
                    data_version = core.block_state.data_version + 1,
                    sync_status = EXCLUDED.sync_status,
                    last_synced_at = CASE WHEN $2 = 'ok' THEN $3 ELSE core.block_state.last_synced_at END,
                    last_error = EXCLUDED.last_error,
                    row_count_estimate = COALESCE($5, core.block_state.row_count_estimate),
                    updated_at = $3
                RETURNING data_version
                """,
                block_id,
                sync_status,
                now,
                last_error,
                row_count_estimate,
            )
            payload = json.dumps(
                {
                    "block_id": block_id,
                    "version": version,
                    "sync_status": sync_status,
                    "last_error": _truncate_notify_error(last_error),
                    "ts": now.isoformat(),
                }
            )
            await c.execute("SELECT pg_notify($1, $2)", BLOCK_UPDATED_CHANNEL, payload)
            return version

        if conn is not None:
            return await _execute(conn)
        async with pool.acquire() as acquired:
            return await _execute(acquired)

    async def set_block_sync_status(
        self,
        block_id: str,
        sync_status: str,
        *,
        last_error: str | None = None,
    ) -> None:
        pool = self.require_pool()
        now = datetime.now(timezone.utc)
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO core.block_state (block_id, data_version, sync_status, last_error, updated_at)
                VALUES ($1, 0, $2, $3, $4)
                ON CONFLICT (block_id) DO UPDATE SET
                    sync_status = EXCLUDED.sync_status,
                    last_error = EXCLUDED.last_error,
                    updated_at = EXCLUDED.updated_at
                """,
                block_id,
                sync_status,
                last_error,
                now,
            )
            payload = json.dumps(
                {
                    "block_id": block_id,
                    "sync_status": sync_status,
                    "last_error": _truncate_notify_error(last_error),
                    "status_only": True,
                    "ts": now.isoformat(),
                }
            )
            await conn.execute("SELECT pg_notify($1, $2)", BLOCK_UPDATED_CHANNEL, payload)

    async def mark_block_sync_unchanged(
        self,
        block_id: str,
        *,
        row_count_estimate: int | None = None,
        notify_status: bool = True,
    ) -> int:
        """Record a no-op collector run without bumping data_version or triggering row reloads.

        When `notify_status=True`, emits a `status_only` PG NOTIFY so UI spinners reset
        cleanly from `running`/`error` back to `ok`.
        """
        pool = self.require_pool()
        now = datetime.now(timezone.utc)
        async with pool.acquire() as conn:
            version: int = await conn.fetchval(
                """
                INSERT INTO core.block_state (
                    block_id, data_version, sync_status, last_synced_at, last_error, row_count_estimate, updated_at
                )
                VALUES ($1, 0, 'ok', $2, NULL, COALESCE($3, 0), $2)
                ON CONFLICT (block_id) DO UPDATE SET
                    sync_status = 'ok',
                    last_synced_at = $2,
                    last_error = NULL,
                    row_count_estimate = COALESCE($3, core.block_state.row_count_estimate),
                    updated_at = $2
                RETURNING data_version
                """,
                block_id,
                now,
                row_count_estimate,
            )
            if notify_status:
                payload = json.dumps(
                    {
                        "block_id": block_id,
                        "sync_status": "ok",
                        "last_error": None,
                        "status_only": True,
                        "ts": now.isoformat(),
                    }
                )
                await conn.execute("SELECT pg_notify($1, $2)", BLOCK_UPDATED_CHANNEL, payload)
            return int(version)

    async def enqueue_worker_command_ex(
        self,
        block_id: str,
        action_id: str,
        payload: dict[str, Any] | None = None,
        *,
        deduplicate: bool = False,
        deduplicate_running: bool = True,
    ) -> tuple[int, bool]:
        pool = self.require_pool()
        return await enqueue_worker_command_with_pool(
            pool,
            block_id,
            action_id,
            payload,
            deduplicate=deduplicate,
            deduplicate_running=deduplicate_running,
        )

    async def enqueue_worker_command(
        self,
        block_id: str,
        action_id: str,
        payload: dict[str, Any] | None = None,
    ) -> int:
        cmd_id, _ = await self.enqueue_worker_command_ex(block_id, action_id, payload, deduplicate=False)
        return cmd_id


async def enqueue_worker_command_with_pool(
    pool: asyncpg.Pool,
    block_id: str,
    action_id: str,
    payload: dict[str, Any] | None = None,
    *,
    deduplicate: bool = False,
    deduplicate_running: bool = True,
) -> tuple[int, bool]:
    """Enqueue an async worker command with optional payload-aware deduplication.

    When `deduplicate_running=False`, deduplication checks only `'pending'` commands so a new
    data-change trigger arriving while an earlier run is already `'running'` (on a stale DB
    snapshot) always queues one follow-up `'pending'` pass without losing updates.
    """
    encoded = json.dumps(payload or {}, sort_keys=True, separators=(",", ":"))
    async with pool.acquire() as conn:
        async with conn.transaction():
            if deduplicate:
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"sync_cmd:{block_id}:{action_id}:{encoded}",
                )
                status_filter = (
                    "status IN ('pending', 'running')"
                    if deduplicate_running
                    else "status = 'pending'"
                )
                existing_id = await conn.fetchval(
                    f"""
                    SELECT id
                    FROM core.sync_commands
                    WHERE block_id = $1
                      AND action_id = $2
                      AND payload = $3::jsonb
                      AND {status_filter}
                    ORDER BY id ASC
                    LIMIT 1
                    """,
                    block_id,
                    action_id,
                    encoded,
                )
                if existing_id is not None:
                    return int(existing_id), True

            cmd_id: int = await conn.fetchval(
                """
                INSERT INTO core.sync_commands (block_id, action_id, payload)
                VALUES ($1, $2, $3::jsonb)
                RETURNING id
                """,
                block_id,
                action_id,
                encoded,
            )
            await conn.execute(
                "SELECT pg_notify($1, $2)",
                WORKER_COMMAND_CHANNEL,
                json.dumps({"id": cmd_id, "block_id": block_id, "action_id": action_id}),
            )
            return int(cmd_id), False
