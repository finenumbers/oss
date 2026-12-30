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

logger = logging.getLogger("oss.management.rtu_descriptions")

MANAGEMENT_DESCRIPTION_BLOCK_ID = "management_description"
MANUAL_SOURCE_LABEL = "Вручную"
ITOOLABS_ENABLED_LABEL = "Включено"

# Canonical advisory lock order across management/variables:
# always acquire _RTU_DESCRIPTIONS_LOCK_KEY BEFORE _MARKING_LOCK_KEY when updating both.
RTU_DESCRIPTIONS_LOCK_KEY = "block_management.rtu_descriptions"
_MARKING_LOCK_KEY = "block_variables.marking"

_NON_DIGITS_RE = re.compile(r"\D+")

_EDITABLE_HEADER_TO_COL: dict[str, str] = {
    "Категория": "category",
    "Поставщик": "supplier",
}


def extract_full_number_from_xlsx_row(abc_raw: Any, number_raw: Any) -> str | None:
    """Resolve full phone number (e.g. `74951234567`) from XLSX `ABC` and `Номер` cells.

    Supports:
    - standard export of «Описание» (`ABC = "+7 (383)"`, `Номер = "200-34-43"` -> `"73832003443"`);
    - ABC without country digit (`ABC = "383"`, `Номер = "200-34-43"` -> `"73832003443"`);
    - leading `8` (`ABC = "8 (495)"`, `Номер = "123-45-67"` -> `"74951234567"`);
    - full 10/11-digit number directly in `Номер` with or without `ABC`;
    - non-Russian raw numbers when `ABC` is empty (returned trimmed as-is).
    """
    abc_text = clean_xlsx_text(abc_raw)
    num_text = clean_xlsx_text(number_raw)
    if not num_text:
        return None

    num_digits = _NON_DIGITS_RE.sub("", num_text)

    if len(num_digits) == 11 and num_digits[0] in ("7", "8"):
        return f"7{num_digits[1:]}"

    if abc_text:
        abc_digits = _NON_DIGITS_RE.sub("", abc_text)
        combined = f"{abc_digits}{num_digits}"
        if len(combined) == 11 and combined[0] in ("7", "8"):
            return f"7{combined[1:]}"
        if len(combined) == 10:
            return f"7{combined}"
        return combined or num_text

    if len(num_digits) == 10:
        return f"7{num_digits}"

    return num_text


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


async def _backfill_manual_suppliers_from_marking(conn: asyncpg.Connection) -> None:
    """Seed `rtu_description_manual.supplier` from `block_variables.marking` for unseen numbers.

    Preserves existing rows in `rtu_description_manual` (including intentionally cleared NULLs).
    """
    has_marking = await conn.fetchval("SELECT to_regclass('block_variables.marking') IS NOT NULL")
    if not has_marking:
        return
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


def _sql_norm_phone_expr(col_sql: str) -> str:
    """Return a PostgreSQL expression normalizing Russian phone formats to `7XXXXXXXXXX` (else trimmed)."""
    trimmed = f"BTRIM({col_sql})"
    digits = f"regexp_replace({trimmed}, '[^0-9]+', '', 'g')"
    return (
        f"CASE "
        f"WHEN {trimmed} ~ '^[0-9+()[:space:]-]+$' THEN "
        f"CASE "
        f"WHEN length({digits}) = 11 AND left({digits}, 1) IN ('7', '8') THEN '7' || substr({digits}, 2) "
        f"WHEN length({digits}) = 10 THEN '7' || {digits} "
        f"ELSE {trimmed} "
        f"END "
        f"ELSE {trimmed} "
        f"END"
    )


