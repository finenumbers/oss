from __future__ import annotations

import logging
import re
from decimal import Decimal
from typing import Any, Mapping, Sequence

import asyncpg

from blocks.management.rtu_numbers_service import (
    build_masks_index,
    build_tariff_prefix_index,
    compute_canonical_mask,
    format_abc_and_local,
    lookup_mask_pricing,
    map_tariff_type_to_mask_category,
    match_tariff_prefix,
    resolve_tariff_city_region,
)
from blocks.numbering.config import NUMBERING_SCHEMA
from blocks.numbering.providers.base import ProgressCallback, RawNumberItem

logger = logging.getLogger("oss.numbering.enrichment")

_RU_11_RE = re.compile(r"^7\d{10}$")
_NR_CHUNK_SIZE = 20_000
_COPY_BATCH_SIZE = 50_000

_ALLOWED_TABLES: frozenset[str] = frozenset({"free_numbers", "purchased_numbers"})

_COPY_COLUMNS: tuple[str, ...] = (
    "sort_key",
    "source",
    "full_number",
    "city",
    "region",
    "abc",
    "local_number",
    "purchase_price",
    "monthly_fee",
    "mask",
    "mask_type",
    "sale_price",
    "premium_price",
    "operator",
    "geography",
)

_COPY_COLUMNS_SQL = ", ".join(f'"{c}"' for c in _COPY_COLUMNS)


async def _load_reference_indexes(
    conn: asyncpg.Connection,
    full_numbers: Sequence[str],
    on_progress: ProgressCallback | None = None,
) -> tuple[
    list[tuple[int, dict[str, Mapping[str, Any]]]],
    dict[tuple[int, str, str, str], tuple[str | None, str | None, int | None]],
    dict[str, tuple[str | None, str | None]],
]:
    """Load Tariffs, Masks, and chunked Mintsifry Numbering lookups for a set of full numbers."""
    has_tariffs = await conn.fetchval("SELECT to_regclass('block_variables.tariffs') IS NOT NULL")
    tariff_rows = (
        await conn.fetch(
            """
            SELECT id, direction, region, abc, numbering, tariff_type
            FROM block_variables.tariffs
            ORDER BY id ASC
            """
        )
        if has_tariffs
        else []
    )

    has_masks = await conn.fetchval("SELECT to_regclass('block_variables.masks') IS NOT NULL")
    mask_rows = (
        await conn.fetch(
            """
            SELECT digits, category, abc, mask, mask_type, purchase_price, premium_price
            FROM block_variables.masks
            ORDER BY id ASC
            """
        )
        if has_masks
        else []
    )

    nr_by_n10: dict[str, tuple[str | None, str | None]] = {}
    has_nr = await conn.fetchval(
        "SELECT to_regclass('block_directories.numbering_resource') IS NOT NULL"
    )
    if has_nr and full_numbers:
        unique_n10 = sorted({num[1:] for num in full_numbers if _RU_11_RE.match(num)})
        total_n10 = len(unique_n10)
        for start in range(0, total_n10, _NR_CHUNK_SIZE):
            chunk = unique_n10[start : start + _NR_CHUNK_SIZE]
            nr_rows = await conn.fetch(
                """
                SELECT u.n10, nr.operator, nr.gar_territory
                FROM unnest($1::text[]) AS u(n10)
                LEFT JOIN LATERAL (
                    SELECT operator, gar_territory
                    FROM block_directories.numbering_resource
                    WHERE code = left(u.n10, 3)
                      AND full_from <= u.n10::bigint
                      AND full_to >= u.n10::bigint
                    ORDER BY (full_to - full_from) ASC, id ASC
                    LIMIT 1
                ) AS nr ON TRUE
                """,
                chunk,
            )
            for nr in nr_rows:
                op = (nr["operator"] or "").strip() or None
                geo = (nr["gar_territory"] or "").strip() or None
                nr_by_n10[str(nr["n10"])] = (op, geo)

            if on_progress is not None and total_n10 > _NR_CHUNK_SIZE:
                done = min(start + len(chunk), total_n10)
                pct = min(85, int(round((done / total_n10) * 80)))
                await on_progress(
                    f"{pct}%",
                    done,
                    f"Справочник Минцифры: обработано {done} из {total_n10}",
                )

    return build_tariff_prefix_index(tariff_rows), build_masks_index(mask_rows), nr_by_n10


