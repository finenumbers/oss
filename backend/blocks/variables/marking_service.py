from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

import asyncpg

from app.core.block_contract import BlockDefinition, CollectorContext
from app.core.xlsx_import import XlsxImportError, clean_xlsx_text, parse_xlsx_table
from app.db import BLOCK_UPDATED_CHANNEL

logger = logging.getLogger("oss.variables.marking")

_MARKING_LOCK_KEY = "block_variables.marking"
_RTU_DESCRIPTIONS_LOCK_KEY = "block_management.rtu_descriptions"
_RU_11_RE = re.compile(r"^7\d{10}$")

# Поставщик управляется строго из раздела «Управление → Описание» и не загружается через XLSX Маркировки.
_EDITABLE_HEADER_TO_COL: dict[str, str] = {
    "Маркировка МТС": "marking_mts",
    "Маркировка Мегафон": "marking_megafon",
    "Маркировка Билайн": "marking_beeline",
    "Маркировка Т2": "marking_t2",
    "МАВ МТС": "mav_mts",
    "МАВ Мегафон": "mav_megafon",
    "МАВ Билайн": "mav_beeline",
    "МАВ Т2": "mav_t2",
}


async def _compute_missing_mintsifry_flags(
    conn: asyncpg.Connection,
    phones: list[str],
) -> list[bool]:
    """Return per-phone boolean flags: True when Mintsifry directory is non-empty and operator is missing."""
    if not phones:
        return []
    has_nr = bool(
        await conn.fetchval(
            "SELECT to_regclass('block_directories.numbering_resource') IS NOT NULL"
        )
    )
    if not has_nr:
        return [False] * len(phones)

    mintsifry_has_rows = bool(
        await conn.fetchval(
            """
            SELECT EXISTS(
                SELECT 1
                FROM block_directories.numbering_resource
                WHERE NULLIF(BTRIM(operator), '') IS NOT NULL
                LIMIT 1
            )
            """
        )
    )
    if not mintsifry_has_rows:
        return [False] * len(phones)

    unique_n10 = sorted({p[1:] for p in phones if _RU_11_RE.match(p)})
    covered_n10: set[str] = set()
    if unique_n10:
        rows = await conn.fetch(
            """
            SELECT u.n10
            FROM unnest($1::text[]) AS u(n10)
            WHERE EXISTS (
                SELECT 1
                FROM block_directories.numbering_resource AS nr
                WHERE nr.code = left(u.n10, 3)
                  AND nr.full_from <= u.n10::bigint
                  AND nr.full_to >= u.n10::bigint
                  AND NULLIF(BTRIM(nr.operator), '') IS NOT NULL
            )
            """,
            unique_n10,
        )
        covered_n10 = {str(r["n10"]) for r in rows}

    return [not (_RU_11_RE.match(p) and p[1:] in covered_n10) for p in phones]


