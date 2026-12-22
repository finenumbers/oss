from __future__ import annotations

import logging
from pathlib import Path
from typing import Iterable

import asyncpg

from app.core.block_contract import BlockDefinition, quote_ident
from app.core.settings_store import ensure_settings_table

logger = logging.getLogger(__name__)

# Fixed PostgreSQL advisory lock namespace (int4) to serialize concurrent migrations
# across backend and worker startups.
MIGRATION_ADVISORY_LOCK_NS = 742_911
CORE_MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


async def apply_directory_migrations(
    pool: asyncpg.Pool,
    scope: str,
    migrations_dir: Path,
    *,
    ensure_schema: str | None = None,
) -> list[str]:
    """Idempotently execute sorted .sql files in migrations_dir for the given scope."""
    if not migrations_dir.exists() or not migrations_dir.is_dir():
        return []

    sql_files = sorted(p for p in migrations_dir.iterdir() if p.is_file() and p.suffix == ".sql")
    applied: list[str] = []

    async with pool.acquire() as conn:
        await conn.execute(
            "SELECT pg_advisory_lock($1, hashtext($2))",
            MIGRATION_ADVISORY_LOCK_NS,
            scope,
        )
        try:
            if ensure_schema:
                await conn.execute(f"CREATE SCHEMA IF NOT EXISTS {quote_ident(ensure_schema)}")

            existing_rows = await conn.fetch(
                "SELECT version FROM core.schema_migrations WHERE scope = $1",
                scope,
            )
            already_applied = {r["version"] for r in existing_rows}

            for sql_file in sql_files:
                version = sql_file.name
                if version in already_applied:
                    continue
                sql = sql_file.read_text(encoding="utf-8")
                async with conn.transaction():
                    await conn.execute(sql)
                    await conn.execute(
                        "INSERT INTO core.schema_migrations (scope, version) VALUES ($1, $2)",
                        scope,
                        version,
                    )
                applied.append(version)
                logger.info("Applied migration %s/%s", scope, version)
        finally:
            if not conn.is_closed():
                await conn.execute(
                    "SELECT pg_advisory_unlock($1, hashtext($2))",
                    MIGRATION_ADVISORY_LOCK_NS,
                    scope,
                )

    return applied


async def sync_registered_blocks_db(
    pool: asyncpg.Pool,
    blocks: Iterable[BlockDefinition],
    *,
    run_startup_hooks: bool = False,
) -> None:
    """Ensure core tables, block schema migrations, and block_state rows exist.

    Heavy post-migration `startup_hook`s (seeds, backfills, cross-block rebuilds) run ONLY when
    `run_startup_hooks=True` (i.e. inside the isolated `worker` process without API query timeouts).
    """
    await ensure_settings_table(pool)
    await apply_directory_migrations(
        pool,
        scope="core",
        migrations_dir=CORE_MIGRATIONS_DIR,
        ensure_schema="core",
    )
    blocks_list = list(blocks)
    seen_migration_dirs: set[tuple[str, Path]] = set()
    for block in blocks_list:
        if block.migrations_dir is not None:
            key = (block.resolved_migrations_scope, block.migrations_dir.resolve())
            if key not in seen_migration_dirs:
                seen_migration_dirs.add(key)
                await apply_directory_migrations(
                    pool,
                    scope=block.resolved_migrations_scope,
                    migrations_dir=block.migrations_dir,
                    ensure_schema=block.resolved_schema,
                )
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO core.block_state (block_id)
                VALUES ($1)
                ON CONFLICT (block_id) DO NOTHING
                """,
                block.id,
            )

    if not run_startup_hooks:
        return

    # Run optional post-migration startup hooks (e.g. one-time seeds or cross-block sync)
    for block in blocks_list:
        if block.startup_hook is not None:
            try:
                row_count = await block.startup_hook(pool)
                if row_count is not None:
                    async with pool.acquire() as conn:
                        await conn.execute(
                            """
                            UPDATE core.block_state
                            SET row_count_estimate = $2,
                                sync_status = CASE WHEN sync_status = 'idle' THEN 'ok' ELSE sync_status END,
                                last_synced_at = COALESCE(last_synced_at, NOW()),
                                updated_at = NOW()
                            WHERE block_id = $1
                            """,
                            block.id,
                            int(row_count),
                        )
            except Exception:  # noqa: BLE001
                logger.exception("Startup hook failed for block %r", block.id)
