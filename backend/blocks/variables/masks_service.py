from __future__ import annotations

import asyncio
import logging
from typing import Any

import asyncpg

from app.core.block_contract import BlockDefinition
from app.core.migrations import MIGRATION_ADVISORY_LOCK_NS
from app.core.xlsx_import import (
    XlsxImportError,
    clean_xlsx_int,
    clean_xlsx_text,
    parse_xlsx_table,
)

logger = logging.getLogger("oss.variables.masks")

_MASKS_LOCK_KEY = "block_variables.masks"
_SEED_SCOPE = "block:block_variables"
_SEED_VERSION = "seed_001_masks_v1"

MASK_LETTERS = "XYZABCD"
CATEGORIES_5_6: tuple[str, ...] = ("Городской",)
CATEGORIES_7: tuple[str, ...] = ("Бесплатный вызов", "Городской", "Мобильный")

MaskRecord = tuple[int, str, str | None, str, str | None, str | None, int | None]


def generate_masks_for_length(length: int) -> list[str]:
    """Generate every canonical digit-pattern mask of the given length.

    `0` represents the literal digit zero; distinct non-zero digits are canonically labeled
    by order of first appearance using `X, Y, Z, A, B, C, D`.
    The total count equals the Bell number B_{length + 1}:
      - length=5 -> 203
      - length=6 -> 877
      - length=7 -> 4,140
    """
    if length < 1 or length > len(MASK_LETTERS):
        raise ValueError(f"Unsupported mask length: {length}")

    results: list[str] = []

    def _backtrack(pos: int, buf: list[str], used_letters: int) -> None:
        if pos == length:
            results.append("".join(buf))
            return
        buf.append("0")
        _backtrack(pos + 1, buf, used_letters)
        buf.pop()

        for i in range(used_letters):
            buf.append(MASK_LETTERS[i])
            _backtrack(pos + 1, buf, used_letters)
            buf.pop()

        buf.append(MASK_LETTERS[used_letters])
        _backtrack(pos + 1, buf, used_letters + 1)
        buf.pop()

    _backtrack(0, [], 0)
    results.sort()
    return results


def generate_all_mask_records() -> list[MaskRecord]:
    """Generate the complete 13,500-row mask matrix for 5-, 6-, and 7-digit phone numbers.

    - 5-digit: Городской (203)
    - 6-digit: Городской (877)
    - 7-digit: Бесплатный вызов, Городской, Мобильный (4,140 * 3 = 12,420)
    Total: 13,500 rows with empty ABC, Тип, Покупка, and Премиум, sorted by (Маска, Разрядность, Категория).
    """
    rows: list[MaskRecord] = []
    for mask in generate_masks_for_length(5):
        for cat in CATEGORIES_5_6:
            rows.append((5, cat, None, mask, None, None, None))
    for mask in generate_masks_for_length(6):
        for cat in CATEGORIES_5_6:
            rows.append((6, cat, None, mask, None, None, None))
    for mask in generate_masks_for_length(7):
        for cat in CATEGORIES_7:
            rows.append((7, cat, None, mask, None, None, None))

    rows.sort(key=lambda r: (r[3], r[0], r[1]))
    return rows


