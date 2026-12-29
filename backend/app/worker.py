from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import asyncpg

from app.config import settings
from app.core.block_contract import BlockDefinition, CollectorContext
from app.core.migrations import sync_registered_blocks_db
from app.core.registry import BlockRegistry
from app.core.schedule_settings import compute_next_run_at, resolve_block_schedule
from app.core.secrets_crypto import migrate_plaintext_secrets_in_db
from app.core.settings_store import get_group_settings_raw
from app.db import BLOCK_UPDATED_CHANNEL, Database, WORKER_COMMAND_CHANNEL

logger = logging.getLogger("oss.worker")

STALE_SYNC_ERROR = "Предыдущая синхронизация была прервана при перезапуске воркера"
STALE_CMD_ERROR = "Команда была прервана при перезапуске воркера"
CANCELLED_SYNC_ERROR = "Синхронизация прервана при остановке воркера"
CANCELLED_CMD_ERROR = "Команда прервана при остановке воркера"
WORKER_HEARTBEAT_PATH = Path(os.getenv("OSS_WORKER_HEARTBEAT_FILE", "/tmp/oss_worker_heartbeat"))
WORKER_HEARTBEAT_INTERVAL_SECONDS = 10.0


async def recover_stale_running_states(pool: asyncpg.Pool) -> tuple[int, int]:
    """Reset orphaned 'running' states in block_state and sync_commands after hard crash/restart."""
    now = datetime.now(timezone.utc)
    async with pool.acquire() as conn:
        async with conn.transaction():
            stale_blocks = await conn.fetch(
                """
                UPDATE core.block_state
                SET sync_status = 'error',
                    last_error = $1,
                    updated_at = $2
                WHERE sync_status = 'running'
                RETURNING block_id
                """,
                STALE_SYNC_ERROR,
                now,
            )
            for row in stale_blocks:
                payload = json.dumps(
                    {
                        "block_id": row["block_id"],
                        "sync_status": "error",
                        "last_error": STALE_SYNC_ERROR,
                        "status_only": True,
                        "ts": now.isoformat(),
                    }
                )
                await conn.execute("SELECT pg_notify($1, $2)", BLOCK_UPDATED_CHANNEL, payload)

            stale_cmds = await conn.fetch(
                """
                UPDATE core.sync_commands
                SET status = 'error',
                    error = $1,
                    processed_at = $2
                WHERE status = 'running'
                RETURNING id
                """,
                STALE_CMD_ERROR,
                now,
            )

    if stale_blocks or stale_cmds:
        logger.warning(
            "Recovered stale running states on startup: %d block(s), %d command(s)",
            len(stale_blocks),
            len(stale_cmds),
        )
    return len(stale_blocks), len(stale_cmds)


def _parse_delete_count(command_tag: str) -> int:
    try:
        return int(command_tag.split()[-1])
    except (ValueError, IndexError):
        return 0


async def prune_expired_core_records(
    pool: asyncpg.Pool,
    *,
    command_retention_days: int | None = None,
) -> tuple[int, int]:
    """Delete expired auth sessions and old finished sync_commands to keep core tables bounded."""
    retention_days = (
        max(1, int(command_retention_days))
        if command_retention_days is not None
        else max(1, int(settings.oss_sync_commands_retention_days))
    )
    async with pool.acquire() as conn:
        sessions_tag = await conn.execute(
            "DELETE FROM core.auth_sessions WHERE expires_at <= NOW()"
        )
        commands_tag = await conn.execute(
            """
            DELETE FROM core.sync_commands
            WHERE status IN ('done', 'error')
              AND COALESCE(processed_at, created_at) < NOW() - make_interval(days => $1)
            """,
            retention_days,
        )
    deleted_sessions = _parse_delete_count(sessions_tag)
    deleted_commands = _parse_delete_count(commands_tag)
    if deleted_sessions or deleted_commands:
        logger.info(
            "Housekeeping pruned %d expired session(s) and %d old sync command(s)",
            deleted_sessions,
            deleted_commands,
        )
    return deleted_sessions, deleted_commands


