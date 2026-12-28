from __future__ import annotations

import asyncio
import json
import logging
import weakref
from datetime import datetime, timezone
from typing import Any

import asyncpg
import httpx

from app.db import BLOCK_UPDATED_CHANNEL
from blocks.rtu.client import (
    RTU_TERMINAL_EQUIPMENT_TYPE,
    RtuConfigError,
    RtuEquipmentToggleConflictError,
    RtuEquipmentVerificationError,
    RtuReadOnlyViolation,
    RtuSoapFaultError,
    load_rtu_config,
    set_rtu_terminal_equipment_enabled,
)

logger = logging.getLogger("oss.management.rtu_toggle")

MANAGEMENT_RTU_NUMBERS_BLOCK_ID = "management_rtu_numbers"
MANAGEMENT_DESCRIPTION_BLOCK_ID = "management_description"
MANAGEMENT_RTU_ACTIONS_BLOCK_ID = "management_rtu_actions"
RTU_EQUIPMENT_BLOCK_ID = "rtu_equipment"
RTU_REGISTRATIONS_BLOCK_ID = "rtu_registrations"
VARIABLES_MARKING_BLOCK_ID = "variables_marking"

ACTION_ENABLE_LABEL = "Включение"
ACTION_DISABLE_LABEL = "Выключение"
STATUS_ACTIVE_LABEL = "Активно"
STATUS_INACTIVE_LABEL = "Неактивно"
RESULT_OK_LABEL = "Выполнено"
RESULT_ERROR_LABEL = "Ошибка"

_EQUIPMENT_LOCK_KEY = "block_rtu.equipment"
_TOGGLE_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[int, asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)


def _get_equipment_toggle_lock(equipment_id: int) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    bucket = _TOGGLE_LOCKS.get(loop)
    if bucket is None:
        bucket = {}
        _TOGGLE_LOCKS[loop] = bucket
    lock = bucket.get(equipment_id)
    if lock is None:
        lock = asyncio.Lock()
        bucket[equipment_id] = lock
    return lock


def _status_label(enabled: bool | None) -> str | None:
    if enabled is None:
        return None
    return STATUS_ACTIVE_LABEL if enabled else STATUS_INACTIVE_LABEL


class RtuToggleHttpError(RuntimeError):
    """Structured error mapped to a specific HTTP status code by the management API router."""

    def __init__(self, status_code: int, detail: str, *, action_id: int | None = None) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.action_id = action_id