async def sync_marking_from_rtu(
    pool: asyncpg.Pool,
    *,
    force_prune_on_empty: bool = False,
) -> dict[str, int]:
    """Synchronize `block_variables.marking` with all RTU terminal equipment (`equipment_type_code = 6`).

    - Loads ALL terminal equipment from `block_rtu.equipment`, including disabled (`enabled = FALSE`).
    - Upserts `phone_number`, `equipment_id`, `enabled`, `client` (`description`), `missing_mintsifry`,
      and syncs `supplier` from `block_management.rtu_description_manual` (after one-time backfill
      of pre-existing non-empty `marking.supplier` rows).
    - Preserves user-filled `marking_*` and `mav_*` values.
    - Deletes rows whose `phone_number` no longer exists in RTU terminal equipment.
    """
    async with pool.acquire() as conn:
        async with conn.transaction():
            # Canonical lock order: rtu_descriptions -> marking
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1))",
                _RTU_DESCRIPTIONS_LOCK_KEY,
            )
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", _MARKING_LOCK_KEY)

            has_rtu_eq = await conn.fetchval("SELECT to_regclass('block_rtu.equipment') IS NOT NULL")
            if not has_rtu_eq:
                current_total = int(await conn.fetchval("SELECT COUNT(*) FROM block_variables.marking") or 0)
                return {"total": current_total, "upserted": 0, "deleted": 0}

            rtu_rows = await conn.fetch(
                """
                SELECT DISTINCT ON (BTRIM(endpoint_number))
                    BTRIM(endpoint_number) AS phone_number,
                    id AS equipment_id,
                    enabled,
                    NULLIF(BTRIM(description), '') AS client
                FROM block_rtu.equipment
                WHERE equipment_type_code = 6
                  AND endpoint_number IS NOT NULL
                  AND BTRIM(endpoint_number) <> ''
                ORDER BY BTRIM(endpoint_number) ASC, enabled DESC, id ASC
                """
            )

            # Avoid wiping marking on startup before RTU equipment has ever been synced
            if not rtu_rows and not force_prune_on_empty:
                rtu_synced = await conn.fetchval(
                    "SELECT last_synced_at IS NOT NULL FROM core.block_state WHERE block_id = 'rtu_equipment'"
                )
                if not rtu_synced:
                    current_total = int(await conn.fetchval("SELECT COUNT(*) FROM block_variables.marking") or 0)
                    return {"total": current_total, "upserted": 0, "deleted": 0}

            if not rtu_rows:
                del_tag = await conn.execute("DELETE FROM block_variables.marking")
                deleted = _parse_cmd_count(del_tag)
                return {"total": 0, "upserted": 0, "deleted": deleted}

            phones = [str(r["phone_number"]) for r in rtu_rows]
            eq_ids = [int(r["equipment_id"]) for r in rtu_rows]
            enabled_flags = [bool(r["enabled"]) for r in rtu_rows]
            clients = [r["client"] for r in rtu_rows]
            missing_flags = await _compute_missing_mintsifry_flags(conn, phones)

            has_desc_manual = bool(
                await conn.fetchval(
                    "SELECT to_regclass('block_management.rtu_description_manual') IS NOT NULL"
                )
            )
            if has_desc_manual:
                # Preserve any pre-existing prod suppliers from marking into rtu_description_manual once
                await conn.execute(
                    """
                    INSERT INTO block_management.rtu_description_manual (full_number, supplier, updated_at)
                    SELECT m.phone_number, NULLIF(BTRIM(m.supplier), ''), NOW()
                    FROM block_variables.marking AS m
                    WHERE NULLIF(BTRIM(m.supplier), '') IS NOT NULL
                      AND NOT EXISTS (
                          SELECT 1
                          FROM block_management.rtu_description_manual AS d
                          WHERE d.full_number = m.phone_number
                      )
                    ON CONFLICT (full_number) DO NOTHING
                    """
                )
                await conn.execute(
                    """
                    INSERT INTO block_variables.marking (
                        phone_number, equipment_id, enabled, client, supplier, missing_mintsifry
                    )
                    SELECT
                        u.phone_number,
                        u.equipment_id,
                        u.enabled,
                        u.client,
                        d.supplier,
                        u.missing_mintsifry
                    FROM unnest($1::text[], $2::integer[], $3::boolean[], $4::text[], $5::boolean[])
                        AS u(phone_number, equipment_id, enabled, client, missing_mintsifry)
                    LEFT JOIN block_management.rtu_description_manual AS d
                        ON d.full_number = u.phone_number
                    ON CONFLICT (phone_number) DO UPDATE
                    SET equipment_id = EXCLUDED.equipment_id,
                        enabled = EXCLUDED.enabled,
                        client = EXCLUDED.client,
                        supplier = EXCLUDED.supplier,
                        missing_mintsifry = EXCLUDED.missing_mintsifry
                    """,
                    phones,
                    eq_ids,
                    enabled_flags,
                    clients,
                    missing_flags,
                )
            else:
                await conn.execute(
                    """
                    INSERT INTO block_variables.marking (
                        phone_number, equipment_id, enabled, client, missing_mintsifry
                    )
                    SELECT
                        u.phone_number,
                        u.equipment_id,
                        u.enabled,
                        u.client,
                        u.missing_mintsifry
                    FROM unnest($1::text[], $2::integer[], $3::boolean[], $4::text[], $5::boolean[])
                        AS u(phone_number, equipment_id, enabled, client, missing_mintsifry)
                    ON CONFLICT (phone_number) DO UPDATE
                    SET equipment_id = EXCLUDED.equipment_id,
                        enabled = EXCLUDED.enabled,
                        client = EXCLUDED.client,
                        missing_mintsifry = EXCLUDED.missing_mintsifry
                    """,
                    phones,
                    eq_ids,
                    enabled_flags,
                    clients,
                    missing_flags,
                )

            del_tag = await conn.execute(
                """
                DELETE FROM block_variables.marking
                WHERE NOT (phone_number = ANY($1::text[]))
                """,
                phones,
            )
            deleted = _parse_cmd_count(del_tag)
            total = int(await conn.fetchval("SELECT COUNT(*) FROM block_variables.marking") or 0)

    logger.info(
        "Synced block_variables.marking from RTU: total=%d, upserted=%d, deleted=%d",
        total,
        len(rtu_rows),
        deleted,
    )
    return {"total": total, "upserted": len(rtu_rows), "deleted": deleted}


async def startup_sync_marking(pool: asyncpg.Pool) -> int | None:
    stats = await sync_marking_from_rtu(pool, force_prune_on_empty=False)
    return stats["total"]


