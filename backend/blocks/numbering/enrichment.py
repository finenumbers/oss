from __future__ import annotations

import asyncio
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
    resolve_effective_region,
    resolve_tariff_city_region,
)
from blocks.numbering.config import NUMBERING_SCHEMA
from blocks.numbering.providers.base import ProgressCallback, RawNumberItem

logger = logging.getLogger("oss.numbering.enrichment")

_RU_11_RE = re.compile(r"^7\d{10}$")
_ENRICH_YIELD_BATCH = 25_000
_COPY_BATCH_SIZE = 50_000

_ALLOWED_TABLES: frozenset[str] = frozenset({"free_numbers", "purchased_numbers"})

MISSING_RTU_CLIENT_LABEL = "Отсутствует в РТУ"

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

_PURCHASED_COPY_COLUMNS: tuple[str, ...] = _COPY_COLUMNS + ("client",)

_OPERATOR_COL_IDX = _COPY_COLUMNS.index("operator")
_SOURCE_COL_IDX = _COPY_COLUMNS.index("source")


def match_mintsifry_ranges_sweep(
    sorted_n10_ints: Sequence[int],
    sorted_ranges: Sequence[tuple[int, int, int, str | None, str | None]],
) -> dict[str, tuple[str | None, str | None]]:
    """O(N + M) two-pointer sweep matching each 10-digit number to its narrowest Mintsifry range.

    Equivalent to SQL `ORDER BY (full_to - full_from) ASC, id ASC LIMIT 1` per number.
    Each range tuple is `(range_id, full_from, full_to, operator, geography)` sorted by `full_from ASC`.
    """
    if not sorted_n10_ints or not sorted_ranges:
        return {}

    # active items: (span, range_id, full_to, operator, geography)
    active: list[tuple[int, int, int, str | None, str | None]] = []
    r_idx = 0
    r_len = len(sorted_ranges)
    nr_by_n10: dict[str, tuple[str | None, str | None]] = {}

    for n in sorted_n10_ints:
        while r_idx < r_len:
            rid, r_from, r_to, op, geo = sorted_ranges[r_idx]
            if r_from > n:
                break
            r_idx += 1
            if r_to >= n:
                active.append((r_to - r_from, rid, r_to, op, geo))

        if active:
            if len(active) == 1:
                if active[0][2] < n:
                    active.clear()
            else:
                active = [a for a in active if a[2] >= n]

        if active:
            best = active[0] if len(active) == 1 else min(active, key=lambda a: (a[0], a[1]))
            nr_by_n10[f"{n:010d}"] = (best[3], best[4])

    return nr_by_n10


async def _load_reference_indexes(
    conn: asyncpg.Connection,
    full_numbers: Sequence[str],
    on_progress: ProgressCallback | None = None,
) -> tuple[
    list[tuple[int, dict[str, Mapping[str, Any]]]],
    dict[tuple[int, str, str, str], tuple[str | None, str | None, int | None]],
    dict[str, tuple[str | None, str | None]],
    bool,
]:
    """Load Tariffs, Masks, and O(N + M) Mintsifry Numbering lookups for a set of full numbers."""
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
    mintsifry_has_rows = False
    has_nr = await conn.fetchval(
        "SELECT to_regclass('block_directories.numbering_resource') IS NOT NULL"
    )
    if has_nr:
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
    if mintsifry_has_rows and full_numbers:
        unique_n10_ints = sorted({int(num[1:]) for num in full_numbers if _RU_11_RE.match(num)})
        if unique_n10_ints:
            codes = sorted({f"{n:010d}"[:3] for n in unique_n10_ints})
            min_n = unique_n10_ints[0]
            max_n = unique_n10_ints[-1]

            if on_progress is not None:
                await on_progress(
                    "15%",
                    len(unique_n10_ints),
                    f"Загрузка диапазонов Минцифры для {len(codes)} кодов…",
                )

            range_rows = await conn.fetch(
                """
                SELECT id, full_from, full_to, operator, gar_territory
                FROM block_directories.numbering_resource
                WHERE code = ANY($1::text[])
                  AND full_from <= $2
                  AND full_to >= $3
                  AND NULLIF(BTRIM(operator), '') IS NOT NULL
                ORDER BY full_from ASC, (full_to - full_from) ASC, id ASC
                """,
                codes,
                max_n,
                min_n,
            )

            sorted_ranges: list[tuple[int, int, int, str | None, str | None]] = [
                (
                    int(r["id"]),
                    int(r["full_from"]),
                    int(r["full_to"]),
                    (r["operator"] or "").strip() or None,
                    (r["gar_territory"] or "").strip() or None,
                )
                for r in range_rows
            ]
            await asyncio.sleep(0)
            nr_by_n10 = match_mintsifry_ranges_sweep(unique_n10_ints, sorted_ranges)
            await asyncio.sleep(0)

            if on_progress is not None:
                await on_progress(
                    "30%",
                    len(unique_n10_ints),
                    f"Справочник Минцифры: сопоставлено {len(nr_by_n10)} из {len(unique_n10_ints)}",
                )

    return build_tariff_prefix_index(tariff_rows), build_masks_index(mask_rows), nr_by_n10, mintsifry_has_rows


