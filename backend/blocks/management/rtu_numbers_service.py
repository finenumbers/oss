from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

import asyncpg

from app.core.block_contract import CollectorContext
from app.db import BLOCK_UPDATED_CHANNEL
from blocks.variables.masks_service import MASK_LETTERS

logger = logging.getLogger("oss.management.rtu_numbers")

_RTU_NUMBERS_LOCK_KEY = "block_management.rtu_numbers"
_RU_11_RE = re.compile(r"^7\d{10}$")
_DIGITS_ONLY_RE = re.compile(r"^\d+$")
_NON_DIGITS_RE = re.compile(r"\D+")
_WHITESPACE_RE = re.compile(r"\s+")
_COMMA_SPACE_RE = re.compile(r"\s*,\s*")
_MOBILE_RF_CITY_KEY = "мобильные рф"
MISSING_MINTSIFRY_LABEL = "Нет в реестре МинЦифры"
_MOBILE_RF_REGION_REPLACEMENTS: dict[str, str] = {
    "московская область, город москва": "Московская область",
    "город москва, московская область": "Московская область",
    "ленинградская область, город санкт-петербург": "Ленинградская область",
    "город санкт-петербург, ленинградская область": "Ленинградская область",
}

_COPY_COLUMNS: tuple[str, ...] = (
    "sort_key",
    "equipment_id",
    "full_number",
    "city",
    "region",
    "abc",
    "local_number",
    "client",
    "channels",
    "mask",
    "mask_type",
    "sale_price",
    "premium_price",
    "operator",
    "geography",
    "equipment_name",
    "status",
)

MaskLookupValue = tuple[str | None, str | None, int | None]


def format_local_number_dashes(digits: str) -> str:
    """Format local phone digits with standard Russian dashes: 7 -> XXX-XX-XX, 6 -> XX-XX-XX, 5 -> X-XX-XX."""
    clean = digits.strip()
    if not _DIGITS_ONLY_RE.match(clean):
        return clean
    length = len(clean)
    if length == 7:
        return f"{clean[:3]}-{clean[3:5]}-{clean[5:7]}"
    if length == 6:
        return f"{clean[:2]}-{clean[2:4]}-{clean[4:6]}"
    if length == 5:
        return f"{clean[:1]}-{clean[1:3]}-{clean[3:5]}"
    if length == 4:
        return f"{clean[:2]}-{clean[2:4]}"
    return clean


def compute_canonical_mask(digits: str | None) -> str | None:
    """Compute canonical mask (`0` literal + `X,Y,Z,A,B,C,D` by order of first appearance)."""
    if not digits:
        return None
    clean = digits.strip()
    if not clean or not _DIGITS_ONLY_RE.match(clean):
        return None
    mapping: dict[str, str] = {}
    out: list[str] = []
    for ch in clean:
        if ch == "0":
            out.append("0")
            continue
        letter = mapping.get(ch)
        if letter is None:
            if len(mapping) >= len(MASK_LETTERS):
                return None
            letter = MASK_LETTERS[len(mapping)]
            mapping[ch] = letter
        out.append(letter)
    return "".join(out)


def map_tariff_type_to_mask_category(tariff_type: str | None) -> str | None:
    """Map `block_variables.tariffs.tariff_type` to `block_variables.masks.category`."""
    if not tariff_type:
        return None
    norm = tariff_type.strip().lower()
    if norm in ("междугородный", "городской"):
        return "Городской"
    if norm == "мобильный":
        return "Мобильный"
    if norm == "бесплатный вызов":
        return "Бесплатный вызов"
    return None


def resolve_tariff_city_region(
    direction: str | None,
    region: str | None,
) -> tuple[str | None, str | None]:
    """Resolve (Город, Регион) from a tariff row.

    - City/mobile/800 rows have both `direction` and `region` populated -> `(direction, region)`.
    - Regional fallback rows have `region IS NULL` and `direction` holding the region name -> `(None, direction)`.
    """
    clean_dir = (direction or "").strip() or None
    clean_reg = (region or "").strip() or None
    if clean_reg is not None:
        return clean_dir, clean_reg
    if clean_dir is not None:
        return None, clean_dir
    return None, None


