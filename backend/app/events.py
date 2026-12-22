from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any

import asyncpg

from app.config import settings
from app.db import BLOCK_UPDATED_CHANNEL

logger = logging.getLogger(__name__)


class TooManySubscribersError(RuntimeError):
    """Raised when the maximum number of concurrent SSE subscribers is reached."""


class BlockEventHub:
    """Single PostgreSQL LISTEN connection fanning out block update events to SSE subscribers."""

    def __init__(
        self,
        dsn: str,
        *,
        connect_timeout: float = 10.0,
        heartbeat_interval: float = 5.0,
        heartbeat_timeout: float = 5.0,
        max_subscribers: int | None = None,
    ) -> None:
        self.dsn = dsn
        self.connect_timeout = float(connect_timeout)
        self.heartbeat_interval = float(heartbeat_interval)
        self.heartbeat_timeout = float(heartbeat_timeout)
        self.max_subscribers = (
            max(1, int(max_subscribers))
            if max_subscribers is not None
            else max(1, int(settings.oss_sse_max_connections))
        )
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any] | None]]] = defaultdict(set)
        self._all_subscribers: set[asyncio.Queue[dict[str, Any] | None]] = set()
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._ready_event = asyncio.Event()
        self._closed = False

    @property
    def total_subscribers(self) -> int:
        return len(self._all_subscribers) + sum(len(qs) for qs in self._subscribers.values())

    async def start(self) -> None:
        if self._task is not None:
            return
        self._closed = False
        self._stop_event.clear()
        self._ready_event.clear()
        self._task = asyncio.create_task(self._listen_loop(), name="pg-listen-hub")
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._ready_event.wait(), timeout=5.0)

    async def stop(self) -> None:
        self._closed = True
        self._stop_event.set()
        self._broadcast_shutdown()
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    def subscribe(self, block_id: str | None = None) -> asyncio.Queue[dict[str, Any] | None]:
        if self.total_subscribers >= self.max_subscribers:
            raise TooManySubscribersError(
                f"Maximum SSE subscribers limit reached ({self.max_subscribers})"
            )
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=32)
        if block_id is None:
            self._all_subscribers.add(queue)
        else:
            self._subscribers[block_id].add(queue)
        if self._closed:
            self._enqueue(queue, None)
        return queue

    def unsubscribe(
        self,
        queue: asyncio.Queue[dict[str, Any] | None],
        block_id: str | None = None,
    ) -> None:
        if block_id is None:
            self._all_subscribers.discard(queue)
        else:
            subs = self._subscribers.get(block_id)
            if subs:
                subs.discard(queue)
                if not subs:
                    del self._subscribers[block_id]

    def _enqueue(
        self,
        queue: asyncio.Queue[dict[str, Any] | None],
        event: dict[str, Any] | None,
    ) -> None:
        if queue.full():
            with suppress(asyncio.QueueEmpty):
                queue.get_nowait()
        with suppress(asyncio.QueueFull):
            queue.put_nowait(event)

    def _broadcast_shutdown(self) -> None:
        for subs in list(self._subscribers.values()):
            for q in list(subs):
                self._enqueue(q, None)
        for q in list(self._all_subscribers):
            self._enqueue(q, None)

    def _broadcast_resync(self) -> None:
        ts = datetime.now(timezone.utc).isoformat()
        for blk_id, subs in list(self._subscribers.items()):
            payload = {"block_id": blk_id, "resync": True, "ts": ts}
            for q in list(subs):
                self._enqueue(q, payload)
        all_payload = {"resync": True, "ts": ts}
        for q in list(self._all_subscribers):
            self._enqueue(q, all_payload)

    def _on_notify(
        self,
        _conn: asyncpg.Connection,
        _pid: int,
        _channel: str,
        payload: str,
    ) -> None:
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            logger.warning("Ignoring non-JSON LISTEN payload: %r", payload)
            return

        block_id = data.get("block_id")
        if data.get("resync") is True and not block_id:
            self._broadcast_resync()
            return
        if block_id:
            for q in list(self._subscribers.get(block_id, ())):
                self._enqueue(q, data)
        for q in list(self._all_subscribers):
            self._enqueue(q, data)

    async def _listen_loop(self) -> None:
        backoff = 0.5
        ever_connected = False
        had_disconnect = False
        while not self._stop_event.is_set():
            conn: asyncpg.Connection | None = None
            try:
                conn = await asyncpg.connect(
                    dsn=self.dsn,
                    timeout=self.connect_timeout,
                    command_timeout=self.heartbeat_timeout,
                )
                await conn.add_listener(BLOCK_UPDATED_CHANNEL, self._on_notify)
                backoff = 0.5
                self._ready_event.set()
                logger.info("LISTEN active on channel %s", BLOCK_UPDATED_CHANNEL)

                if had_disconnect:
                    logger.info("LISTEN reconnected; broadcasting resync to active SSE subscribers")
                    self._broadcast_resync()
                ever_connected = True
                had_disconnect = False

                while not self._stop_event.is_set():
                    try:
                        await asyncio.wait_for(
                            self._stop_event.wait(),
                            timeout=self.heartbeat_interval,
                        )
                        break
                    except asyncio.TimeoutError:
                        pass
                    if conn.is_closed():
                        raise ConnectionError("PostgreSQL LISTEN connection closed")
                    await asyncio.wait_for(
                        conn.fetchval("SELECT 1"),
                        timeout=self.heartbeat_timeout,
                    )
            except asyncio.CancelledError:
                break
            except Exception:
                had_disconnect = True
                logger.exception("PostgreSQL LISTEN loop error; reconnecting in %.1fs", backoff)
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                backoff = min(backoff * 2.0, 10.0)
            finally:
                if conn is not None and not conn.is_closed():
                    with suppress(Exception):
                        await conn.remove_listener(BLOCK_UPDATED_CHANNEL, self._on_notify)
                    with suppress(Exception):
                        await conn.close()
