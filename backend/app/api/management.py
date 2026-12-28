from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.auth import Actor, get_current_actor, verify_same_origin
from blocks.management.rtu_toggle_service import (
    RtuToggleHttpError,
    toggle_rtu_terminal_equipment_status,
)

router = APIRouter(prefix="/api/management", tags=["management"])


class RtuStatusToggleRequest(BaseModel):
    target_enabled: bool
    expected_enabled: bool
    confirm_number: str = Field(min_length=1, max_length=32)


@router.post("/rtu-numbers/{equipment_id}/status")
async def toggle_management_rtu_number_status(
    equipment_id: int,
    body: RtuStatusToggleRequest,
    request: Request,
    actor: Actor = Depends(get_current_actor),
) -> dict[str, Any]:
    verify_same_origin(request)
    pool = request.app.state.db.require_pool()
    try:
        return await toggle_rtu_terminal_equipment_status(
            pool,
            equipment_id=equipment_id,
            target_enabled=body.target_enabled,
            expected_enabled=body.expected_enabled,
            confirm_number=body.confirm_number,
            actor_subject=actor.subject,
        )
    except RtuToggleHttpError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