async def _load_rtu_clients_lookup(
    conn: asyncpg.Connection,
    full_numbers: Sequence[str],
) -> tuple[dict[str, str], bool]:
    """Load `{endpoint_number: description}` from `block_rtu.equipment` (type=6) and whether RTU has terminal rows."""
    has_rtu = await conn.fetchval("SELECT to_regclass('block_rtu.equipment') IS NOT NULL")
    if not has_rtu:
        return {}, False

    rtu_has_rows = bool(
        await conn.fetchval(
            """
            SELECT EXISTS(
                SELECT 1
                FROM block_rtu.equipment
                WHERE equipment_type_code = 6
                  AND endpoint_number IS NOT NULL
                  AND BTRIM(endpoint_number) <> ''
                LIMIT 1
            )
            """
        )
    )
    if not rtu_has_rows or not full_numbers:
        return {}, rtu_has_rows

    unique_nums = sorted({num.strip() for num in full_numbers if num and num.strip()})
    if not unique_nums:
        return {}, rtu_has_rows

    rows = await conn.fetch(
        """
        SELECT DISTINCT ON (BTRIM(endpoint_number))
            BTRIM(endpoint_number) AS full_number,
            NULLIF(BTRIM(description), '') AS client
        FROM block_rtu.equipment
        WHERE equipment_type_code = 6
          AND endpoint_number IS NOT NULL
          AND BTRIM(endpoint_number) = ANY($1::text[])
        ORDER BY
            BTRIM(endpoint_number) ASC,
            enabled DESC,
            (NULLIF(BTRIM(description), '') IS NOT NULL) DESC,
            id ASC
        """,
        unique_nums,
    )
    clients_by_number: dict[str, str] = {}
    for r in rows:
        desc = (r["client"] or "").strip()
        if desc:
            clients_by_number[str(r["full_number"])] = desc
    return clients_by_number, True


