from __future__ import annotations

import asyncio

import pytest

from app.events import BlockEventHub, TooManySubscribersError
from tests.conftest import TEST_BLOCK_ID


@pytest.mark.asyncio
async def test_pg_notify_reaches_event_hub_subscribers_with_last_error(oss_client) -> None:
    _client, app = oss_client
    hub = app.state.event_hub
    db = app.state.db

    queue = hub.subscribe(TEST_BLOCK_ID)
    all_queue = hub.subscribe(None)
    try:
        new_version = await db.bump_block_version(
            TEST_BLOCK_ID,
            sync_status="ok",
            row_count_estimate=255,
        )
        event = await asyncio.wait_for(queue.get(), timeout=3.0)
        all_event = await asyncio.wait_for(all_queue.get(), timeout=3.0)
        assert event is not None and all_event is not None
        assert event["block_id"] == TEST_BLOCK_ID
        assert event["version"] == new_version
        assert event["sync_status"] == "ok"
        assert event["last_error"] is None
        assert all_event["block_id"] == TEST_BLOCK_ID

        await db.set_block_sync_status(TEST_BLOCK_ID, "error", last_error="RTU timeout")
        err_event = await asyncio.wait_for(queue.get(), timeout=3.0)
        err_all = await asyncio.wait_for(all_queue.get(), timeout=3.0)
        assert err_event is not None and err_all is not None
        assert err_event["sync_status"] == "error"
        assert err_event["last_error"] == "RTU timeout"
        assert err_all["last_error"] == "RTU timeout"
    finally:
        hub.unsubscribe(queue, TEST_BLOCK_ID)
        hub.unsubscribe(all_queue, None)


@pytest.mark.asyncio
async def test_event_hub_max_subscribers_resync_and_shutdown_sentinel(oss_client) -> None:
    client, app = oss_client
    hub = app.state.event_hub

    # Test resync broadcast to both per-block and all-block subscribers
    q_blk = hub.subscribe(TEST_BLOCK_ID)
    q_all = hub.subscribe(None)
    try:
        hub._broadcast_resync()
        ev_blk = await asyncio.wait_for(q_blk.get(), timeout=1.0)
        ev_all = await asyncio.wait_for(q_all.get(), timeout=1.0)
        assert ev_blk is not None and ev_blk["resync"] is True and ev_blk["block_id"] == TEST_BLOCK_ID
        assert ev_all is not None and ev_all["resync"] is True
    finally:
        hub.unsubscribe(q_blk, TEST_BLOCK_ID)
        hub.unsubscribe(q_all, None)

    # Test HTTP 503 when max_subscribers cap is hit
    orig_max = hub.max_subscribers
    hub.max_subscribers = 1
    q_hold = hub.subscribe(TEST_BLOCK_ID)
    try:
        with pytest.raises(TooManySubscribersError):
            hub.subscribe(TEST_BLOCK_ID)

        resp_block = await client.get(f"/api/blocks/{TEST_BLOCK_ID}/events")
        assert resp_block.status_code == 503
        assert resp_block.headers.get("Retry-After") == "5"

        resp_all = await client.get("/api/blocks/events")
        assert resp_all.status_code == 503
        assert resp_all.headers.get("Retry-After") == "5"
    finally:
        hub.unsubscribe(q_hold, TEST_BLOCK_ID)
        hub.max_subscribers = orig_max

    # Test isolated hub shutdown sends None sentinel to wake active SSE generators immediately
    local_hub = BlockEventHub("postgresql://unused", max_subscribers=5)
    q1 = local_hub.subscribe("blk_a")
    q2 = local_hub.subscribe(None)
    await local_hub.stop()
    assert await asyncio.wait_for(q1.get(), timeout=1.0) is None
    assert await asyncio.wait_for(q2.get(), timeout=1.0) is None
