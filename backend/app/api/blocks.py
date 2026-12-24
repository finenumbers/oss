from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.auth import Actor, get_current_actor, verify_same_origin
from app.core.block_contract import CollectorContext, invoke_toolbar_options_loader
from app.core.query_engine import _serialize_value

router = APIRouter(prefix="/api/blocks", tags=["blocks"])


class ActionExecuteRequest(BaseModel):
    payload: dict[str, Any] = Field(default_factory=dict)


async def _fetch_block_states(request: Request) -> dict[str, dict[str, Any]]:
    pool = request.app.state.db.require_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT block_id, data_version, sync_status, last_synced_at, last_error, row_count_estimate
            FROM core.block_state
            """
        )
    return {
        row["block_id"]: {
            "data_version": row["data_version"],
            "sync_status": row["sync_status"],
            "last_synced_at": _serialize_value(row["last_synced_at"]),
            "last_error": row["last_error"],
            "row_count_estimate": row["row_count_estimate"],
        }
        for row in rows
    }


async def _fetch_block_state(request: Request, block_id: str) -> dict[str, Any] | None:
    pool = request.app.state.db.require_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT block_id, data_version, sync_status, last_synced_at, last_error, row_count_estimate
            FROM core.block_state
            WHERE block_id = $1
            """,
            block_id,
        )
    if row is None:
        return None
    return {
        "data_version": row["data_version"],
        "sync_status": row["sync_status"],
        "last_synced_at": _serialize_value(row["last_synced_at"]),
        "last_error": row["last_error"],
        "row_count_estimate": row["row_count_estimate"],
    }


@router.get("")
async def list_blocks(
    request: Request,
    _actor: Actor = Depends(get_current_actor),
) -> dict[str, Any]:
    verify_same_origin(request)
    reg = request.app.state.registry
    states = await _fetch_block_states(request)
    blocks = [b.to_summary(states.get(b.id)) for b in reg.list_blocks()]
    groups = reg.list_groups()
    return {"blocks": blocks, "groups": groups}


@router.get("/{block_id}/meta")
async def get_block_meta(
    block_id: str,
    request: Request,
    view: str | None = None,
    _actor: Actor = Depends(get_current_actor),
) -> dict[str, Any]:
    verify_same_origin(request)
    reg = request.app.state.registry
    block = reg.get(block_id)
    if block is None:
        raise HTTPException(status_code=404, detail=f"Block '{block_id}' not found")
    state = await _fetch_block_state(request, block.id)
    pool = request.app.state.db.require_pool()
    try:
        effective, selected = await block.resolve_effective(pool, view_id=view)
        toolbar_options = await invoke_toolbar_options_loader(
            effective.toolbar_options_loader,
            pool,
            effective,
            None,
        )
        return block.to_meta(
            state,
            view_id=view,
            resolved=(effective, selected),
            toolbar_options=toolbar_options,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{block_id}/actions/{action_id}")
async def execute_block_action(
    block_id: str,
    action_id: str,
    body: ActionExecuteRequest,
    request: Request,
    _actor: Actor = Depends(get_current_actor),
) -> dict[str, Any]:
    verify_same_origin(request)
    reg = request.app.state.registry
    block = reg.get(block_id)
    if block is None:
        raise HTTPException(status_code=404, detail=f"Block '{block_id}' not found")

    known_actions = {a.id: a for a in block.actions}
    if action_id not in known_actions:
        raise HTTPException(status_code=404, detail=f"Action '{action_id}' not found in block '{block_id}'")

    db = request.app.state.db
    action_spec = known_actions[action_id]
    handler = block.action_handlers.get(action_id)
    if handler is not None and not action_spec.run_in_worker:
        ctx = CollectorContext(
            block_id=block.id,
            schema_name=block.resolved_schema,
            pool=db.require_pool(),
            notify_updated=lambda **kw: db.bump_block_version(block.id, **kw),
        )
        result = await handler(body.payload, ctx)
        return {"status": "ok", "mode": "direct", "result": result}

    # Enqueue asynchronous command for isolated worker process
    deduplicate = (
        action_id
        in (
            "sync_now",
            "recalculate",
            "sync_all",
            "sync_free",
            "sync_purchased",
            "clear_disabled_providers",
        )
        or action_id.startswith("sync_provider_")
    )
    cmd_id, deduplicated = await db.enqueue_worker_command_ex(
        block.id,
        action_id,
        body.payload,
        deduplicate=deduplicate,
    )
    return {
        "status": "queued",
        "mode": "worker",
        "command_id": cmd_id,
        "deduplicated": deduplicated,
    }