async def _notify_block_state(
    pool: asyncpg.Pool,
    *,
    block_id: str,
    row_count_estimate: int | None = None,
    sync_status: str = "ok",
    last_error: str | None = None,
) -> int:
    now = datetime.now(timezone.utc)
    async with pool.acquire() as conn:
        async with conn.transaction():
            version: int = await conn.fetchval(
                """
                INSERT INTO core.block_state (
                    block_id, data_version, sync_status, last_synced_at, last_error, row_count_estimate, updated_at
                )
                VALUES ($1, 1, $2, $3, $4, COALESCE($5, 0), $3)
                ON CONFLICT (block_id) DO UPDATE SET
                    data_version = core.block_state.data_version + 1,
                    sync_status = $2,
                    last_synced_at = CASE WHEN $2 = 'ok' THEN $3 ELSE core.block_state.last_synced_at END,
                    last_error = $4,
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
                    "last_error": last_error,
                    "ts": now.isoformat(),
                }
            )
            await conn.execute("SELECT pg_notify($1, $2)", BLOCK_UPDATED_CHANNEL, payload)
    return version


async def startup_sync_rtu_actions_state(pool: asyncpg.Pool) -> int | None:
    """Initialize `core.block_state` row count for `management_rtu_actions` on startup."""
    async with pool.acquire() as conn:
        has_table = await conn.fetchval(
            "SELECT to_regclass('block_management.rtu_actions') IS NOT NULL"
        )
        if not has_table:
            return None
        return int(await conn.fetchval("SELECT COUNT(*) FROM block_management.rtu_actions") or 0)


async def record_rtu_action(
    pool: asyncpg.Pool,
    *,
    actor: str,
    action: str,
    full_number: str,
    client: str | None,
    equipment_name: str,
    equipment_id: int,
    status_before: str | None,
    status_after: str | None,
    result: str,
    details: str | None,
) -> int:
    """Append an immutable audit record to `block_management.rtu_actions` and broadcast SSE."""
    async with pool.acquire() as conn:
        action_id: int = await conn.fetchval(
            """
            INSERT INTO block_management.rtu_actions (
                actor,
                action,
                full_number,
                client,
                equipment_name,
                equipment_id,
                status_before,
                status_after,
                result,
                details
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
            RETURNING id
            """,
            actor,
            action,
            full_number,
            client,
            equipment_name,
            equipment_id,
            status_before,
            status_after,
            result,
            details,
        )
        total = int(await conn.fetchval("SELECT COUNT(*) FROM block_management.rtu_actions") or 0)

    await _notify_block_state(
        pool,
        block_id=MANAGEMENT_RTU_ACTIONS_BLOCK_ID,
        row_count_estimate=total,
        sync_status="ok",
        last_error=None,
    )
    return action_id


async def apply_local_equipment_enabled_change(
    pool: asyncpg.Pool,
    *,
    equipment_id: int,
    enabled: bool,
    updated_at_rtu: str | None = None,
) -> dict[str, int]:
    """Immediately sync verified RTU `enabled` state across local equipment, management, registrations, and numbering."""
    next_status = STATUS_ACTIVE_LABEL if enabled else STATUS_INACTIVE_LABEL
    eq_total = 0
    mgmt_total = 0
    desc_total = 0
    has_desc = False
    marking_updated = False
    marking_total = 0
    reg_updated = 0
    reg_total = 0

    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", _EQUIPMENT_LOCK_KEY)
            await conn.execute(
                """
                UPDATE block_rtu.equipment
                SET enabled = $2,
                    updated_at_rtu = COALESCE($3, updated_at_rtu)
                WHERE id = $1
                  AND equipment_type_code = $4
                """,
                equipment_id,
                enabled,
                updated_at_rtu,
                RTU_TERMINAL_EQUIPMENT_TYPE,
            )
            eq_total = int(await conn.fetchval("SELECT COUNT(*) FROM block_rtu.equipment") or 0)

            has_mgmt = await conn.fetchval(
                "SELECT to_regclass('block_management.rtu_numbers') IS NOT NULL"
            )
            if has_mgmt:
                await conn.execute(
                    """
                    UPDATE block_management.rtu_numbers
                    SET status = $2
                    WHERE equipment_id = $1
                    """,
                    equipment_id,
                    next_status,
                )
                mgmt_total = int(
                    await conn.fetchval("SELECT COUNT(*) FROM block_management.rtu_numbers") or 0
                )

            has_desc = bool(
                await conn.fetchval(
                    "SELECT to_regclass('block_management.rtu_descriptions') IS NOT NULL"
                )
            )
            if has_desc:
                await conn.execute(
                    """
                    UPDATE block_management.rtu_descriptions
                    SET status = $2
                    WHERE equipment_id = $1
                    """,
                    equipment_id,
                    next_status,
                )
                desc_total = int(
                    await conn.fetchval("SELECT COUNT(*) FROM block_management.rtu_descriptions")
                    or 0
                )

            has_marking = bool(
                await conn.fetchval(
                    "SELECT to_regclass('block_variables.marking') IS NOT NULL"
                )
            )
            if has_marking:
                m_rows = await conn.fetch(
                    """
                    UPDATE block_variables.marking AS m
                    SET enabled = best.enabled,
                        equipment_id = best.id,
                        client = best.client
                    FROM (
                        SELECT
                            BTRIM(endpoint_number) AS phone_number,
                            id,
                            enabled,
                            NULLIF(BTRIM(description), '') AS client
                        FROM block_rtu.equipment
                        WHERE equipment_type_code = $2
                          AND BTRIM(endpoint_number) = (
                              SELECT BTRIM(endpoint_number)
                              FROM block_rtu.equipment
                              WHERE id = $1
                          )
                        ORDER BY enabled DESC, id ASC
                        LIMIT 1
                    ) AS best
                    WHERE m.phone_number = best.phone_number
                    RETURNING m.phone_number
                    """,
                    equipment_id,
                    RTU_TERMINAL_EQUIPMENT_TYPE,
                )
                if m_rows:
                    marking_updated = True
                    marking_total = int(
                        await conn.fetchval("SELECT COUNT(*) FROM block_variables.marking") or 0
                    )

            has_reg = await conn.fetchval(
                "SELECT to_regclass('block_rtu.registrations') IS NOT NULL"
            )
            if has_reg:
                reg_rows = await conn.fetch(
                    """
                    UPDATE block_rtu.registrations
                    SET enabled = $2
                    WHERE gateway_id = $1
                    RETURNING row_key
                    """,
                    equipment_id,
                    enabled,
                )
                reg_updated = len(reg_rows)
                if reg_updated > 0:
                    reg_total = int(
                        await conn.fetchval("SELECT COUNT(*) FROM block_rtu.registrations") or 0
                    )

    await _notify_block_state(
        pool,
        block_id=RTU_EQUIPMENT_BLOCK_ID,
        row_count_estimate=eq_total,
    )
    await _notify_block_state(
        pool,
        block_id=MANAGEMENT_RTU_NUMBERS_BLOCK_ID,
        row_count_estimate=mgmt_total,
    )
    if has_desc:
        await _notify_block_state(
            pool,
            block_id=MANAGEMENT_DESCRIPTION_BLOCK_ID,
            row_count_estimate=desc_total,
        )
    if marking_updated:
        await _notify_block_state(
            pool,
            block_id=VARIABLES_MARKING_BLOCK_ID,
            row_count_estimate=marking_total,
        )
    if reg_updated > 0:
        await _notify_block_state(
            pool,
            block_id=RTU_REGISTRATIONS_BLOCK_ID,
            row_count_estimate=reg_total,
        )

    try:
        from blocks.numbering.sync_service import refresh_purchased_clients_and_notify

        await refresh_purchased_clients_and_notify(pool)
    except Exception:  # noqa: BLE001
        logger.warning(
            "Post-toggle refresh of purchased_numbers.client failed for equipment_id=%d",
            equipment_id,
            exc_info=True,
        )

    return {
        "equipment_total": eq_total,
        "management_total": mgmt_total,
        "registrations_updated": reg_updated,
    }


async def toggle_rtu_terminal_equipment_status(
    pool: asyncpg.Pool,
    *,
    equipment_id: int,
    target_enabled: bool,
    expected_enabled: bool,
    confirm_number: str,
    actor_subject: str,
    transport: httpx.AsyncBaseTransport | None = None,
    sync_wsdl_transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Validate strict confirmation, toggle `enable` in RTU with control read, sync DB, and log audit history."""
    if equipment_id <= 0:
        raise RtuToggleHttpError(400, "Некорректный идентификатор оборудования РТУ.")

    action_label = ACTION_ENABLE_LABEL if target_enabled else ACTION_DISABLE_LABEL
    lock = _get_equipment_toggle_lock(equipment_id)

    async with lock:
        async with pool.acquire() as conn:
            eq_row = await conn.fetchrow(
                """
                SELECT
                    id,
                    enabled,
                    name,
                    NULLIF(BTRIM(description), '') AS description,
                    equipment_type_code,
                    NULLIF(BTRIM(endpoint_number), '') AS endpoint_number
                FROM block_rtu.equipment
                WHERE id = $1
                """,
                equipment_id,
            )

        if eq_row is None:
            raise RtuToggleHttpError(
                404,
                f"Оборудование РТУ с ID {equipment_id} не найдено в локальной базе.",
            )

        eq_type = int(eq_row["equipment_type_code"])
        if eq_type != RTU_TERMINAL_EQUIPMENT_TYPE:
            raise RtuToggleHttpError(
                403,
                "Переключение статуса разрешено строго для оконечного оборудования (тип 6).",
            )

        full_number = str(eq_row["endpoint_number"] or "").strip()
        if not full_number:
            raise RtuToggleHttpError(
                400,
                f"У оборудования РТУ ID {equipment_id} отсутствует номер оконечного оборудования.",
            )

        # Strict Variant B confirmation: exact string match without normalization.
        if confirm_number != full_number:
            raise RtuToggleHttpError(
                400,
                f"Введённый номер подтверждения не совпадает с номером оборудования ({full_number}).",
            )

        local_enabled = bool(eq_row["enabled"])
        eq_name = str(eq_row["name"])
        client_desc = str(eq_row["description"]) if eq_row["description"] is not None else None

        if local_enabled != expected_enabled:
            current_label = _status_label(local_enabled)
            raise RtuToggleHttpError(
                409,
                f"Статус оборудования {eq_name} ({full_number}) уже изменился на «{current_label}». "
                "Обновите таблицу и повторите при необходимости.",
            )

        if local_enabled == target_enabled:
            current_label = _status_label(local_enabled)
            raise RtuToggleHttpError(
                409,
                f"Оборудование {eq_name} ({full_number}) уже находится в статусе «{current_label}».",
            )

        status_before = _status_label(local_enabled)

        try:
            cfg = await load_rtu_config(pool)
        except RtuConfigError as exc:
            action_id = await record_rtu_action(
                pool,
                actor=actor_subject,
                action=action_label,
                full_number=full_number,
                client=client_desc,
                equipment_name=eq_name,
                equipment_id=equipment_id,
                status_before=status_before,
                status_after=status_before,
                result=RESULT_ERROR_LABEL,
                details=str(exc),
            )
            raise RtuToggleHttpError(400, str(exc), action_id=action_id) from exc

        try:
            toggle_res = await set_rtu_terminal_equipment_enabled(
                cfg,
                equipment_id=equipment_id,
                endpoint_number=full_number,
                target_enabled=target_enabled,
                transport=transport,
                sync_wsdl_transport=sync_wsdl_transport,
            )
        except RtuEquipmentToggleConflictError as exc:
            actual_status = _status_label(exc.actual_enabled) if exc.actual_enabled is not None else status_before
            if exc.code == "already_in_target_state" and exc.actual_enabled is not None:
                await apply_local_equipment_enabled_change(
                    pool,
                    equipment_id=equipment_id,
                    enabled=exc.actual_enabled,
                    updated_at_rtu=exc.actual_updated_at_rtu,
                )
            action_id = await record_rtu_action(
                pool,
                actor=actor_subject,
                action=action_label,
                full_number=full_number,
                client=exc.client_description or client_desc,
                equipment_name=exc.equipment_name or eq_name,
                equipment_id=equipment_id,
                status_before=status_before,
                status_after=actual_status,
                result=RESULT_ERROR_LABEL,
                details=str(exc),
            )
            raise RtuToggleHttpError(409, str(exc), action_id=action_id) from exc
        except RtuEquipmentVerificationError as exc:
            actual_status = _status_label(exc.actual_enabled)
            if exc.actual_enabled is not None:
                await apply_local_equipment_enabled_change(
                    pool,
                    equipment_id=equipment_id,
                    enabled=exc.actual_enabled,
                    updated_at_rtu=exc.actual_updated_at_rtu,
                )
            action_id = await record_rtu_action(
                pool,
                actor=actor_subject,
                action=action_label,
                full_number=full_number,
                client=exc.client_description or client_desc,
                equipment_name=exc.equipment_name or eq_name,
                equipment_id=equipment_id,
                status_before=_status_label(exc.before_enabled),
                status_after=actual_status,
                result=RESULT_ERROR_LABEL,
                details=str(exc),
            )
            raise RtuToggleHttpError(502, str(exc), action_id=action_id) from exc
        except (RtuReadOnlyViolation, RtuSoapFaultError, RtuConfigError) as exc:
            action_id = await record_rtu_action(
                pool,
                actor=actor_subject,
                action=action_label,
                full_number=full_number,
                client=client_desc,
                equipment_name=eq_name,
                equipment_id=equipment_id,
                status_before=status_before,
                status_after=status_before,
                result=RESULT_ERROR_LABEL,
                details=str(exc),
            )
            raise RtuToggleHttpError(502, str(exc), action_id=action_id) from exc
        except httpx.TimeoutException as exc:
            detail = "Таймаут обращения к РТУ МТТ 2.2. Проверьте фактический статус оборудования."
            action_id = await record_rtu_action(
                pool,
                actor=actor_subject,
                action=action_label,
                full_number=full_number,
                client=client_desc,
                equipment_name=eq_name,
                equipment_id=equipment_id,
                status_before=status_before,
                status_after=None,
                result=RESULT_ERROR_LABEL,
                details=detail,
            )
            raise RtuToggleHttpError(504, detail, action_id=action_id) from exc
        except Exception as exc:  # noqa: BLE001
            logger.exception("Unexpected error toggling RTU equipment_id=%d", equipment_id)
            detail = f"Ошибка взаимодействия с РТУ МТТ 2.2: {exc}"
            action_id = await record_rtu_action(
                pool,
                actor=actor_subject,
                action=action_label,
                full_number=full_number,
                client=client_desc,
                equipment_name=eq_name,
                equipment_id=equipment_id,
                status_before=status_before,
                status_after=None,
                result=RESULT_ERROR_LABEL,
                details=detail,
            )
            raise RtuToggleHttpError(502, detail, action_id=action_id) from exc

        await apply_local_equipment_enabled_change(
            pool,
            equipment_id=equipment_id,
            enabled=toggle_res.after_enabled,
            updated_at_rtu=toggle_res.updated_at_rtu,
        )

        status_after = _status_label(toggle_res.after_enabled) or ""
        details = (
            f"Флаг активности изменён в РТУ (updateRowset: {toggle_res.affected_rows}) "
            f"и подтверждён контрольным запросом ({status_after})."
        )
        action_id = await record_rtu_action(
            pool,
            actor=actor_subject,
            action=action_label,
            full_number=toggle_res.endpoint_number,
            client=toggle_res.client_description or client_desc,
            equipment_name=toggle_res.equipment_name or eq_name,
            equipment_id=equipment_id,
            status_before=_status_label(toggle_res.before_enabled),
            status_after=status_after,
            result=RESULT_OK_LABEL,
            details=details,
        )

        logger.info(
            "Toggled RTU terminal equipment_id=%d (%s) %s -> %s by actor=%s (verified=True, action_id=%d)",
            equipment_id,
            toggle_res.endpoint_number,
            status_before,
            status_after,
            actor_subject,
            action_id,
        )

        return {
            "status": "ok",
            "action_id": action_id,
            "equipment_id": equipment_id,
            "equipment_name": toggle_res.equipment_name or eq_name,
            "full_number": toggle_res.endpoint_number,
            "enabled": toggle_res.after_enabled,
            "status_before": _status_label(toggle_res.before_enabled),
            "status_after": status_after,
            "verified": toggle_res.verified,
            "details": details,
        }
