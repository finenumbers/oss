from __future__ import annotations

import asyncio
import logging
import math
import time
from contextlib import suppress
from typing import Any

from app.core.block_contract import BlockDefinition, CollectorContext
from app.core.registry import BlockRegistry
from app.db import Database

logger = logging.getLogger("oss.live_poller")


async def _close_live_cache(cache: dict[str, Any]) -> None:
    """Close any async-closable resources (e.g. kept-alive SOAP clients) stored in live_cache."""
    items = list(cache.values())
    cache.clear()
    for obj in items:
        aclose = getattr(obj, "aclose", None)
        if callable(aclose):
            with suppress(Exception):
                await aclose()
            continue
        aexit = getattr(obj, "__aexit__", None)
        if callable(aexit):
            with suppress(Exception):
                await aexit(None, None, None)


class LiveBlockPoller:
    """On-demand high-frequency poller active ONLY while >= 1 SSE viewer watches a block."""

    def __init__(self, db: Database, registry: BlockRegistry) -> None:
        self.db = db
        self.registry = registry
        self._viewer_counts: dict[str, int] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._all_tasks: set[asyncio.Task[None]] = set()
        self._stop_events: dict[str, asyncio.Event] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._closed = False

    def viewer_count(self, block_id: str) -> int:
        return self._viewer_counts.get(block_id, 0)

    def is_polling(self, block_id: str) -> bool:
        task = self._tasks.get(block_id)
        return task is not None and not task.done()

    def _lock_for(self, block_id: str) -> asyncio.Lock:
        lock = self._locks.get(block_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[block_id] = lock
        return lock

    def _resolve_on_demand_block(self, block_id: str) -> tuple[BlockDefinition, float] | None:
        block = self.registry.get(block_id)
        if block is None or block.collector is None:
            return None
        interval = block.collector.on_demand_interval_seconds
        if interval is None or not math.isfinite(interval) or interval <= 0:
            return None
        return block, float(interval)

    def on_viewer_joined(self, block_id: str) -> None:
        if self._closed:
            return
        resolved = self._resolve_on_demand_block(block_id)
        if resolved is None:
            return
        block, interval = resolved
        count = self._viewer_counts.get(block_id, 0) + 1
        self._viewer_counts[block_id] = count

        existing = self._tasks.get(block_id)
        if existing is None or existing.done():
            stop_ev = asyncio.Event()
            self._stop_events[block_id] = stop_ev
            task = asyncio.create_task(
                self._poll_loop(block, interval, stop_ev),
                name=f"live-poll-{block_id}",
            )
            self._tasks[block_id] = task
            self._all_tasks.add(task)
            task.add_done_callback(self._all_tasks.discard)
            logger.info(
                "Started on-demand live polling for %r every %.1fs (viewers=%d)",
                block_id,
                interval,
                count,
            )

    def on_viewer_left(self, block_id: str) -> None:
        current = self._viewer_counts.get(block_id, 0)
        if current <= 0:
            return
        remaining = current - 1
        if remaining > 0:
            self._viewer_counts[block_id] = remaining
            return

        self._viewer_counts.pop(block_id, None)
        stop_ev = self._stop_events.pop(block_id, None)
        if stop_ev is not None:
            stop_ev.set()
        task = self._tasks.pop(block_id, None)
        if task is not None and not task.done():
            task.cancel()
        logger.info("Stopped on-demand live polling for %r (0 viewers)", block_id)

    async def stop(self) -> None:
        self._closed = True
        self._viewer_counts.clear()
        for stop_ev in list(self._stop_events.values()):
            stop_ev.set()
        self._stop_events.clear()
        tasks = list(self._all_tasks | set(self._tasks.values()))
        self._tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _poll_loop(
        self,
        block: BlockDefinition,
        interval: float,
        stop_ev: asyncio.Event,
    ) -> None:
        live_cache: dict[str, Any] = {}
        error_backoff = max(interval, 5.0)
        lock = self._lock_for(block.id)
        needs_status_sync = True

        try:
            while not self._closed and not stop_ev.is_set() and self._viewer_counts.get(block.id, 0) > 0:
                started = time.monotonic()
                sleep_seconds = interval
                try:
                    async with lock:
                        if self._closed or stop_ev.is_set() or self._viewer_counts.get(block.id, 0) <= 0:
                            break
                        pool = self.db.require_pool()
                        ctx = CollectorContext(
                            block_id=block.id,
                            schema_name=block.resolved_schema,
                            pool=pool,
                            notify_updated=lambda **kw: self.db.bump_block_version(block.id, **kw),
                            live_cache=live_cache,
                        )
                        assert block.collector is not None
                        row_count = await block.collector.handler(ctx)
                        if ctx.data_changed:
                            await self.db.bump_block_version(
                                block.id,
                                sync_status="ok",
                                row_count_estimate=row_count,
                                last_error=None,
                            )
                            needs_status_sync = False
                        elif needs_status_sync:
                            await self.db.mark_block_sync_unchanged(
                                block.id,
                                row_count_estimate=row_count,
                                notify_status=True,
                            )
                            needs_status_sync = False
                    error_backoff = max(interval, 5.0)
                    elapsed = time.monotonic() - started
                    sleep_seconds = max(0.2, interval - elapsed)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if self._closed or stop_ev.is_set():
                        break
                    logger.warning("On-demand live poll for %r failed: %s", block.id, exc)
                    needs_status_sync = True
                    await _close_live_cache(live_cache)
                    with suppress(Exception):
                        await self.db.set_block_sync_status(
                            block.id,
                            "error",
                            last_error=str(exc),
                        )
                    sleep_seconds = error_backoff
                    error_backoff = min(error_backoff * 2.0, 30.0)

                if self._closed or stop_ev.is_set() or self._viewer_counts.get(block.id, 0) <= 0:
                    break
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop_ev.wait(), timeout=sleep_seconds)
        except asyncio.CancelledError:
            raise
        finally:
            with suppress(BaseException):
                await asyncio.wait_for(_close_live_cache(live_cache), timeout=3.0)
            if self._tasks.get(block.id) is asyncio.current_task():
                self._tasks.pop(block.id, None)
            if self._stop_events.get(block.id) is stop_ev:
                self._stop_events.pop(block.id, None)
