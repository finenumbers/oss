from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.auth import Actor, get_current_actor, verify_same_origin
from app.core.block_contract import invoke_connection_test_handler
from app.core.settings_store import (
    SettingsValidationError,
    get_group_settings_public,
    resolve_effective_settings,
    save_group_settings,
)

logger = logging.getLogger("oss.api.settings")

router = APIRouter(prefix="/api/block-groups", tags=["block-settings"])

CONNECTION_TEST_TIMEOUT_SECONDS = 25.0


class SaveGroupSettingsRequest(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)
    clear_keys: list[str] = Field(default_factory=list)


class TestConnectionRequest(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)
    clear_keys: list[str] = Field(default_factory=list)


@router.get("/{group_id}/settings")
async def get_block_group_settings(
    group_id: str,
    request: Request,
    _actor: Actor = Depends(get_current_actor),
) -> dict[str, Any]:
    reg = request.app.state.registry
    spec = reg.get_group_settings(group_id)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Block group '{group_id}' not found")
    pool = request.app.state.db.require_pool()
    return await get_group_settings_public(
        pool,
        spec,
        group_blocks=reg.get_group_blocks(group_id),
    )


@router.put("/{group_id}/settings")
async def update_block_group_settings(
    group_id: str,
    body: SaveGroupSettingsRequest,
    request: Request,
    _actor: Actor = Depends(get_current_actor),
) -> dict[str, Any]:
    verify_same_origin(request)
    reg = request.app.state.registry
    spec = reg.get_group_settings(group_id)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Block group '{group_id}' not found")
    pool = request.app.state.db.require_pool()
    try:
        return await save_group_settings(
            pool,
            spec,
            body.values,
            body.clear_keys,
            group_blocks=reg.get_group_blocks(group_id),
        )
    except SettingsValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{group_id}/settings/test-connection/{test_id}")
async def test_block_group_connection(
    group_id: str,
    test_id: str,
    body: TestConnectionRequest,
    request: Request,
    _actor: Actor = Depends(get_current_actor),
) -> dict[str, Any]:
    """Run a strictly read-only connectivity & auth check without modifying DB settings or remote data."""
    verify_same_origin(request)
    reg = request.app.state.registry
    spec = reg.get_group_settings(group_id)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Block group '{group_id}' not found")

    conn_test = spec.connection_test_map().get(test_id)
    if conn_test is None:
        raise HTTPException(
            status_code=404,
            detail=f"Connection test '{test_id}' not found for block group '{group_id}'",
        )

    pool = request.app.state.db.require_pool()
    try:
        effective = await resolve_effective_settings(
            pool,
            spec,
            values=body.values,
            clear_keys=body.clear_keys,
        )
    except SettingsValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    started = time.perf_counter()
    try:
        result = await asyncio.wait_for(
            invoke_connection_test_handler(conn_test.handler, effective, pool),
            timeout=CONNECTION_TEST_TIMEOUT_SECONDS,
        )
        duration_ms = round((time.perf_counter() - started) * 1000)
        return {
            "test_id": conn_test.id,
            "section": conn_test.section,
            "ok": bool(result.ok),
            "message": result.message,
            "duration_ms": duration_ms,
            "details": result.details,
        }
    except asyncio.TimeoutError:
        duration_ms = round((time.perf_counter() - started) * 1000)
        return {
            "test_id": conn_test.id,
            "section": conn_test.section,
            "ok": False,
            "message": f"Превышено время ожидания ответа ({int(CONNECTION_TEST_TIMEOUT_SECONDS)} с).",
            "duration_ms": duration_ms,
            "details": {},
        }
    except Exception as exc:  # noqa: BLE001
        duration_ms = round((time.perf_counter() - started) * 1000)
        logger.warning(
            "Connection test %s.%s failed with unexpected error: %s",
            group_id,
            test_id,
            type(exc).__name__,
        )
        return {
            "test_id": conn_test.id,
            "section": conn_test.section,
            "ok": False,
            "message": "Внутренняя ошибка при проверке подключения (подробности записаны в журнал сервера).",
            "duration_ms": duration_ms,
            "details": {},
        }