async def _rebuild_rtu_descriptions_in_tx(conn: asyncpg.Connection) -> int:
    """Rebuild `block_management.rtu_descriptions` inside an active locked transaction."""
    has_desc = await conn.fetchval(
        "SELECT to_regclass('block_management.rtu_descriptions') IS NOT NULL"
    )
    has_rtu_numbers = await conn.fetchval(
        "SELECT to_regclass('block_management.rtu_numbers') IS NOT NULL"
    )
    if not has_desc or not has_rtu_numbers:
        return 0

    await _backfill_manual_suppliers_from_marking(conn)

    has_purchased = bool(
        await conn.fetchval(
            "SELECT to_regclass('block_numbering.purchased_numbers') IS NOT NULL"
        )
    )
    has_itoolabs = bool(
        await conn.fetchval(
            "SELECT to_regclass('block_itoolabs.numbers') IS NOT NULL"
        )
    )

    await conn.execute("DELETE FROM block_management.rtu_descriptions")

    source_select = "COALESCE(p.source, $1) AS source" if has_purchased else "$1::text AS source"
    purchased_join = (
        """
            LEFT JOIN (
                SELECT
                    full_number,
                    STRING_AGG(DISTINCT source, ', ' ORDER BY source) AS source
                FROM block_numbering.purchased_numbers
                WHERE NULLIF(BTRIM(source), '') IS NOT NULL
                GROUP BY full_number
            ) AS p
                ON p.full_number = n.full_number
        """
        if has_purchased
        else ""
    )

    if has_itoolabs:
        itoolabs_norm = _sql_norm_phone_expr("telnum")
        rtu_norm = _sql_norm_phone_expr("n.full_number")
        itoolabs_select = "CASE WHEN itl.norm_number IS NOT NULL THEN $2 ELSE NULL END AS itoolabs"
        itoolabs_join = f"""
            LEFT JOIN (
                SELECT DISTINCT
                    {itoolabs_norm} AS norm_number
                FROM block_itoolabs.numbers
                WHERE NULLIF(BTRIM(telnum), '') IS NOT NULL
            ) AS itl
                ON itl.norm_number = ({rtu_norm})
        """
    else:
        itoolabs_select = "NULL::text AS itoolabs"
        itoolabs_join = ""

    sql = f"""
        INSERT INTO block_management.rtu_descriptions (
            sort_key,
            equipment_id,
            full_number,
            category,
            supplier,
            source,
            city,
            region,
            abc,
            local_number,
            client,
            channels,
            operator,
            geography,
            equipment_name,
            status,
            itoolabs
        )
        SELECT
            n.sort_key,
            n.equipment_id,
            n.full_number,
            m.category,
            m.supplier,
            {source_select},
            n.city,
            n.region,
            n.abc,
            n.local_number,
            n.client,
            n.channels,
            n.operator,
            n.geography,
            n.equipment_name,
            n.status,
            {itoolabs_select}
        FROM block_management.rtu_numbers AS n
        LEFT JOIN block_management.rtu_description_manual AS m
            ON m.full_number = n.full_number
        {purchased_join}
        {itoolabs_join}
    """

    if has_itoolabs:
        await conn.execute(sql, MANUAL_SOURCE_LABEL, ITOOLABS_ENABLED_LABEL)
    else:
        await conn.execute(sql, MANUAL_SOURCE_LABEL)

    return int(await conn.fetchval("SELECT COUNT(*) FROM block_management.rtu_descriptions") or 0)