def enrich_single_number(
    *,
    source: str,
    full_number: str,
    purchase_price: Decimal | None,
    monthly_fee: Decimal | None,
    tariffs_index: Sequence[tuple[int, dict[str, Mapping[str, Any]]]],
    masks_index: Mapping[tuple[int, str, str, str], tuple[str | None, str | None, int | None]],
    nr_by_n10: Mapping[str, tuple[str | None, str | None]],
) -> tuple[Any, ...]:
    """Build one enriched 15-column tuple matching `block_management.rtu_numbers` rules."""
    tariff = match_tariff_prefix(full_number, tariffs_index)
    if tariff is not None:
        city, region = resolve_tariff_city_region(tariff["direction"], tariff["region"])
        tariff_numbering = int(tariff["numbering"]) if tariff["numbering"] is not None else None
        tariff_type = str(tariff["tariff_type"]) if tariff["tariff_type"] is not None else None
        tariff_abc = str(tariff["abc"]).strip() if tariff["abc"] is not None else None
    else:
        city, region = None, None
        tariff_numbering = None
        tariff_type = None
        tariff_abc = None

    abc_formatted, local_digits, local_formatted, bare_code = format_abc_and_local(
        full_number,
        tariff_numbering,
        tariff_type,
    )

    mask = compute_canonical_mask(local_digits)
    mask_category = map_tariff_type_to_mask_category(tariff_type)
    mask_type, sale_price, premium_price = lookup_mask_pricing(
        masks_index,
        digits=len(local_digits) if local_digits else None,
        category=mask_category,
        mask=mask,
        tariff_abc=tariff_abc,
        abc_formatted=abc_formatted,
        bare_code=bare_code,
    )

    operator: str | None = None
    geography: str | None = None
    if _RU_11_RE.match(full_number):
        operator, geography = nr_by_n10.get(full_number[1:], (None, None))

    sort_key = f"{abc_formatted or ''}|{local_digits or full_number}|{source}|{full_number}"
    return (
        sort_key,
        source,
        full_number,
        city,
        region,
        abc_formatted,
        local_formatted,
        purchase_price,
        monthly_fee,
        mask,
        mask_type,
        sale_price,
        premium_price,
        operator,
        geography,
    )


async def replace_provider_numbers_in_db(
    pool: asyncpg.Pool,
    *,
    table_name: str,
    source_label: str,
    items: Sequence[RawNumberItem],
    on_progress: ProgressCallback | None = None,
) -> dict[str, int]:
    """Enrich `items` and atomically replace all rows for `source_label` in `block_numbering.{table_name}`."""
    if table_name not in _ALLOWED_TABLES:
        raise ValueError(f"Unsupported numbering table: {table_name!r}")

    # Deduplicate incoming items by full_number (last wins)
    deduped: dict[str, RawNumberItem] = {}
    for item in items:
        clean_num = item.full_number.strip()
        if clean_num:
            deduped[clean_num] = RawNumberItem(
                full_number=clean_num,
                purchase_price=item.purchase_price,
                monthly_fee=item.monthly_fee,
            )
    unique_items = list(deduped.values())

    async with pool.acquire() as conn:
        has_table = await conn.fetchval(
            f"SELECT to_regclass('{NUMBERING_SCHEMA}.{table_name}') IS NOT NULL"
        )
        if not has_table:
            return {"saved": 0, "total": 0}

        if on_progress is not None:
            await on_progress("10%", len(unique_items), "Загрузка справочников Тарификации, Масок и Минцифры…")

        tariffs_index, masks_index, nr_by_n10 = await _load_reference_indexes(
            conn,
            [it.full_number for it in unique_items],
            on_progress=on_progress,
        )

        if on_progress is not None:
            await on_progress("85%", len(unique_items), f"Разбор и подготовка {len(unique_items)} строк…")

        records = [
            enrich_single_number(
                source=source_label,
                full_number=it.full_number,
                purchase_price=it.purchase_price,
                monthly_fee=it.monthly_fee,
                tariffs_index=tariffs_index,
                masks_index=masks_index,
                nr_by_n10=nr_by_n10,
            )
            for it in unique_items
        ]

        if on_progress is not None:
            await on_progress("92%", len(records), f"Запись {len(records)} строк в базу данных…")

        async with conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1))",
                f"{NUMBERING_SCHEMA}.{table_name}",
            )
            await conn.execute(
                f"DELETE FROM {NUMBERING_SCHEMA}.{table_name} WHERE source = $1",
                source_label,
            )
            if records:
                await conn.execute(
                    f"""
                    CREATE TEMP TABLE _numbering_stage ON COMMIT DROP AS
                    SELECT {_COPY_COLUMNS_SQL}
                    FROM {NUMBERING_SCHEMA}.{table_name}
                    WHERE FALSE
                    """
                )
                for start in range(0, len(records), _COPY_BATCH_SIZE):
                    batch = records[start : start + _COPY_BATCH_SIZE]
                    await conn.copy_records_to_table(
                        "_numbering_stage",
                        records=batch,
                        columns=_COPY_COLUMNS,
                    )
                await conn.execute(
                    f"""
                    INSERT INTO {NUMBERING_SCHEMA}.{table_name} ({_COPY_COLUMNS_SQL})
                    SELECT {_COPY_COLUMNS_SQL}
                    FROM _numbering_stage
                    ON CONFLICT (sort_key) DO UPDATE SET
                        city = EXCLUDED.city,
                        region = EXCLUDED.region,
                        abc = EXCLUDED.abc,
                        local_number = EXCLUDED.local_number,
                        purchase_price = EXCLUDED.purchase_price,
                        monthly_fee = EXCLUDED.monthly_fee,
                        mask = EXCLUDED.mask,
                        mask_type = EXCLUDED.mask_type,
                        sale_price = EXCLUDED.sale_price,
                        premium_price = EXCLUDED.premium_price,
                        operator = EXCLUDED.operator,
                        geography = EXCLUDED.geography
                    """
                )
            total = int(
                await conn.fetchval(f"SELECT COUNT(*) FROM {NUMBERING_SCHEMA}.{table_name}") or 0
            )
        await conn.execute(f"ANALYZE {NUMBERING_SCHEMA}.{table_name}")

    logger.info(
        "Replaced %s rows in %s.%s for source=%r (table total=%d)",
        len(records),
        NUMBERING_SCHEMA,
        table_name,
        source_label,
        total,
    )
    return {"saved": len(records), "total": total}


