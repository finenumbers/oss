from __future__ import annotations

import asyncio
import json
from typing import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.auth import Actor, get_current_actor
from app.config import settings
from app.events import TooManySubscribersError

router = APIRouter(prefix="/api/blocks", tags=["events"])


async def _is_session_still_valid(request: Request, token_hash: str) -> bool:
    """Verify on SSE keepalive that the session has not been revoked or expired."""
    db = getattr(request.app.state, "db", None)
    if db is None or db.pool is None:
        return False
    try:
        async with db.pool.acquire() as conn:
            exists = await conn.fetchval(
                """
                SELECT 1
                FROM core.auth_sessions
                WHERE token_hash = $1 AND expires_at > NOW()
                """,
                token_hash,
            )
            return exists is not None
    except Exception:
        # Preserve stream during transient DB blips; next keepalive will re-check.
        return True


def _build_sse_response(
    request: Request,
    block_id: str | None,
    *,
    actor: Actor | None = None,
) -> StreamingResponse:
    hub = request.app.state.event_hub
    live_poller = getattr(request.app.state, "live_poller", None)
    heartbeat_timeout = float(settings.oss_sse_heartbeat_seconds)
    if block_id is not None:
        block = request.app.state.registry.get(block_id)
        if block is not None and block.collector is not None and block.collector.on_demand_interval_seconds:
            heartbeat_timeout = min(
                heartbeat_timeout,
                max(float(block.collector.on_demand_interval_seconds) * 2.0, 5.0),
            )

    # Pre-check subscriber cap so HTTP 503 is returned cleanly before streaming starts.
    if hub.total_subscribers >= hub.max_subscribers:
        raise HTTPException(
            status_code=503,
            detail="Слишком много активных подключений к потоку обновлений.",
            headers={"Retry-After": "5"},
        )

    session_token_hash = actor.session_token_hash if actor is not None else None

    async def event_generator() -> AsyncIterator[str]:
        queue = None
        viewer_joined = False
        try:
            try:
                queue = hub.subscribe(block_id)
            except TooManySubscribersError:
                return
            if block_id is not None and live_poller is not None:
                live_poller.on_viewer_joined(block_id)
                viewer_joined = True

            connected_payload = {"block_id": block_id} if block_id is not None else {"scope": "all"}
            yield f"event: connected\ndata: {json.dumps(connected_payload)}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(
                        queue.get(),
                        timeout=heartbeat_timeout,
                    )
                    if event is None:
                        break
                    yield f"event: block_updated\ndata: {json.dumps(event)}\n\n"
                except asyncio.TimeoutError:
                    if session_token_hash is not None:
                        if not await _is_session_still_valid(request, session_token_hash):
                            yield "event: session_expired\ndata: {}\n\n"
                            break
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            raise
        finally:
            if queue is not None:
                hub.unsubscribe(queue, block_id)
            if viewer_joined and block_id is not None and live_poller is not None:
                live_poller.on_viewer_left(block_id)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/events")
async def stream_all_block_events(
    request: Request,
    actor: Actor = Depends(get_current_actor),
) -> StreamingResponse:
    """Stream real-time status/update notifications across all registered blocks."""
    return _build_sse_response(request, None, actor=actor)


@router.get("/{block_id}/events")
async def stream_block_events(
    block_id: str,
    request: Request,
    actor: Actor = Depends(get_current_actor),
) -> StreamingResponse:
    reg = request.app.state.registry
    if reg.get(block_id) is None:
        raise HTTPException(status_code=404, detail=f"Block '{block_id}' not found")
    return _build_sse_response(request, block_id, actor=actor)