async def seed_masks_if_needed(pool: asyncpg.Pool) -> int | None:
    """One-time idempotent seed of all 13,500 base mask combinations on first startup."""
    seeded = False
    async with pool.acquire() as conn:
        await conn.execute(
            "SELECT pg_advisory_lock($1, hashtext($2))",
            MIGRATION_ADVISORY_LOCK_NS,
            f"{_SEED_SCOPE}:{_SEED_VERSION}",
        )
        try:
            already = await conn.fetchval(
                "SELECT 1 FROM core.schema_migrations WHERE scope = $1 AND version = $2",
                _SEED_SCOPE,
                _SEED_VERSION,
            )
            if already is not None:
                return int(await conn.fetchval("SELECT COUNT(*) FROM block_variables.masks") or 0)

            existing_count = int(await conn.fetchval("SELECT COUNT(*) FROM block_variables.masks") or 0)
            if existing_count == 0:
                records = generate_all_mask_records()
                async with conn.transaction():
                    await conn.copy_records_to_table(
                        "masks",
                        schema_name="block_variables",
                        records=records,
                        columns=(
                            "digits",
                            "category",
                            "abc",
                            "mask",
                            "mask_type",
                            "purchase_price",
                            "premium_price",
                        ),
                    )
                    await conn.execute(
                        "INSERT INTO core.schema_migrations (scope, version) VALUES ($1, $2)",
                        _SEED_SCOPE,
                        _SEED_VERSION,
                    )
                await conn.execute("ANALYZE block_variables.masks")
                logger.info("Seeded %d base rows into block_variables.masks", len(records))
                seeded = True
                result_count = len(records)
            else:
                await conn.execute(
                    """
                    INSERT INTO core.schema_migrations (scope, version)
                    VALUES ($1, $2)
                    ON CONFLICT DO NOTHING
                    """,
                    _SEED_SCOPE,
                    _SEED_VERSION,
                )
                result_count = existing_count
        finally:
            if not conn.is_closed():
                await conn.execute(
                    "SELECT pg_advisory_unlock($1, hashtext($2))",
                    MIGRATION_ADVISORY_LOCK_NS,
                    f"{_SEED_SCOPE}:{_SEED_VERSION}",
                )

    if seeded:
        await _notify_management_rtu_numbers(pool)
    try:
        from blocks.numbering.sync_service import enqueue_numbering_reenrich_if_nonempty

        await enqueue_numbering_reenrich_if_nonempty(pool)
    except Exception:  # noqa: BLE001
        logger.warning("Post-sync enqueue for block_numbering after masks update failed", exc_info=True)
    return result_count


async def _notify_management_rtu_numbers(pool: asyncpg.Pool) -> None:
    try:
        from blocks.management.rtu_numbers_service import rebuild_rtu_numbers_and_notify

        await rebuild_rtu_numbers_and_notify(pool)
    except Exception:  # noqa: BLE001
        logger.warning("Post-sync of block_management.rtu_numbers after masks update failed", exc_info=True)


_UPDATABLE_MASK_HEADER_TO_COL: dict[str, str] = {
    "Тип": "mask_type",
    "Продажа": "purchase_price",
    "Премиум": "premium_price",
}


def parse_masks_xlsx_with_columns(raw_bytes: bytes) -> tuple[list[MaskRecord], list[str]]:
    """Parse and validate mask rows from an uploaded XLSX file and track which optional columns were present."""
    parsed_rows = parse_xlsx_table(
        raw_bytes,
        required_columns=("Разрядность", "Категория", "Маска"),
        optional_columns=("ABC", "Тип", "Продажа", "Премиум"),
        column_aliases={"Продажа": ("Покупка",)},
    )
    if not parsed_rows:
        raise XlsxImportError("В файле XLSX нет строк с данными для загрузки.")

    present_update_cols = [
        col for hdr, col in _UPDATABLE_MASK_HEADER_TO_COL.items() if hdr in parsed_rows[0][1]
    ]

    dedup: dict[tuple[int, str, str, str], MaskRecord] = {}
    for row_num, row_dict in parsed_rows:
        digits = clean_xlsx_int(row_dict.get("Разрядность"), field_label="Разрядность", row_num=row_num)
        if digits is None or digits < 1 or digits > 15:
            raise XlsxImportError(
                f"Строка {row_num}: столбец «Разрядность» должен содержать число от 1 до 15."
            )
        category = clean_xlsx_text(row_dict.get("Категория"))
        if not category:
            raise XlsxImportError(f"Строка {row_num}: не заполнена «Категория».")
        mask_raw = clean_xlsx_text(row_dict.get("Маска"))
        if not mask_raw:
            raise XlsxImportError(f"Строка {row_num}: не заполнена «Маска».")
        mask = mask_raw.upper()

        abc = clean_xlsx_text(row_dict.get("ABC"))
        mask_type = clean_xlsx_text(row_dict.get("Тип"))
        purchase_price = clean_xlsx_text(row_dict.get("Продажа"))
        premium_price = clean_xlsx_int(row_dict.get("Премиум"), field_label="Премиум", row_num=row_num)

        key = (digits, category, abc or "", mask)
        dedup[key] = (digits, category, abc, mask, mask_type, purchase_price, premium_price)

    return list(dedup.values()), present_update_cols


