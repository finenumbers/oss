from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Mapping, Sequence

import asyncpg

from app.core.block_contract import BlockDefinition
from app.core.migrations import MIGRATION_ADVISORY_LOCK_NS
from app.db import enqueue_worker_command_with_pool
from app.core.xlsx_import import (
    XlsxImportError,
    clean_xlsx_decimal,
    clean_xlsx_int,
    clean_xlsx_text,
    parse_xlsx_table,
)
from blocks.variables.tariffs_seed import INITIAL_TARIFF_RECORDS, TariffRecord

logger = logging.getLogger("oss.variables.tariffs")

_TARIFFS_LOCK_KEY = "block_variables.tariffs"
_SEED_SCOPE = "block:block_variables"
_SEED_VERSION = "seed_002_tariffs_v1"
_PRICE_QUANT = Decimal("0.01")
_DIGITS_SPLIT_RE = re.compile(r"[/,;\s]+")


@dataclass(frozen=True, slots=True)
class TariffRule:
    direction: str
    abc: str
    allowed_lengths: frozenset[int] | None
    price: Decimal | None
    tariff_type: str | None = None


TariffPrefixIndex = tuple[tuple[int, dict[str, tuple[TariffRule, ...]]], ...]


def parse_tariff_digits_spec(raw: Any) -> frozenset[int] | None:
    """Parse `block_variables.tariffs.digits` (e.g. '11', '11/12', '10/11/12') into allowed lengths.

    Returns `None` when no length constraint is specified (`NULL` or blank).
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    lengths: set[int] = set()
    for token in _DIGITS_SPLIT_RE.split(text):
        tok = token.strip()
        if not tok:
            continue
        if tok.isdigit():
            val = int(tok)
            if val > 0:
                lengths.add(val)
    return frozenset(lengths) if lengths else None


def build_tariff_lookup_index(
    tariff_rows: Sequence[Mapping[str, Any]],
) -> TariffPrefixIndex:
    """Build a longest-prefix tariff lookup index preserving DB `id ASC` priority per prefix."""
    buckets: dict[int, dict[str, list[TariffRule]]] = {}
    for row in tariff_rows:
        abc = str(row.get("abc") or "").strip()
        direction = str(row.get("direction") or "").strip()
        if not abc or not direction:
            continue
        allowed_lengths = parse_tariff_digits_spec(row.get("digits"))
        raw_price = row.get("price")
        price: Decimal | None
        if raw_price is None:
            price = None
        elif isinstance(raw_price, Decimal):
            price = raw_price
        else:
            price = Decimal(str(raw_price))
        raw_type = row.get("tariff_type")
        tariff_type = str(raw_type).strip() if raw_type is not None and str(raw_type).strip() else None
        rule = TariffRule(
            direction=direction,
            abc=abc,
            allowed_lengths=allowed_lengths,
            price=price,
            tariff_type=tariff_type,
        )
        bucket = buckets.setdefault(len(abc), {})
        bucket.setdefault(abc, []).append(rule)

    return tuple(
        (
            prefix_len,
            {abc: tuple(rules) for abc, rules in bucket.items()},
        )
        for prefix_len, bucket in sorted(buckets.items(), key=lambda item: item[0], reverse=True)
    )


def match_tariff_by_number(
    phone_number: str | None,
    tariff_index: TariffPrefixIndex,
) -> TariffRule | None:
    """Match a full phone number strictly as-is by longest ABC prefix + allowed full-number length."""
    if not phone_number or not tariff_index:
        return None
    clean = phone_number.strip()
    if not clean or not clean.isdigit():
        return None
    num_len = len(clean)
    for prefix_len, bucket in tariff_index:
        if prefix_len > num_len:
            continue
        rules = bucket.get(clean[:prefix_len])
        if not rules:
            continue
        for rule in rules:
            if rule.allowed_lengths is None or num_len in rule.allowed_lengths:
                return rule
    return None


async def fetch_tariff_lookup_index(pool: asyncpg.Pool) -> TariffPrefixIndex:
    """Load `block_variables.tariffs` into a longest-prefix + full-number-length lookup index."""
    async with pool.acquire() as conn:
        exists = await conn.fetchval("SELECT to_regclass('block_variables.tariffs') IS NOT NULL")
        if not exists:
            return ()
        rows = await conn.fetch(
            """
            SELECT direction, abc, digits, tariff_type, price
            FROM block_variables.tariffs
            ORDER BY id ASC
            """
        )
    return build_tariff_lookup_index(rows)


async def seed_tariffs_if_needed(pool: asyncpg.Pool) -> int | None:
    """One-time idempotent seed of the 282 initial tariff records on first startup."""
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
                return int(await conn.fetchval("SELECT COUNT(*) FROM block_variables.tariffs") or 0)

            existing_count = int(await conn.fetchval("SELECT COUNT(*) FROM block_variables.tariffs") or 0)
            if existing_count == 0:
                async with conn.transaction():
                    await conn.copy_records_to_table(
                        "tariffs",
                        schema_name="block_variables",
                        records=list(INITIAL_TARIFF_RECORDS),
                        columns=(
                            "direction",
                            "region",
                            "abc",
                            "digits",
                            "numbering",
                            "tariff_type",
                            "price",
                        ),
                    )
                    await conn.execute(
                        "INSERT INTO core.schema_migrations (scope, version) VALUES ($1, $2)",
                        _SEED_SCOPE,
                        _SEED_VERSION,
                    )
                await conn.execute("ANALYZE block_variables.tariffs")
                logger.info("Seeded %d initial rows into block_variables.tariffs", len(INITIAL_TARIFF_RECORDS))
                seeded = True
                result_count = len(INITIAL_TARIFF_RECORDS)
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
        await _notify_rtu_cdr_details_current_month(pool)
    return result_count


async def _notify_management_rtu_numbers(pool: asyncpg.Pool) -> None:
    try:
        from blocks.management.rtu_numbers_service import rebuild_rtu_numbers_and_notify

        await rebuild_rtu_numbers_and_notify(pool)
    except Exception:  # noqa: BLE001
        logger.warning("Post-sync of block_management.rtu_numbers after tariffs update failed", exc_info=True)


async def _notify_rtu_cdr_details_current_month(pool: asyncpg.Pool) -> None:
    try:
        from blocks.rtu_cdr.details_service import recalculate_current_month_cdr_details_and_notify

        await recalculate_current_month_cdr_details_and_notify(pool)
    except Exception:  # noqa: BLE001
        logger.warning(
            "Post-sync of block_rtu_cdr.cdr_details (current UTC month) after tariffs update failed",
            exc_info=True,
        )


async def _enqueue_rtu_cdr_details_current_month_recalc(pool: asyncpg.Pool) -> int | None:
    """Enqueue a deduplicated worker command to recalculate current-month RTU CDR details."""
    try:
        from blocks.rtu_cdr.details_service import RTU_CDR_DETAILS_BLOCK_ID
        from blocks.rtu_cdr.month_scope import MONTH_CONTROL_ID, current_utc_month_key

        async with pool.acquire() as conn:
            has_details = await conn.fetchval(
                "SELECT to_regclass('block_rtu_cdr.cdr_details') IS NOT NULL"
            )
            has_commands = await conn.fetchval(
                "SELECT to_regclass('core.sync_commands') IS NOT NULL"
            )
        if not has_details or not has_commands:
            return None

        curr_month = current_utc_month_key()
        cmd_id, deduplicated = await enqueue_worker_command_with_pool(
            pool,
            RTU_CDR_DETAILS_BLOCK_ID,
            "recalculate",
            {MONTH_CONTROL_ID: curr_month, "skip_calltrace": True},
            deduplicate=True,
            deduplicate_running=False,
        )
        logger.info(
            "Queued worker recalculation of %s for %s after tariffs XLSX import (cmd_id=%d, deduplicated=%s)",
            RTU_CDR_DETAILS_BLOCK_ID,
            curr_month,
            cmd_id,
            deduplicated,
        )
        return cmd_id
    except Exception:  # noqa: BLE001
        logger.warning(
            "Failed to enqueue worker recalculation of block_rtu_cdr.cdr_details after tariffs import",
            exc_info=True,
        )
        return None


def parse_tariffs_xlsx_records(raw_bytes: bytes) -> list[TariffRecord]:
    """Parse and validate tariff rows from an uploaded XLSX file."""
    parsed_rows = parse_xlsx_table(
        raw_bytes,
        required_columns=("Направление", "ABC", "Тип"),
        optional_columns=("Регион", "Разрядность", "Нумерация", "Цена"),
        column_aliases={"Направление": ("Направления",)},
    )
    if not parsed_rows:
        raise XlsxImportError("В файле XLSX нет строк с данными для загрузки.")

    records: list[TariffRecord] = []
    for row_num, row_dict in parsed_rows:
        direction = clean_xlsx_text(row_dict.get("Направление"))
        if not direction:
            raise XlsxImportError(f"Строка {row_num}: не заполнено поле «Направление».")
        region = clean_xlsx_text(row_dict.get("Регион"))
        abc = clean_xlsx_text(row_dict.get("ABC"))
        if not abc:
            raise XlsxImportError(f"Строка {row_num}: не заполнено поле «ABC».")
        digits = clean_xlsx_text(row_dict.get("Разрядность"))
        numbering = clean_xlsx_int(row_dict.get("Нумерация"), field_label="Нумерация", row_num=row_num)
        if numbering is not None and (numbering < 1 or numbering > 15):
            raise XlsxImportError(
                f"Строка {row_num}: поле «Нумерация» должно быть в диапазоне 1..15."
            )
        tariff_type = clean_xlsx_text(row_dict.get("Тип"))
        if not tariff_type:
            raise XlsxImportError(f"Строка {row_num}: не заполнено поле «Тип».")
        raw_price = clean_xlsx_decimal(row_dict.get("Цена"), field_label="Цена", row_num=row_num)
        price: Decimal | None = None
        if raw_price is not None:
            if raw_price < 0:
                raise XlsxImportError(f"Строка {row_num}: поле «Цена» не может быть отрицательным.")
            price = raw_price.quantize(_PRICE_QUANT, rounding=ROUND_HALF_UP)

        records.append((direction, region, abc, digits, numbering, tariff_type, price))

    return records


async def import_tariffs_xlsx(
    pool: asyncpg.Pool,
    _block: BlockDefinition,
    raw_bytes: bytes,
    mode: str,
) -> dict[str, Any]:
    """Import tariffs from XLSX in either `replace` (default full replacement) or `append` mode."""
    records = await asyncio.to_thread(parse_tariffs_xlsx_records, raw_bytes)
    if not records:
        raise XlsxImportError("В файле XLSX нет валидных строк тарифов.")

    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", _TARIFFS_LOCK_KEY)
            if mode == "replace":
                await conn.execute("DELETE FROM block_variables.tariffs")
                await conn.execute(
                    "ALTER SEQUENCE block_variables.tariffs_id_seq RESTART WITH 1"
                )
            await conn.copy_records_to_table(
                "tariffs",
                schema_name="block_variables",
                records=records,
                columns=(
                    "direction",
                    "region",
                    "abc",
                    "digits",
                    "numbering",
                    "tariff_type",
                    "price",
                ),
            )
            total = int(await conn.fetchval("SELECT COUNT(*) FROM block_variables.tariffs") or 0)
        await conn.execute("ANALYZE block_variables.tariffs")

    await _notify_management_rtu_numbers(pool)
    recalc_cmd_id = await _enqueue_rtu_cdr_details_current_month_recalc(pool)
    try:
        from blocks.numbering.sync_service import enqueue_numbering_reenrich_if_nonempty

        await enqueue_numbering_reenrich_if_nonempty(pool)
    except Exception:  # noqa: BLE001
        logger.warning("Post-sync enqueue for block_numbering after tariffs update failed", exc_info=True)

    if mode == "append":
        summary = f"Добавлено строк: {len(records)} (всего в таблице: {total})"
    else:
        summary = f"Таблица заменена: загружено {len(records)} строк"
    logger.info("Imported tariffs XLSX (mode=%s): imported=%d, total=%d", mode, len(records), total)
    result: dict[str, Any] = {
        "row_count": total,
        "imported": len(records),
        "summary": summary,
    }
    if recalc_cmd_id is not None:
        result["recalculate_command_id"] = recalc_cmd_id
    return result