class BlockWorker:
    """Isolated background runner for block collectors and queued toolbar commands."""

    def __init__(self) -> None:
        # Worker performs long bulk COPY / CREATE INDEX / ANALYZE operations; do not enforce 30s API timeout.
        self.db = Database(settings.database_url, command_timeout=None)
        self.registry = BlockRegistry()
        self._stop_event = asyncio.Event()
        self._cmd_wakeup = asyncio.Event()
        self._schedule_events: dict[str, asyncio.Event] = {}
        self._block_locks: dict[str, asyncio.Lock] = {}
        self._error_backoffs: dict[str, float] = {}
        self._max_concurrent_commands = max(1, int(settings.oss_worker_max_concurrent_commands))
        self._cmd_semaphore = asyncio.Semaphore(self._max_concurrent_commands)
        self._active_cmd_tasks: set[asyncio.Task[None]] = set()
        self._busy_command_blocks: set[str] = set()

    def _schedule_event_for(self, block_id: str) -> asyncio.Event:
        ev = self._schedule_events.get(block_id)
        if ev is None:
            ev = asyncio.Event()
            self._schedule_events[block_id] = ev
        return ev

    def _wake_group_schedulers(self, group_id: str | None = None) -> None:
        if group_id:
            for block in self.registry.get_group_blocks(group_id):
                if block.collector is not None:
                    self._error_backoffs.pop(block.id, None)
                    self._schedule_event_for(block.id).set()
        else:
            self._error_backoffs.clear()
            for ev in self._schedule_events.values():
                ev.set()

    @staticmethod
    def _max_error_backoff_seconds(interval_seconds: float) -> float:
        """Keep retry backoff bounded relative to the block's schedule interval."""
        if interval_seconds <= 300.0:
            return min(max(interval_seconds * 2.0, 60.0), 300.0)
        return min(max(interval_seconds, 60.0), 1800.0)

    def _lock_for(self, block_id: str) -> asyncio.Lock:
        lock = self._block_locks.get(block_id)
        if lock is None:
            lock = asyncio.Lock()
            self._block_locks[block_id] = lock
        return lock

    async def run_collector_once(
        self,
        block: BlockDefinition,
        *,
        wait_if_running: bool = False,
        wake_scheduler: bool = False,
    ) -> dict[str, Any]:
        if block.collector is None:
            return {"status": "skipped", "reason": "no_collector"}

        lock = self._lock_for(block.id)
        if not wait_if_running and lock.locked():
            return {"status": "skipped", "reason": "already_running"}

        async with lock:
            await self.db.set_block_sync_status(block.id, "running")
            ctx = CollectorContext(
                block_id=block.id,
                schema_name=block.resolved_schema,
                pool=self.db.require_pool(),
                notify_updated=lambda **kw: self.db.bump_block_version(block.id, **kw),
            )
            try:
                row_count = await block.collector.handler(ctx)
                if ctx.data_changed:
                    version = await self.db.bump_block_version(
                        block.id,
                        sync_status="ok",
                        row_count_estimate=row_count,
                        last_error=None,
                    )
                    logger.info("Collector %r finished (version=%d, rows=%s)", block.id, version, row_count)
                else:
                    version = await self.db.mark_block_sync_unchanged(
                        block.id,
                        row_count_estimate=row_count,
                        notify_status=True,
                    )
                    logger.debug(
                        "Collector %r finished with no data changes (version=%d, rows=%s)",
                        block.id,
                        version,
                        row_count,
                    )
                self._error_backoffs.pop(block.id, None)
                if wake_scheduler and block.id in self._schedule_events:
                    self._schedule_events[block.id].set()
                return {
                    "status": "ok",
                    "version": version,
                    "row_count": row_count,
                    "changed": ctx.data_changed,
                }
            except asyncio.CancelledError:
                logger.warning("Collector %r cancelled during shutdown", block.id)
                with suppress(BaseException):
                    await asyncio.wait_for(
                        self.db.set_block_sync_status(
                            block.id,
                            "error",
                            last_error=CANCELLED_SYNC_ERROR,
                        ),
                        timeout=3.0,
                    )
                raise
            except Exception as exc:
                logger.exception("Collector %r failed", block.id)
                await self.db.set_block_sync_status(block.id, "error", last_error=str(exc))
                raise

    async def _wait_for_schedule_or_stop(self, block_id: str, timeout: float | None) -> bool:
        """Wait until timeout expires, settings change for block_id's group, or worker stops.

        Returns True if woken by settings change or stop; False if timeout elapsed.
        """
        sched_ev = self._schedule_event_for(block_id)
        wait_sched = asyncio.create_task(sched_ev.wait())
        wait_stop = asyncio.create_task(self._stop_event.wait())
        try:
            done, _pending = await asyncio.wait(
                {wait_sched, wait_stop},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            return bool(done)
        finally:
            for task in (wait_sched, wait_stop):
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    async def _scheduler_loop(self, block: BlockDefinition) -> None:
        spec = block.collector
        if spec is None:
            return

        pool = self.db.require_pool()
        group_id = block.resolved_group_id
        sched_ev = self._schedule_event_for(block.id)

        # Initial load on start (honoring configured run_on_start setting)
        try:
            raw_settings = await get_group_settings_raw(pool, group_id)
            schedule = resolve_block_schedule(block, raw_settings)
            if schedule.run_on_start:
                async with pool.acquire() as conn:
                    version = await conn.fetchval(
                        "SELECT data_version FROM core.block_state WHERE block_id = $1",
                        block.id,
                    )
                if not version:
                    await self.run_collector_once(block)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Initial run_on_start check failed for %r", block.id)

        while not self._stop_event.is_set():
            sched_ev.clear()
            try:
                raw_settings = await get_group_settings_raw(pool, group_id)
                schedule = resolve_block_schedule(block, raw_settings)

                if not schedule.enabled:
                    logger.info("Auto-sync disabled for %r; waiting for settings update", block.id)
                    await self._wait_for_schedule_or_stop(block.id, timeout=None)
                    continue

                async with pool.acquire() as conn:
                    last_synced_at = await conn.fetchval(
                        "SELECT last_synced_at FROM core.block_state WHERE block_id = $1",
                        block.id,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                backoff = self._error_backoffs.get(block.id, 60.0)
                logger.exception("Scheduler state check failed for %r; backing off %.0fs", block.id, backoff)
                self._error_backoffs[block.id] = min(backoff * 2.0, 300.0)
                await self._wait_for_schedule_or_stop(block.id, timeout=backoff)
                continue

            now = datetime.now(timezone.utc)
            next_run = compute_next_run_at(schedule, now_utc=now, last_synced_at_utc=last_synced_at)
            if next_run is None:
                await self._wait_for_schedule_or_stop(block.id, timeout=None)
                continue

            delay = (next_run - now).total_seconds()
            if delay > 0:
                logger.info(
                    "Next auto-sync for %r (%s): %s (in %.0fs)",
                    block.id,
                    schedule.mode,
                    next_run.isoformat(),
                    delay,
                )
                woken = await self._wait_for_schedule_or_stop(block.id, timeout=delay)
                if woken:
                    continue
                remaining = (next_run - datetime.now(timezone.utc)).total_seconds()
                if remaining > 0 and not self._stop_event.is_set():
                    woken = await self._wait_for_schedule_or_stop(block.id, timeout=remaining)
                    if woken:
                        continue

            if self._stop_event.is_set():
                break

            # Re-verify enabled right before executing
            try:
                raw_settings = await get_group_settings_raw(pool, group_id)
                schedule = resolve_block_schedule(block, raw_settings)
                if not schedule.enabled:
                    continue

                result = await self.run_collector_once(block)
                self._error_backoffs.pop(block.id, None)
                if result.get("status") == "skipped":
                    reason = result.get("reason")
                    if reason == "no_collector":
                        return
                    # Avoid tight spin-loop when a manual sync_now already holds the block lock.
                    await self._wait_for_schedule_or_stop(block.id, timeout=5.0)
            except asyncio.CancelledError:
                raise
            except Exception:
                # Bounded backoff proportional to schedule interval; woken immediately by settings save or manual sync_now.
                max_backoff = self._max_error_backoff_seconds(schedule.interval_seconds)
                backoff = min(self._error_backoffs.get(block.id, 60.0), max_backoff)
                self._error_backoffs[block.id] = min(backoff * 2.0, max_backoff)
                logger.warning("Auto-sync for %r backing off %.0fs after failure", block.id, backoff)
                await self._wait_for_schedule_or_stop(block.id, timeout=backoff)

    def _handle_worker_notify(self, _conn: Any, _pid: int, _channel: str, payload: str) -> None:
        try:
            data = json.loads(payload) if payload else {}
        except json.JSONDecodeError:
            data = {}
        if isinstance(data, dict) and data.get("event") == "settings_updated":
            group_id = data.get("group_id")
            logger.info("Received settings_updated for group %r; refreshing schedules", group_id)
            self._wake_group_schedulers(group_id if isinstance(group_id, str) else None)
            return
        self._cmd_wakeup.set()

    async def _broadcast_resync(self) -> None:
        """Broadcast a global resync notification so SSE clients refresh after a PG disconnect."""
        if self.db.pool is None:
            return
        payload = json.dumps({"resync": True, "ts": datetime.now(timezone.utc).isoformat()})
        with suppress(Exception):
            async with self.db.pool.acquire() as conn:
                await conn.execute("SELECT pg_notify($1, $2)", BLOCK_UPDATED_CHANNEL, payload)

    async def _listen_commands(self) -> None:
        backoff = 0.5
        ever_connected = False
        had_disconnect = False
        while not self._stop_event.is_set():
            conn: asyncpg.Connection | None = None
            try:
                conn = await asyncpg.connect(
                    dsn=settings.database_url,
                    timeout=10.0,
                    command_timeout=10.0,
                )
                await conn.add_listener(WORKER_COMMAND_CHANNEL, self._handle_worker_notify)
                backoff = 0.5
                if had_disconnect:
                    logger.info("Worker command LISTEN reconnected; waking command & schedule loops")
                    self._cmd_wakeup.set()
                    self._wake_group_schedulers(None)
                    await self._broadcast_resync()
                ever_connected = True
                had_disconnect = False

                while not self._stop_event.is_set():
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=5.0)
                        break
                    except asyncio.TimeoutError:
                        pass
                    if conn.is_closed():
                        raise ConnectionError("Worker command LISTEN connection closed")
                    await asyncio.wait_for(conn.fetchval("SELECT 1"), timeout=5.0)
            except asyncio.CancelledError:
                break
            except Exception:
                had_disconnect = True
                logger.exception("Worker command LISTEN error; reconnecting in %.1fs", backoff)
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                backoff = min(backoff * 2.0, 10.0)
            finally:
                if conn is not None and not conn.is_closed():
                    with suppress(Exception):
                        await conn.remove_listener(WORKER_COMMAND_CHANNEL, self._handle_worker_notify)
                    with suppress(Exception):
                        await conn.close()

    async def _execute_claimed_command(
        self,
        cmd_id: int,
        block_id: str,
        action_id: str,
        payload: dict[str, Any],
    ) -> None:
        pool = self.db.require_pool()
        block = self.registry.get(block_id)
        try:
            async with self._cmd_semaphore:
                if block is None:
                    raise ValueError(f"Unknown block {block_id!r}")
                action_handler = (
                    block.action_handlers.get(action_id)
                    or block.internal_action_handlers.get(action_id)
                )
                if action_handler is not None:
                    lock = self._lock_for(block.id)
                    async with lock:
                        await self.db.set_block_sync_status(block.id, "running")
                        ctx = CollectorContext(
                            block_id=block.id,
                            schema_name=block.resolved_schema,
                            pool=pool,
                            notify_updated=lambda **kw: self.db.bump_block_version(block.id, **kw),
                        )
                        try:
                            result = await action_handler(payload, ctx)
                        except asyncio.CancelledError:
                            with suppress(BaseException):
                                await asyncio.wait_for(
                                    self.db.set_block_sync_status(
                                        block.id,
                                        "error",
                                        last_error=CANCELLED_CMD_ERROR,
                                    ),
                                    timeout=3.0,
                                )
                            raise
                        except Exception as exc:
                            with suppress(Exception):
                                await self.db.set_block_sync_status(
                                    block.id,
                                    "error",
                                    last_error=str(exc),
                                )
                            raise
                elif action_id == "sync_now":
                    result = await self.run_collector_once(
                        block,
                        wait_if_running=True,
                        wake_scheduler=True,
                    )
                else:
                    raise ValueError(f"Action {action_id!r} has no worker handler in block {block_id!r}")

                async with pool.acquire() as conn:
                    await conn.execute(
                        """
                        UPDATE core.sync_commands
                        SET status = 'done', result = $2::jsonb, processed_at = NOW()
                        WHERE id = $1
                        """,
                        cmd_id,
                        json.dumps(result),
                    )
        except asyncio.CancelledError:
            logger.warning("Command #%d (%s/%s) cancelled during shutdown", cmd_id, block_id, action_id)
            with suppress(BaseException):
                async with pool.acquire() as conn:
                    await asyncio.wait_for(
                        conn.execute(
                            """
                            UPDATE core.sync_commands
                            SET status = 'error', error = $2, processed_at = NOW()
                            WHERE id = $1 AND status = 'running'
                            """,
                            cmd_id,
                            CANCELLED_CMD_ERROR,
                        ),
                        timeout=3.0,
                    )
            raise
        except Exception as exc:
            logger.exception("Failed command #%d (%s/%s)", cmd_id, block_id, action_id)
            with suppress(Exception):
                async with pool.acquire() as conn:
                    await conn.execute(
                        """
                        UPDATE core.sync_commands
                        SET status = 'error', error = $2, processed_at = NOW()
                        WHERE id = $1
                        """,
                        cmd_id,
                        str(exc),
                    )
        finally:
            self._busy_command_blocks.discard(block_id)
            self._cmd_wakeup.set()

    async def drain_active_commands(self) -> None:
        """Wait until all currently dispatched command tasks finish."""
        while self._active_cmd_tasks:
            tasks = list(self._active_cmd_tasks)
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _process_pending_commands(self, *, wait: bool = False) -> None:
        pool = self.db.require_pool()
        while not self._stop_event.is_set() and len(self._active_cmd_tasks) < self._max_concurrent_commands:
            busy_blocks = list(self._busy_command_blocks)
            async with pool.acquire() as conn:
                cmd = await conn.fetchrow(
                    """
                    UPDATE core.sync_commands
                    SET status = 'running'
                    WHERE id = (
                        SELECT id FROM core.sync_commands
                        WHERE status = 'pending'
                          AND NOT (block_id = ANY($1::text[]))
                        ORDER BY id ASC
                        FOR UPDATE SKIP LOCKED
                        LIMIT 1
                    )
                    RETURNING id, block_id, action_id, payload
                    """,
                    busy_blocks,
                )
            if cmd is None:
                break

            cmd_id = int(cmd["id"])
            block_id = str(cmd["block_id"])
            action_id = str(cmd["action_id"])
            raw_payload = cmd["payload"]
            payload = json.loads(raw_payload) if isinstance(raw_payload, str) else (raw_payload or {})

            self._busy_command_blocks.add(block_id)
            task = asyncio.create_task(
                self._execute_claimed_command(cmd_id, block_id, action_id, payload),
                name=f"worker-cmd-{cmd_id}-{block_id}",
            )
            self._active_cmd_tasks.add(task)
            task.add_done_callback(self._active_cmd_tasks.discard)

        if wait:
            await self.drain_active_commands()

    async def _command_loop(self) -> None:
        while not self._stop_event.is_set():
            # Clear wakeup BEFORE claiming pending commands so notifications arriving during
            # processing are never lost.
            self._cmd_wakeup.clear()
            try:
                await self._process_pending_commands()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Command processing loop error")
            wait_cmd = asyncio.create_task(self._cmd_wakeup.wait())
            wait_stop = asyncio.create_task(self._stop_event.wait())
            try:
                await asyncio.wait(
                    {wait_cmd, wait_stop},
                    timeout=settings.oss_worker_poll_interval,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for task in (wait_cmd, wait_stop):
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task

    async def _housekeeping_loop(self) -> None:
        interval_seconds = 3600.0
        while not self._stop_event.is_set():
            try:
                await prune_expired_core_records(self.db.require_pool())
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Core housekeeping loop error")
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval_seconds)

    def _write_heartbeat(self) -> None:
        try:
            WORKER_HEARTBEAT_PATH.write_text(f"{time.time():.3f}\n", encoding="ascii")
        except OSError:
            logger.debug("Unable to update worker heartbeat file %s", WORKER_HEARTBEAT_PATH)

    async def _heartbeat_loop(self) -> None:
        while not self._stop_event.is_set():
            if self.db.pool is not None:
                self._write_heartbeat()
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=WORKER_HEARTBEAT_INTERVAL_SECONDS,
                )

    async def run(self) -> None:
        logging.basicConfig(
            level=getattr(logging, settings.oss_log_level.upper(), logging.INFO),
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        )
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
        await self.db.connect()
        self._write_heartbeat()
        heartbeat_task = asyncio.create_task(self._heartbeat_loop(), name="worker-heartbeat")
        tasks: list[asyncio.Task[None]] = [heartbeat_task]
        try:
            self.registry.discover("blocks")
            blocks = self.registry.list_blocks()
            await sync_registered_blocks_db(
                self.db.require_pool(),
                blocks,
                run_startup_hooks=True,
            )
            await migrate_plaintext_secrets_in_db(self.db.require_pool())
            await recover_stale_running_states(self.db.require_pool())

            logger.info("OSS worker started with %d registered block(s)", len(blocks))

            tasks.extend(
                [
                    asyncio.create_task(self._listen_commands(), name="worker-cmd-listen"),
                    asyncio.create_task(self._command_loop(), name="worker-cmd-loop"),
                    asyncio.create_task(self._housekeeping_loop(), name="worker-housekeeping"),
                ]
            )
            for block in blocks:
                if block.collector is not None and not block.collector.is_on_demand_only:
                    tasks.append(
                        asyncio.create_task(self._scheduler_loop(block), name=f"collector-{block.id}")
                    )

            await self._stop_event.wait()
        finally:
            all_tasks = list(tasks) + list(self._active_cmd_tasks)
            for t in all_tasks:
                t.cancel()
            await asyncio.gather(*all_tasks, return_exceptions=True)
            with suppress(OSError):
                WORKER_HEARTBEAT_PATH.unlink(missing_ok=True)
            await self.db.close()
            logger.info("OSS worker stopped cleanly")

    def request_stop(self) -> None:
        self._stop_event.set()


def main() -> None:
    worker = BlockWorker()
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, worker.request_stop)
    try:
        loop.run_until_complete(worker.run())
    finally:
        loop.close()


if __name__ == "__main__":
    main()