async def rebuild_rtu_descriptions(pool: asyncpg.Pool) -> dict[str, int]:
    """Rebuild `block_management.rtu_descriptions` from `rtu_numbers`, `purchased_numbers`, and manual fields."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1))",
                RTU_DESCRIPTIONS_LOCK_KEY,
            )
            total = await _rebuild_rtu_descriptions_in_tx(conn)
        has_desc = await conn.fetchval(
            "SELECT to_regclass('block_management.rtu_descriptions') IS NOT NULL"
        )
        if has_desc:
            await conn.execute("ANALYZE block_management.rtu_descriptions")

    logger.info("Rebuilt block_management.rtu_descriptions: total=%d", total)
    return {"total": total}


async def startup_rebuild_rtu_descriptions(pool: asyncpg.Pool) -> int | None:
    stats = await rebuild_rtu_descriptions(pool)
    return stats["total"]


async def rebuild_rtu_descriptions_and_notify(pool: asyncpg.Pool) -> dict[str, int] | None:
    """Rebuild `block_management.rtu_descriptions` after upstream changes and broadcast SSE."""
    async with pool.acquire() as conn:
        has_table = await conn.fetchval(
            "SELECT to_regclass('block_management.rtu_descriptions') IS NOT NULL"
        )
        if not has_table:
            return None

    stats = await rebuild_rtu_descriptions(pool)
    await _notify_block_state(
        pool,
        block_id=MANAGEMENT_DESCRIPTION_BLOCK_ID,
        row_count_estimate=stats["total"],
        sync_status="ok",
        last_error=None,
    )
    return stats


async def handle_refresh_rtu_descriptions_action(
    _payload: dict[str, Any],
    ctx: CollectorContext,
) -> dict[str, Any]:
    stats = await rebuild_rtu_descriptions(ctx.pool)
    await ctx.notify_updated(
        sync_status="ok",
        row_count_estimate=stats["total"],
        last_error=None,
    )
    return stats


async def import_rtu_descriptions_xlsx(
    pool: asyncpg.Pool,
    _block: BlockDefinition,
    raw_bytes: bytes,
    _mode: str,
) -> dict[str, Any]:
    """Import manual `Категория` and/or `Поставщик` from XLSX matched by full phone number.

    - Matches rows by full phone number derived from `ABC` + `Номер` (or raw `Номер` fallback).
    - Reads and updates ONLY `Категория` and/or `Поставщик` (if present); blank cells clear values.
    - Reference columns exported for manual editing (`Источник`, `Город`, `Регион`, `Клиент`,
      `Канальность`, `Оператор связи`, `География`, `Название`) are ignored during parsing.
    - Skips rows whose number does not exist in `block_management.rtu_numbers`.
    - Synchronizes `Поставщик` into `block_variables.marking.supplier`.
    """
    parsed_rows = await asyncio.to_thread(
        parse_xlsx_table,
        raw_bytes,
        required_columns=("Номер",),
        optional_columns=("ABC", "Категория", "Поставщик"),
        column_aliases={
            "ABC": ("ABC", "АВС"),
            "Номер": ("Номер", "Номер телефона", "Телефон"),
        },
    )
    if not parsed_rows:
        raise XlsxImportError("В файле XLSX нет строк с данными для загрузки.")

    present_editable_headers = [
        hdr for hdr in _EDITABLE_HEADER_TO_COL if hdr in parsed_rows[0][1]
    ]
    if not present_editable_headers:
        raise XlsxImportError(
            "В файле XLSX не найден ни один редактируемый столбец (Категория, Поставщик)."
        )

    has_category = "Категория" in present_editable_headers
    has_supplier = "Поставщик" in present_editable_headers

    # Preserve row order and optional raw fallback (for non-standard RTU numbers when ABC is blank)
    parsed_entries: list[tuple[str, str | None, dict[str, str | None]]] = []
    for row_num, row_dict in parsed_rows:
        abc_raw = row_dict.get("ABC")
        number_raw = row_dict.get("Номер")
        full_number = extract_full_number_from_xlsx_row(abc_raw, number_raw)
        if not full_number:
            raise XlsxImportError(f"Строка {row_num}: не указан корректный «Номер».")
        raw_fallback = clean_xlsx_text(number_raw) if clean_xlsx_text(abc_raw) is None else None
        if raw_fallback == full_number:
            raw_fallback = None
        values: dict[str, str | None] = {}
        if has_category:
            values["category"] = clean_xlsx_text(row_dict.get("Категория"))
        if has_supplier:
            values["supplier"] = clean_xlsx_text(row_dict.get("Поставщик"))
        parsed_entries.append((full_number, raw_fallback, values))

    if not parsed_entries:
        raise XlsxImportError("В файле XLSX нет валидных номеров для обновления.")

    marking_synced_total: int | None = None

    async with pool.acquire() as conn:
        async with conn.transaction():
            # Strict canonical lock order: rtu_descriptions -> marking
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1))",
                RTU_DESCRIPTIONS_LOCK_KEY,
            )
            has_marking = bool(
                await conn.fetchval("SELECT to_regclass('block_variables.marking') IS NOT NULL")
            )
            if has_supplier and has_marking:
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    _MARKING_LOCK_KEY,
                )

            if has_marking:
                await _backfill_manual_suppliers_from_marking(conn)

            existing_rows = await conn.fetch(
                "SELECT DISTINCT full_number FROM block_management.rtu_numbers"
            )
            existing_numbers = {str(r["full_number"]) for r in existing_rows}

            # Resolve against RTU numbers (deduplicate by matched key; last row in file wins)
            updates_by_number: dict[str, dict[str, str | None]] = {}
            unmatched_keys: set[str] = set()
            for full_number, raw_fallback, values in parsed_entries:
                if full_number in existing_numbers:
                    updates_by_number[full_number] = values
                elif raw_fallback is not None and raw_fallback in existing_numbers:
                    updates_by_number[raw_fallback] = values
                else:
                    unmatched_keys.add(full_number)

            matched_numbers = list(updates_by_number.keys())
            skipped = len(unmatched_keys)

            if matched_numbers:
                if has_category and has_supplier:
                    categories = [updates_by_number[n]["category"] for n in matched_numbers]
                    suppliers = [updates_by_number[n]["supplier"] for n in matched_numbers]
                    await conn.execute(
                        """
                        INSERT INTO block_management.rtu_description_manual (
                            full_number, category, supplier, updated_at
                        )
                        SELECT u.full_number, u.category, u.supplier, NOW()
                        FROM unnest($1::text[], $2::text[], $3::text[])
                            AS u(full_number, category, supplier)
                        ON CONFLICT (full_number) DO UPDATE
                        SET category = EXCLUDED.category,
                            supplier = EXCLUDED.supplier,
                            updated_at = NOW()
                        """,
                        matched_numbers,
                        categories,
                        suppliers,
                    )
                elif has_category:
                    categories = [updates_by_number[n]["category"] for n in matched_numbers]
                    await conn.execute(
                        """
                        INSERT INTO block_management.rtu_description_manual (
                            full_number, category, updated_at
                        )
                        SELECT u.full_number, u.category, NOW()
                        FROM unnest($1::text[], $2::text[])
                            AS u(full_number, category)
                        ON CONFLICT (full_number) DO UPDATE
                        SET category = EXCLUDED.category,
                            updated_at = NOW()
                        """,
                        matched_numbers,
                        categories,
                    )
                elif has_supplier:
                    suppliers = [updates_by_number[n]["supplier"] for n in matched_numbers]
                    await conn.execute(
                        """
                        INSERT INTO block_management.rtu_description_manual (
                            full_number, supplier, updated_at
                        )
                        SELECT u.full_number, u.supplier, NOW()
                        FROM unnest($1::text[], $2::text[])
                            AS u(full_number, supplier)
                        ON CONFLICT (full_number) DO UPDATE
                        SET supplier = EXCLUDED.supplier,
                            updated_at = NOW()
                        """,
                        matched_numbers,
                        suppliers,
                    )

                if has_supplier and has_marking:
                    suppliers = [updates_by_number[n]["supplier"] for n in matched_numbers]
                    await conn.execute(
                        """
                        UPDATE block_variables.marking AS m
                        SET supplier = u.supplier
                        FROM unnest($1::text[], $2::text[])
                            AS u(phone_number, supplier)
                        WHERE m.phone_number = u.phone_number
                        """,
                        matched_numbers,
                        suppliers,
                    )
                    marking_synced_total = int(
                        await conn.fetchval("SELECT COUNT(*) FROM block_variables.marking") or 0
                    )

            total = await _rebuild_rtu_descriptions_in_tx(conn)

        await conn.execute("ANALYZE block_management.rtu_descriptions")

    if marking_synced_total is not None:
        await _notify_block_state(
            pool,
            block_id="variables_marking",
            row_count_estimate=marking_synced_total,
            sync_status="ok",
            last_error=None,
        )

    updated = len(matched_numbers)
    summary = f"Обновлено номеров: {updated}"
    if skipped:
        summary += f", пропущено (отсутствуют в РТУ): {skipped}"
    logger.info(
        "Imported RTU descriptions XLSX: updated=%d, skipped=%d, total=%d, synced_marking=%s",
        updated,
        skipped,
        total,
        marking_synced_total is not None,
    )
    return {
        "row_count": total,
        "updated": updated,
        "skipped": skipped,
        "summary": summary,
    }