def parse_masks_xlsx_records(raw_bytes: bytes) -> list[MaskRecord]:
    """Parse and validate mask rows from an uploaded XLSX file."""
    records, _present_cols = parse_masks_xlsx_with_columns(raw_bytes)
    return records


async def import_masks_xlsx(
    pool: asyncpg.Pool,
    _block: BlockDefinition,
    raw_bytes: bytes,
    mode: str,
) -> dict[str, Any]:
    """Import masks from XLSX in either `upsert` (merge/add) or `replace` (full table replacement) mode."""
    records, present_update_cols = await asyncio.to_thread(parse_masks_xlsx_with_columns, raw_bytes)
    if not records:
        raise XlsxImportError("В файле XLSX нет валидных строк масок.")

    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", _MASKS_LOCK_KEY)

            if mode == "replace":
                await conn.execute("DELETE FROM block_variables.masks")
                await conn.copy_records_to_table(
                    "masks",
                    schema_name="block_variables",
                    records=records,
                    columns=(
                        "digits",
                        "category",
                        "abc",
                        "mask",
                        "mask_type",
                        "purchase_price",
                        "premium_price",
                    ),
                )
            else:
                await conn.execute(
                    """
                    CREATE TEMP TABLE _tmp_masks_import (
                        digits SMALLINT NOT NULL,
                        category TEXT NOT NULL,
                        abc TEXT,
                        mask TEXT NOT NULL,
                        mask_type TEXT,
                        purchase_price TEXT,
                        premium_price INTEGER
                    ) ON COMMIT DROP
                    """
                )
                await conn.copy_records_to_table(
                    "_tmp_masks_import",
                    records=records,
                    columns=(
                        "digits",
                        "category",
                        "abc",
                        "mask",
                        "mask_type",
                        "purchase_price",
                        "premium_price",
                    ),
                )
                if present_update_cols:
                    set_clauses = ", ".join(f"{col} = EXCLUDED.{col}" for col in present_update_cols)
                    conflict_clause = f"DO UPDATE SET {set_clauses}"
                else:
                    conflict_clause = "DO NOTHING"
                await conn.execute(
                    f"""
                    INSERT INTO block_variables.masks
                        (digits, category, abc, mask, mask_type, purchase_price, premium_price)
                    SELECT digits, category, abc, mask, mask_type, purchase_price, premium_price
                    FROM _tmp_masks_import
                    ON CONFLICT (digits, category, COALESCE(abc, ''), mask) {conflict_clause}
                    """
                )

            total = int(await conn.fetchval("SELECT COUNT(*) FROM block_variables.masks") or 0)

        await conn.execute("ANALYZE block_variables.masks")

    await _notify_management_rtu_numbers(pool)
    try:
        from blocks.numbering.sync_service import enqueue_numbering_reenrich_if_nonempty

        await enqueue_numbering_reenrich_if_nonempty(pool)
    except Exception:  # noqa: BLE001
        logger.warning("Post-sync enqueue for block_numbering after masks update failed", exc_info=True)

    if mode == "replace":
        summary = f"Таблица заменена: загружено {len(records)} строк"
    else:
        summary = f"Обработано строк из файла: {len(records)} (всего в таблице: {total})"
    logger.info("Imported masks XLSX (mode=%s): imported=%d, total=%d", mode, len(records), total)
    return {
        "row_count": total,
        "imported": len(records),
        "summary": summary,
    }