async def reenrich_numbering_table(
    pool: asyncpg.Pool,
    *,
    table_name: str,
    on_progress: ProgressCallback | None = None,
) -> dict[str, int]:
    """Re-run enrichment on all existing rows in `block_numbering.{table_name}` without calling external APIs."""
    if table_name not in _ALLOWED_TABLES:
        raise ValueError(f"Unsupported numbering table: {table_name!r}")

    async with pool.acquire() as conn:
        has_table = await conn.fetchval(
            f"SELECT to_regclass('{NUMBERING_SCHEMA}.{table_name}') IS NOT NULL"
        )
        if not has_table:
            return {"total": 0}

        existing = await conn.fetch(
            f"""
            SELECT source, full_number, purchase_price, monthly_fee
            FROM {NUMBERING_SCHEMA}.{table_name}
            ORDER BY source ASC, full_number ASC
            """
        )
        if not existing:
            return {"total": 0}

        tariffs_index, masks_index, nr_by_n10 = await _load_reference_indexes(
            conn,
            [str(r["full_number"]) for r in existing],
            on_progress=on_progress,
        )

        # Deduplicate by (source, full_number) in case sort_key changed after tariff numbering update
        records_by_key: dict[str, tuple[Any, ...]] = {}
        for row in existing:
            rec = enrich_single_number(
                source=str(row["source"]),
                full_number=str(row["full_number"]),
                purchase_price=row["purchase_price"],
                monthly_fee=row["monthly_fee"],
                tariffs_index=tariffs_index,
                masks_index=masks_index,
                nr_by_n10=nr_by_n10,
            )
            records_by_key[str(rec[0])] = rec
        records = list(records_by_key.values())

        async with conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1))",
                f"{NUMBERING_SCHEMA}.{table_name}",
            )
            await conn.execute(f"DELETE FROM {NUMBERING_SCHEMA}.{table_name}")
            if records:
                for start in range(0, len(records), _COPY_BATCH_SIZE):
                    batch = records[start : start + _COPY_BATCH_SIZE]
                    await conn.copy_records_to_table(
                        table_name,
                        schema_name=NUMBERING_SCHEMA,
                        records=batch,
                        columns=_COPY_COLUMNS,
                    )
        await conn.execute(f"ANALYZE {NUMBERING_SCHEMA}.{table_name}")

    logger.info("Re-enriched %s.%s: total=%d", NUMBERING_SCHEMA, table_name, len(records))
    return {"total": len(records)}