def _normalize_mobile_region_key(value: str) -> str:
    collapsed = _WHITESPACE_RE.sub(" ", value.strip())
    return _COMMA_SPACE_RE.sub(", ", collapsed).casefold()


def resolve_effective_region(
    city: str | None,
    region: str | None,
    geography: str | None,
) -> str | None:
    """For numbers with Город = 'Мобильные РФ', populate Регион from Mintsifry География
    with regional normalization for combined Moscow/MO and SPb/LO values.
    """
    if (city or "").strip().casefold() == _MOBILE_RF_CITY_KEY:
        clean_geo = (geography or "").strip()
        if clean_geo:
            return _MOBILE_RF_REGION_REPLACEMENTS.get(
                _normalize_mobile_region_key(clean_geo),
                clean_geo,
            )
    return region


def format_abc_and_local(
    endpoint_number: str,
    numbering: int | None,
    tariff_type: str | None,
) -> tuple[str | None, str | None, str | None, str | None]:
    """Split an endpoint number into `(abc_formatted, local_digits, local_formatted, bare_code)`.

    For Russian 11-digit numbers (`7` + 10 digits) and local length `numbering` (5, 6, or 7):
    - `code_len = 10 - numbering` (3 for 7-digit, 4 for 6-digit, 5 for 5-digit)
    - `abc_formatted = f"+7 ({digits[1 : 1 + code_len]})"`
    - `local_digits = digits[1 + code_len :]`
    - `local_formatted = format_local_number_dashes(local_digits)`
    """
    clean = endpoint_number.strip()
    if not clean:
        return None, None, None, None

    eff_numbering = numbering
    if eff_numbering is None and tariff_type and tariff_type.strip().lower() == "бесплатный вызов":
        eff_numbering = 7

    if _RU_11_RE.match(clean):
        if eff_numbering is not None and 1 <= eff_numbering <= 9:
            code_len = 10 - eff_numbering
        else:
            code_len = 3
        bare_code = clean[1 : 1 + code_len]
        local_digits = clean[1 + code_len :]
        return (
            f"+7 ({bare_code})",
            local_digits,
            format_local_number_dashes(local_digits),
            bare_code,
        )

    return None, clean, clean, None


def match_tariff_prefix(
    endpoint_number: str,
    tariffs_by_len: Sequence[tuple[int, dict[str, Mapping[str, Any]]]],
) -> Mapping[str, Any] | None:
    """Longest-prefix match of `endpoint_number` against pre-indexed tariffs."""
    n_len = len(endpoint_number)
    for prefix_len, bucket in tariffs_by_len:
        if prefix_len <= n_len:
            hit = bucket.get(endpoint_number[:prefix_len])
            if hit is not None:
                return hit
    return None


def build_tariff_prefix_index(
    tariff_rows: Sequence[Mapping[str, Any]],
) -> list[tuple[int, dict[str, Mapping[str, Any]]]]:
    """Group tariffs by prefix length descending (first row by id wins on duplicate prefix)."""
    buckets: dict[int, dict[str, Mapping[str, Any]]] = {}
    for row in tariff_rows:
        abc = str(row["abc"] or "").strip()
        if not abc:
            continue
        bucket = buckets.setdefault(len(abc), {})
        if abc not in bucket:
            bucket[abc] = row
    return sorted(buckets.items(), key=lambda item: item[0], reverse=True)