def resolve_purchased_client(
    full_number: str,
    rtu_clients: Mapping[str, str],
    rtu_has_rows: bool,
) -> str | None:
    """Resolve `Клиент` for a purchased number from RTU equipment descriptions."""
    client = rtu_clients.get(full_number)
    if client:
        return client
    if rtu_has_rows:
        return MISSING_RTU_CLIENT_LABEL
    return None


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

    region = resolve_effective_region(city, region, geography)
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
            return {"saved": 0, "total": 0, "dropped_no_operator": 0}

        if on_progress is not None:
            await on_progress("10%", len(unique_items), "Загрузка справочников Тарификации, Масок и Минцифры…")

        tariffs_index, masks_index, nr_by_n10, mintsifry_has_rows = await _load_reference_indexes(
            conn,
            [it.full_number for it in unique_items],
            on_progress=on_progress,
        )

        is_purchased = table_name == "purchased_numbers"
        rtu_clients: dict[str, str] = {}
        rtu_has_rows = False
        if is_purchased:
            rtu_clients, rtu_has_rows = await _load_rtu_clients_lookup(
                conn,
                [it.full_number for it in unique_items],
            )
        copy_columns = _PURCHASED_COPY_COLUMNS if is_purchased else _COPY_COLUMNS

        drop_missing_operator = table_name == "free_numbers" and mintsifry_has_rows
        if table_name == "free_numbers" and not mintsifry_has_rows and unique_items:
            logger.warning(
                "block_directories.numbering_resource is empty; skipping missing-operator filter for %s (source=%r)",
                table_name,
                source_label,
            )

        records_by_key: dict[str, tuple[Any, ...]] = {}
        dropped_no_operator = 0
        total_items = len(unique_items)
        for start in range(0, total_items, _ENRICH_YIELD_BATCH):
            chunk = unique_items[start : start + _ENRICH_YIELD_BATCH]
            for it in chunk:
                rec = enrich_single_number(
                    source=source_label,
                    full_number=it.full_number,
                    purchase_price=it.purchase_price,
                    monthly_fee=it.monthly_fee,
                    tariffs_index=tariffs_index,
                    masks_index=masks_index,
                    nr_by_n10=nr_by_n10,
                )
                if drop_missing_operator and not rec[_OPERATOR_COL_IDX]:
                    dropped_no_operator += 1
                    continue
                if is_purchased:
                    rec = rec + (resolve_purchased_client(it.full_number, rtu_clients, rtu_has_rows),)
                records_by_key[str(rec[0])] = rec
            done = min(start + len(chunk), total_items)
            if on_progress is not None:
                pct = 30 + int(round((done / max(1, total_items)) * 55))
                await on_progress(
                    f"{pct}%",
                    done,
                    f"Разбор и подготовка: {done} из {total_items}",
                )
            await asyncio.sleep(0)

        records = list(records_by_key.values())
        if on_progress is not None:
            await on_progress("90%", len(records), f"Запись {len(records)} строк в базу данных…")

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
                for start in range(0, len(records), _COPY_BATCH_SIZE):
                    batch = records[start : start + _COPY_BATCH_SIZE]
                    await conn.copy_records_to_table(
                        table_name,
                        schema_name=NUMBERING_SCHEMA,
                        records=batch,
                        columns=copy_columns,
                    )
            total = int(
                await conn.fetchval(f"SELECT COUNT(*) FROM {NUMBERING_SCHEMA}.{table_name}") or 0
            )
        await conn.execute(f"ANALYZE {NUMBERING_SCHEMA}.{table_name}")

    logger.info(
        "Replaced %s rows in %s.%s for source=%r (dropped_no_operator=%d, table total=%d)",
        len(records),
        NUMBERING_SCHEMA,
        table_name,
        source_label,
        dropped_no_operator,
        total,
    )
    return {
        "saved": len(records),
        "total": total,
        "dropped_no_operator": dropped_no_operator,
    }


def _parse_delete_count(command_tag: str) -> int:
    try:
        return int(command_tag.split()[-1])
    except (ValueError, IndexError):
        return 0


async def delete_provider_numbers_in_db(
    pool: asyncpg.Pool,
    *,
    table_name: str,
    source_labels: Sequence[str],
) -> dict[str, Any]:
    """Atomically delete all rows for `source_labels` from `block_numbering.{table_name}`."""
    if table_name not in _ALLOWED_TABLES:
        raise ValueError(f"Unsupported numbering table: {table_name!r}")

    labels = sorted({s.strip() for s in source_labels if s and s.strip()})
    async with pool.acquire() as conn:
        has_table = await conn.fetchval(
            f"SELECT to_regclass('{NUMBERING_SCHEMA}.{table_name}') IS NOT NULL"
        )
        if not has_table:
            return {"deleted": 0, "total": 0, "deleted_by_source": {}}

        if not labels:
            total = int(
                await conn.fetchval(f"SELECT COUNT(*) FROM {NUMBERING_SCHEMA}.{table_name}") or 0
            )
            return {"deleted": 0, "total": total, "deleted_by_source": {}}

        async with conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1))",
                f"{NUMBERING_SCHEMA}.{table_name}",
            )
            count_rows = await conn.fetch(
                f"""
                SELECT source, COUNT(*) AS cnt
                FROM {NUMBERING_SCHEMA}.{table_name}
                WHERE source = ANY($1::text[])
                GROUP BY source
                """,
                labels,
            )
            deleted_by_source = {str(r["source"]): int(r["cnt"]) for r in count_rows}
            tag = await conn.execute(
                f"DELETE FROM {NUMBERING_SCHEMA}.{table_name} WHERE source = ANY($1::text[])",
                labels,
            )
            deleted = _parse_delete_count(tag)
            total = int(
                await conn.fetchval(f"SELECT COUNT(*) FROM {NUMBERING_SCHEMA}.{table_name}") or 0
            )
        if deleted > 0:
            await conn.execute(f"ANALYZE {NUMBERING_SCHEMA}.{table_name}")

    if deleted > 0:
        logger.info(
            "Deleted %d rows in %s.%s for disabled sources=%r (table total=%d)",
            deleted,
            NUMBERING_SCHEMA,
            table_name,
            labels,
            total,
        )
    return {
        "deleted": deleted,
        "total": total,
        "deleted_by_source": deleted_by_source,
    }