async def sync_marking_and_notify(pool: asyncpg.Pool) -> dict[str, int] | None:
    """Sync `block_variables.marking` after RTU equipment or Mintsifry refresh and broadcast SSE update."""
    async with pool.acquire() as conn:
        has_table = await conn.fetchval("SELECT to_regclass('block_variables.marking') IS NOT NULL")
        if not has_table:
            return None

    stats = await sync_marking_from_rtu(pool, force_prune_on_empty=True)
    now = datetime.now(timezone.utc)
    async with pool.acquire() as conn:
        async with conn.transaction():
            version: int = await conn.fetchval(
                """
                INSERT INTO core.block_state (
                    block_id, data_version, sync_status, last_synced_at, last_error, row_count_estimate, updated_at
                )
                VALUES ('variables_marking', 1, 'ok', $1, NULL, $2, $1)
                ON CONFLICT (block_id) DO UPDATE SET
                    data_version = core.block_state.data_version + 1,
                    sync_status = 'ok',
                    last_synced_at = $1,
                    last_error = NULL,
                    row_count_estimate = $2,
                    updated_at = $1
                RETURNING data_version
                """,
                now,
                stats["total"],
            )
            payload = json.dumps(
                {
                    "block_id": "variables_marking",
                    "version": version,
                    "sync_status": "ok",
                    "last_error": None,
                    "ts": now.isoformat(),
                }
            )
            await conn.execute("SELECT pg_notify($1, $2)", BLOCK_UPDATED_CHANNEL, payload)
    return stats


async def handle_sync_marking_action(
    _payload: dict[str, Any],
    ctx: CollectorContext,
) -> dict[str, Any]:
    stats = await sync_marking_from_rtu(ctx.pool, force_prune_on_empty=True)
    await ctx.notify_updated(
        sync_status="ok",
        row_count_estimate=stats["total"],
        last_error=None,
    )
    return stats


async def import_marking_xlsx(
    pool: asyncpg.Pool,
    _block: BlockDefinition,
    raw_bytes: bytes,
    _mode: str,
) -> dict[str, Any]:
    """Import editable columns (Маркировка *, МАВ *) from XLSX matched by Номер.

    `Поставщик` is sourced strictly from «Управление → Описание» and ignored here if present.
    """
    parsed_rows = await asyncio.to_thread(
        parse_xlsx_table,
        raw_bytes,
        required_columns=("Номер",),
        optional_columns=tuple(_EDITABLE_HEADER_TO_COL.keys()),
    )
    if not parsed_rows:
        raise XlsxImportError("В файле XLSX нет строк с данными для загрузки.")

    present_editable_headers = [
        hdr for hdr in _EDITABLE_HEADER_TO_COL if hdr in parsed_rows[0][1]
    ]
    if not present_editable_headers:
        raise XlsxImportError(
            "В файле XLSX не найден ни один редактируемый столбец "
            "(Маркировка МТС/Мегафон/Билайн/Т2, МАВ МТС/Мегафон/Билайн/Т2)."
        )

    # Deduplicate by phone_number (last row in file wins)
    updates_by_phone: dict[str, dict[str, str | None]] = {}
    for row_num, row_dict in parsed_rows:
        phone = clean_xlsx_text(row_dict.get("Номер"))
        if not phone:
            raise XlsxImportError(f"Строка {row_num}: не указан «Номер».")
        values: dict[str, str | None] = {}
        for hdr in present_editable_headers:
            col_key = _EDITABLE_HEADER_TO_COL[hdr]
            values[col_key] = clean_xlsx_text(row_dict.get(hdr))
        updates_by_phone[phone] = values

    if not updates_by_phone:
        raise XlsxImportError("В файле XLSX нет валидных номеров для обновления.")

    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", _MARKING_LOCK_KEY)

            existing_rows = await conn.fetch("SELECT phone_number FROM block_variables.marking")
            existing_phones = {str(r["phone_number"]) for r in existing_rows}

            matched_phones: list[str] = []
            skipped = 0
            for phone in updates_by_phone:
                if phone in existing_phones:
                    matched_phones.append(phone)
                else:
                    skipped += 1

            if matched_phones:
                col_keys = [_EDITABLE_HEADER_TO_COL[hdr] for hdr in present_editable_headers]
                unnest_cols = ["phone_number", *col_keys]
                unnest_types = ["text[]", *("text[]" for _ in col_keys)]
                unnest_args = ", ".join(
                    f"${idx + 1}::{typ}" for idx, typ in enumerate(unnest_types)
                )
                set_clauses = ", ".join(f"{col} = u.{col}" for col in col_keys)

                sql_params: list[Any] = [matched_phones]
                for col in col_keys:
                    sql_params.append([updates_by_phone[p][col] for p in matched_phones])

                await conn.execute(
                    f"""
                    UPDATE block_variables.marking AS m
                    SET {set_clauses}
                    FROM unnest({unnest_args}) AS u({", ".join(unnest_cols)})
                    WHERE m.phone_number = u.phone_number
                    """,
                    *sql_params,
                )

            total = len(existing_phones)

    updated = len(matched_phones)
    if updated > 0:
        from blocks.rtu_cdr.details_service import enqueue_rtu_cdr_marking_current_month_recalc

        await enqueue_rtu_cdr_marking_current_month_recalc(pool, reason="marking XLSX import")

    summary = f"Обновлено строк: {updated}"
    if skipped:
        summary += f", пропущено (отсутствуют в РТУ): {skipped}"
    logger.info("Imported marking XLSX: updated=%d, skipped=%d, total=%d", updated, skipped, total)
    return {
        "row_count": total,
        "updated": updated,
        "skipped": skipped,
        "summary": summary,
    }


def _parse_cmd_count(command_tag: str) -> int:
    try:
        return int(command_tag.split()[-1])
    except (ValueError, IndexError):
        return 0