def build_masks_index(
    mask_rows: Sequence[Mapping[str, Any]],
) -> dict[tuple[int, str, str, str], MaskLookupValue]:
    """Index `block_variables.masks` by `(digits, category, normalized_abc, mask)`.

    Stores both trimmed text and digits-only form for non-empty `abc` overrides so
    overrides written as `+7 (383)`, `7383`, `383`, or `73832` all match cleanly.
    """
    idx: dict[tuple[int, str, str, str], MaskLookupValue] = {}
    for row in mask_rows:
        digits = int(row["digits"])
        category = str(row["category"]).strip()
        mask = str(row["mask"]).strip().upper()
        val: MaskLookupValue = (
            row["mask_type"],
            row["purchase_price"],
            int(row["premium_price"]) if row["premium_price"] is not None else None,
        )
        raw_abc = (row["abc"] or "").strip() if row["abc"] is not None else ""
        idx[(digits, category, raw_abc, mask)] = val
        if raw_abc:
            abc_digits = _NON_DIGITS_RE.sub("", raw_abc)
            if abc_digits and abc_digits != raw_abc:
                idx.setdefault((digits, category, abc_digits, mask), val)
    return idx


def lookup_mask_pricing(
    masks_index: Mapping[tuple[int, str, str, str], MaskLookupValue],
    *,
    digits: int | None,
    category: str | None,
    mask: str | None,
    tariff_abc: str | None,
    abc_formatted: str | None,
    bare_code: str | None,
) -> MaskLookupValue:
    """Resolve `(Тип, Продажа, Премиум)` preferring ABC-specific overrides over base rows."""
    if not digits or not category or not mask:
        return None, None, None

    candidates: list[str] = []
    for cand in (
        tariff_abc,
        abc_formatted,
        f"7{bare_code}" if bare_code else None,
        bare_code,
        "",
    ):
        if cand is not None and cand not in candidates:
            candidates.append(cand)

    for abc_key in candidates:
        hit = masks_index.get((digits, category, abc_key, mask))
        if hit is not None:
            return hit
    return None, None, None


async def rebuild_rtu_numbers(pool: asyncpg.Pool) -> dict[str, int]:
    """Rebuild `block_management.rtu_numbers` from RTU equipment, Tariffs, Masks, and Numbering."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", _RTU_NUMBERS_LOCK_KEY)

            has_mgmt = await conn.fetchval("SELECT to_regclass('block_management.rtu_numbers') IS NOT NULL")
            if not has_mgmt:
                return {"total": 0}

            has_rtu = await conn.fetchval("SELECT to_regclass('block_rtu.equipment') IS NOT NULL")
            if not has_rtu:
                return {"total": 0}

            eq_rows = await conn.fetch(
                """
                SELECT
                    id,
                    enabled,
                    name,
                    NULLIF(BTRIM(description), '') AS description,
                    BTRIM(endpoint_number) AS endpoint_number,
                    dst_capacity
                FROM block_rtu.equipment
                WHERE equipment_type_code = 6
                  AND endpoint_number IS NOT NULL
                  AND BTRIM(endpoint_number) <> ''
                ORDER BY BTRIM(endpoint_number) ASC, id ASC
                """
            )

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

            # Single indexed batched lookup against block_directories.numbering_resource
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
            if mintsifry_has_rows and eq_rows:
                unique_n10 = sorted(
                    {
                        str(r["endpoint_number"])[1:]
                        for r in eq_rows
                        if _RU_11_RE.match(str(r["endpoint_number"]))
                    }
                )
                if unique_n10:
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
                              AND NULLIF(BTRIM(operator), '') IS NOT NULL
                            ORDER BY (full_to - full_from) ASC, id ASC
                            LIMIT 1
                        ) AS nr ON TRUE
                        """,
                        unique_n10,
                    )
                    for nr in nr_rows:
                        op = (nr["operator"] or "").strip() or None
                        geo = (nr["gar_territory"] or "").strip() or None
                        nr_by_n10[str(nr["n10"])] = (op, geo)

            tariffs_index = build_tariff_prefix_index(tariff_rows)
            masks_index = build_masks_index(mask_rows)

            records: list[tuple[Any, ...]] = []
            for eq in eq_rows:
                eq_id = int(eq["id"])
                full_number = str(eq["endpoint_number"])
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
                if mintsifry_has_rows and not operator:
                    operator = MISSING_MINTSIFRY_LABEL
                    geography = MISSING_MINTSIFRY_LABEL
                status = "Активно" if bool(eq["enabled"]) else "Неактивно"
                sort_key = f"{abc_formatted or ''}|{local_digits or full_number}|{eq_id:010d}"

                records.append(
                    (
                        sort_key,
                        eq_id,
                        full_number,
                        city,
                        region,
                        abc_formatted,
                        local_formatted,
                        eq["description"],
                        int(eq["dst_capacity"]) if eq["dst_capacity"] is not None else None,
                        mask,
                        mask_type,
                        sale_price,
                        premium_price,
                        operator,
                        geography,
                        str(eq["name"]),
                        status,
                    )
                )

            await conn.execute("DELETE FROM block_management.rtu_numbers")
            if records:
                await conn.copy_records_to_table(
                    "rtu_numbers",
                    schema_name="block_management",
                    records=records,
                    columns=_COPY_COLUMNS,
                )
        await conn.execute("ANALYZE block_management.rtu_numbers")

    logger.info("Rebuilt block_management.rtu_numbers: total=%d", len(records))
    return {"total": len(records)}