async def reenrich_numbering_table(
    pool: asyncpg.Pool,
    *,
    table_name: str,
    on_progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Re-run enrichment on all existing rows in `block_numbering.{table_name}` without calling external APIs."""
    if table_name not in _ALLOWED_TABLES:
        raise ValueError(f"Unsupported numbering table: {table_name!r}")

    async with pool.acquire() as conn:
        has_table = await conn.fetchval(
            f"SELECT to_regclass('{NUMBERING_SCHEMA}.{table_name}') IS NOT NULL"
        )
        if not has_table:
            return {"total": 0, "dropped_no_operator": 0, "dropped_by_source": {}}

        existing = await conn.fetch(
            f"""
            SELECT source, full_number, purchase_price, monthly_fee
            FROM {NUMBERING_SCHEMA}.{table_name}
            ORDER BY source ASC, full_number ASC
            """
        )
        if not existing:
            return {"total": 0, "dropped_no_operator": 0, "dropped_by_source": {}}

        if on_progress is not None:
            await on_progress(
                "10%",
                len(existing),
                "Загрузка справочников Тарификации, Масок и Минцифры…",
            )

        tariffs_index, masks_index, nr_by_n10, mintsifry_has_rows = await _load_reference_indexes(
            conn,
            [str(r["full_number"]) for r in existing],
            on_progress=on_progress,
        )

        is_purchased = table_name == "purchased_numbers"
        rtu_clients: dict[str, str] = {}
        rtu_has_rows = False
        if is_purchased:
            rtu_clients, rtu_has_rows = await _load_rtu_clients_lookup(
                conn,
                [str(r["full_number"]) for r in existing],
            )
        copy_columns = _PURCHASED_COPY_COLUMNS if is_purchased else _COPY_COLUMNS

        drop_missing_operator = table_name == "free_numbers" and mintsifry_has_rows
        if table_name == "free_numbers" and not mintsifry_has_rows:
            logger.warning(
                "block_directories.numbering_resource is empty; skipping missing-operator filter during reenrich of %s",
                table_name,
            )

        # Deduplicate by sort_key in case tariff numbering changed
        records_by_key: dict[str, tuple[Any, ...]] = {}
        dropped_no_operator = 0
        dropped_by_source: dict[str, int] = {}
        total_existing = len(existing)
        for start in range(0, total_existing, _ENRICH_YIELD_BATCH):
            chunk = existing[start : start + _ENRICH_YIELD_BATCH]
            for row in chunk:
                full_number = str(row["full_number"])
                rec = enrich_single_number(
                    source=str(row["source"]),
                    full_number=full_number,
                    purchase_price=row["purchase_price"],
                    monthly_fee=row["monthly_fee"],
                    tariffs_index=tariffs_index,
                    masks_index=masks_index,
                    nr_by_n10=nr_by_n10,
                )
                if drop_missing_operator and not rec[_OPERATOR_COL_IDX]:
                    dropped_no_operator += 1
                    src_key = str(rec[_SOURCE_COL_IDX])
                    dropped_by_source[src_key] = dropped_by_source.get(src_key, 0) + 1
                    continue
                if is_purchased:
                    rec = rec + (resolve_purchased_client(full_number, rtu_clients, rtu_has_rows),)
                records_by_key[str(rec[0])] = rec
            done = min(start + len(chunk), total_existing)
            if on_progress is not None:
                pct = 30 + int(round((done / max(1, total_existing)) * 55))
                await on_progress(
                    f"{pct}%",
                    done,
                    f"Пересчёт разбора: {done} из {total_existing}",
                )
            await asyncio.sleep(0)
        records = list(records_by_key.values())
        if on_progress is not None:
            await on_progress("90%", len(records), f"Запись {len(records)} строк в базу данных…")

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
                        columns=copy_columns,
                    )
        await conn.execute(f"ANALYZE {NUMBERING_SCHEMA}.{table_name}")

    logger.info(
        "Re-enriched %s.%s: total=%d, dropped_no_operator=%d",
        NUMBERING_SCHEMA,
        table_name,
        len(records),
        dropped_no_operator,
    )
    return {
        "total": len(records),
        "dropped_no_operator": dropped_no_operator,
        "dropped_by_source": dropped_by_source,
    }


async def refresh_purchased_clients_from_rtu(pool: asyncpg.Pool) -> dict[str, int]:
    """Refresh only `client` in `block_numbering.purchased_numbers` from `block_rtu.equipment`."""
    async with pool.acquire() as conn:
        has_purchased = await conn.fetchval(
            f"SELECT to_regclass('{NUMBERING_SCHEMA}.purchased_numbers') IS NOT NULL"
        )
        if not has_purchased:
            return {"total": 0, "updated": 0}

        async with conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1))",
                f"{NUMBERING_SCHEMA}.purchased_numbers",
            )
            total = int(
                await conn.fetchval(f"SELECT COUNT(*) FROM {NUMBERING_SCHEMA}.purchased_numbers") or 0
            )
            if total == 0:
                return {"total": 0, "updated": 0}

            has_rtu = await conn.fetchval("SELECT to_regclass('block_rtu.equipment') IS NOT NULL")
            rtu_has_rows = False
            if has_rtu:
                rtu_has_rows = bool(
                    await conn.fetchval(
                        """
                        SELECT EXISTS(
                            SELECT 1
                            FROM block_rtu.equipment
                            WHERE equipment_type_code = 6
                              AND endpoint_number IS NOT NULL
                              AND BTRIM(endpoint_number) <> ''
                            LIMIT 1
                        )
                        """
                    )
                )

            if not rtu_has_rows:
                updated_rows = await conn.fetch(
                    f"""
                    UPDATE {NUMBERING_SCHEMA}.purchased_numbers
                    SET client = NULL
                    WHERE client IS NOT NULL
                    RETURNING 1
                    """
                )
            else:
                updated_rows = await conn.fetch(
                    f"""
                    WITH rtu_clients AS (
                        SELECT DISTINCT ON (BTRIM(endpoint_number))
                            BTRIM(endpoint_number) AS full_number,
                            NULLIF(BTRIM(description), '') AS client
                        FROM block_rtu.equipment
                        WHERE equipment_type_code = 6
                          AND endpoint_number IS NOT NULL
                          AND BTRIM(endpoint_number) <> ''
                        ORDER BY
                            BTRIM(endpoint_number) ASC,
                            enabled DESC,
                            (NULLIF(BTRIM(description), '') IS NOT NULL) DESC,
                            id ASC
                    ),
                    desired AS (
                        SELECT
                            p.sort_key,
                            COALESCE(r.client, $1::text) AS client
                        FROM {NUMBERING_SCHEMA}.purchased_numbers AS p
                        LEFT JOIN rtu_clients AS r
                          ON r.full_number = p.full_number
                    )
                    UPDATE {NUMBERING_SCHEMA}.purchased_numbers AS p
                    SET client = d.client
                    FROM desired AS d
                    WHERE p.sort_key = d.sort_key
                      AND p.client IS DISTINCT FROM d.client
                    RETURNING 1
                    """,
                    MISSING_RTU_CLIENT_LABEL,
                )
            updated = len(updated_rows)
        if updated > 0:
            await conn.execute(f"ANALYZE {NUMBERING_SCHEMA}.purchased_numbers")

    if updated > 0:
        logger.info(
            "Refreshed %s.purchased_numbers.client from RTU: updated=%d, total=%d",
            NUMBERING_SCHEMA,
            updated,
            total,
        )
    return {"total": total, "updated": updated}