async def startup_rebuild_rtu_numbers(pool: asyncpg.Pool) -> int | None:
    stats = await rebuild_rtu_numbers(pool)
    return stats["total"]


async def rebuild_rtu_numbers_and_notify(pool: asyncpg.Pool) -> dict[str, int] | None:
    """Rebuild `block_management.rtu_numbers` after upstream table changes and broadcast SSE."""
    async with pool.acquire() as conn:
        has_table = await conn.fetchval(
            "SELECT to_regclass('block_management.rtu_numbers') IS NOT NULL"
        )
        if not has_table:
            return None

    stats = await rebuild_rtu_numbers(pool)
    now = datetime.now(timezone.utc)
    async with pool.acquire() as conn:
        async with conn.transaction():
            version: int = await conn.fetchval(
                """
                INSERT INTO core.block_state (
                    block_id, data_version, sync_status, last_synced_at, last_error, row_count_estimate, updated_at
                )
                VALUES ('management_rtu_numbers', 1, 'ok', $1, NULL, $2, $1)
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
                    "block_id": "management_rtu_numbers",
                    "version": version,
                    "sync_status": "ok",
                    "last_error": None,
                    "ts": now.isoformat(),
                }
            )
            await conn.execute("SELECT pg_notify($1, $2)", BLOCK_UPDATED_CHANNEL, payload)

    try:
        from blocks.management.rtu_descriptions_service import (
            rebuild_rtu_descriptions_and_notify,
        )

        await rebuild_rtu_descriptions_and_notify(pool)
    except Exception:  # noqa: BLE001
        logger.warning(
            "Downstream rebuild of block_management.rtu_descriptions failed",
            exc_info=True,
        )
    return stats


async def handle_refresh_rtu_numbers_action(
    _payload: dict[str, Any],
    ctx: CollectorContext,
) -> dict[str, Any]:
    stats = await rebuild_rtu_numbers(ctx.pool)
    await ctx.notify_updated(
        sync_status="ok",
        row_count_estimate=stats["total"],
        last_error=None,
    )
    try:
        from blocks.management.rtu_descriptions_service import (
            rebuild_rtu_descriptions_and_notify,
        )

        await rebuild_rtu_descriptions_and_notify(ctx.pool)
    except Exception:  # noqa: BLE001
        logger.warning(
            "Downstream rebuild of block_management.rtu_descriptions failed after manual refresh",
            exc_info=True,
        )
    return stats
