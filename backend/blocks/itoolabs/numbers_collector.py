from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

import asyncpg
import httpx

from app.core.block_contract import CollectorContext
from app.db import BLOCK_UPDATED_CHANNEL
from blocks.itoolabs.client import ItooLabsBossClient, load_itoolabs_config
from blocks.itoolabs.domains_collector import resolve_named_values

logger = logging.getLogger("oss.itoolabs.numbers")

ITOOLABS_NUMBERS_BLOCK_ID = "itoolabs_numbers"
_NUMBERS_LOCK_KEY = "block_itoolabs.numbers"
MISSING_IN_RTU_LABEL = "Нет в РТУ"

NUMBER_STATUS_ACTIVE = "Активен"
NUMBER_STATUS_FREE = "Свободен"
NUMBER_STATUS_DISABLED = "Выключен"
NUMBER_STATUS_BLOCKED = "Заблокирован"
NUMBER_STATUS_FULL_BLOCK = "Полная блокировка"

BLOCKED_NO = "Нет"
BLOCKED_YES = "Да"
BLOCKED_ALL = "Полная (all)"

_COPY_COLUMNS: tuple[str, ...] = (
    "row_key",
    "telnum",
    "domain",
    "client",
    "status",
    "gateways",
    "location",
    "main_phone",
    "is_fmc",
    "is_local",
)


def _clean_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _clean_bool(val: Any) -> bool | None:
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    s = _clean_str(val)
    if s is None:
        return None
    low = s.lower()
    if low in ("true", "1", "yes", "да"):
        return True
    if low in ("false", "0", "no", "нет"):
        return False
    return None


def normalize_blocked_status(raw: Any) -> str | None:
    """Normalize iTooLabs `blocked` field (`boolean | string`, including `'all'`)."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return BLOCKED_YES if raw else BLOCKED_NO
    s = _clean_str(raw)
    if s is None:
        return None
    low = s.lower()
    if low == "all":
        return BLOCKED_ALL
    if low in ("false", "0", "no", "none", "нет"):
        return BLOCKED_NO
    if low in ("true", "1", "yes", "да"):
        return BLOCKED_YES
    return s


def resolve_number_status(
    *,
    domain: str | None,
    disabled: bool | None,
    blocked_status: str | None,
) -> str:
    if not domain:
        return NUMBER_STATUS_FREE
    if blocked_status == BLOCKED_ALL:
        return NUMBER_STATUS_FULL_BLOCK
    if blocked_status is not None and blocked_status != BLOCKED_NO:
        return NUMBER_STATUS_BLOCKED
    if disabled is True:
        return NUMBER_STATUS_DISABLED
    return NUMBER_STATUS_ACTIVE


def transform_number_record(
    *,
    telnum: str,
    domain: str | None,
    client_name: str | None,
    global_info: Mapping[str, Any] | None,
    domain_info: Mapping[str, Any] | None,
    gateways_map: Mapping[str, str] | None = None,
) -> tuple[Any, ...]:
    """Combine global `/telnums/{telnum}` and domain `/domains/{domain}/telnums/{telnum}` details."""
    clean_num = telnum.strip()
    clean_domain = _clean_str(domain)
    g_info = global_info if isinstance(global_info, Mapping) else {}
    d_info = domain_info if isinstance(domain_info, Mapping) else {}

    disabled = _clean_bool(d_info.get("disabled"))
    blocked_status = normalize_blocked_status(d_info.get("blocked"))
    status = resolve_number_status(
        domain=clean_domain,
        disabled=disabled,
        blocked_status=blocked_status,
    )

    row_key = f"{clean_num}|{clean_domain or ''}"

    return (
        row_key,
        clean_num,
        clean_domain,
        _clean_str(client_name),
        status,
        resolve_named_values(g_info.get("gateways"), gateways_map or {}),
        _clean_str(d_info.get("location")),
        _clean_bool(d_info.get("mainPhone")),
        _clean_bool(g_info.get("isFmc")),
        _clean_bool(d_info.get("local")),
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


async def _refresh_itoolabs_missing_in_rtu_in_tx(conn: asyncpg.Connection) -> tuple[int, int]:
    """Update `block_itoolabs.numbers.missing_in_rtu` from `block_rtu.equipment` inside a locked tx.

    When `block_rtu.equipment` has terminal equipment rows (`equipment_type_code = 6`), every VPBX
    number not found in RTU equipment receives `'Нет в РТУ'`, and matched numbers get `NULL`.
    When `block_rtu.equipment` is absent or empty, clears `missing_in_rtu` to `NULL` so rows are
    never falsely flagged before RTU equipment is synced.
    """
    has_numbers = bool(
        await conn.fetchval("SELECT to_regclass('block_itoolabs.numbers') IS NOT NULL")
    )
    if not has_numbers:
        return 0, 0

    total = int(await conn.fetchval("SELECT COUNT(*) FROM block_itoolabs.numbers") or 0)
    if total == 0:
        return 0, 0

    has_rtu_eq = bool(
        await conn.fetchval("SELECT to_regclass('block_rtu.equipment') IS NOT NULL")
    )
    rtu_has_endpoints = False
    if has_rtu_eq:
        rtu_has_endpoints = bool(
            await conn.fetchval(
                """
                SELECT EXISTS(
                    SELECT 1
                    FROM block_rtu.equipment
                    WHERE equipment_type_code = 6
                      AND NULLIF(BTRIM(endpoint_number), '') IS NOT NULL
                    LIMIT 1
                )
                """
            )
        )

    if not rtu_has_endpoints:
        tag = await conn.execute(
            """
            UPDATE block_itoolabs.numbers
            SET missing_in_rtu = NULL
            WHERE missing_in_rtu IS NOT NULL
            """
        )
        try:
            updated = int(tag.split()[-1])
        except (ValueError, IndexError):
            updated = 0
        return updated, total

    rtu_norm = _sql_norm_phone_expr("endpoint_number")
    itl_norm = _sql_norm_phone_expr("n.telnum")
    tag = await conn.execute(
        f"""
        WITH rtu_nums AS (
            SELECT DISTINCT {rtu_norm} AS norm_number
            FROM block_rtu.equipment
            WHERE equipment_type_code = 6
              AND NULLIF(BTRIM(endpoint_number), '') IS NOT NULL
        ),
        computed AS (
            SELECT
                n.row_key,
                CASE
                    WHEN r.norm_number IS NOT NULL THEN NULL
                    ELSE $1::text
                END AS next_missing_in_rtu
            FROM block_itoolabs.numbers AS n
            LEFT JOIN rtu_nums AS r
                ON r.norm_number = ({itl_norm})
        )
        UPDATE block_itoolabs.numbers AS n
        SET missing_in_rtu = c.next_missing_in_rtu
        FROM computed AS c
        WHERE n.row_key = c.row_key
          AND n.missing_in_rtu IS DISTINCT FROM c.next_missing_in_rtu
        """,
        MISSING_IN_RTU_LABEL,
    )
    try:
        updated = int(tag.split()[-1])
    except (ValueError, IndexError):
        updated = 0
    return updated, total


async def refresh_itoolabs_numbers_missing_in_rtu(pool: asyncpg.Pool) -> dict[str, int]:
    """Recompute `block_itoolabs.numbers.missing_in_rtu` against current RTU equipment."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", _NUMBERS_LOCK_KEY)
            updated, total = await _refresh_itoolabs_missing_in_rtu_in_tx(conn)
        if updated > 0:
            await conn.execute("ANALYZE block_itoolabs.numbers")
    return {"updated": updated, "total": total}


async def _notify_itoolabs_numbers_state(
    pool: asyncpg.Pool,
    *,
    row_count_estimate: int,
) -> int:
    now = datetime.now(timezone.utc)
    async with pool.acquire() as conn:
        async with conn.transaction():
            version: int = await conn.fetchval(
                """
                INSERT INTO core.block_state (
                    block_id, data_version, sync_status, last_synced_at, last_error, row_count_estimate, updated_at
                )
                VALUES ($1, 1, 'ok', $2, NULL, $3, $2)
                ON CONFLICT (block_id) DO UPDATE SET
                    data_version = core.block_state.data_version + 1,
                    sync_status = CASE
                        WHEN core.block_state.sync_status = 'running' THEN 'running'
                        ELSE 'ok'
                    END,
                    last_synced_at = CASE
                        WHEN core.block_state.sync_status = 'running' THEN core.block_state.last_synced_at
                        ELSE $2
                    END,
                    last_error = CASE
                        WHEN core.block_state.sync_status = 'running' THEN core.block_state.last_error
                        ELSE NULL
                    END,
                    row_count_estimate = $3,
                    updated_at = $2
                RETURNING data_version
                """,
                ITOOLABS_NUMBERS_BLOCK_ID,
                now,
                row_count_estimate,
            )
            payload = json.dumps(
                {
                    "block_id": ITOOLABS_NUMBERS_BLOCK_ID,
                    "version": version,
                    "sync_status": "ok",
                    "last_error": None,
                    "ts": now.isoformat(),
                }
            )
            await conn.execute("SELECT pg_notify($1, $2)", BLOCK_UPDATED_CHANNEL, payload)
    return version


async def refresh_itoolabs_numbers_missing_in_rtu_and_notify(
    pool: asyncpg.Pool,
) -> dict[str, int]:
    """Refresh `block_itoolabs.numbers.missing_in_rtu` after RTU equipment changes and push SSE."""
    stats = await refresh_itoolabs_numbers_missing_in_rtu(pool)
    if stats["updated"] > 0:
        await _notify_itoolabs_numbers_state(
            pool,
            row_count_estimate=stats["total"],
        )
        logger.info(
            "Updated block_itoolabs.numbers.missing_in_rtu: updated=%d, total=%d",
            stats["updated"],
            stats["total"],
        )
    return stats


async def startup_refresh_itoolabs_numbers_missing_in_rtu(pool: asyncpg.Pool) -> int | None:
    stats = await refresh_itoolabs_numbers_missing_in_rtu_and_notify(pool)
    return stats["total"] if stats["updated"] > 0 else None


async def load_itoolabs_numbers_into_db(
    pool: asyncpg.Pool,
    *,
    records: Sequence[tuple[Any, ...]],
) -> int:
    """Atomically replace `block_itoolabs.numbers` inside a transaction and mark numbers missing in RTU."""
    sorted_records = sorted(records, key=lambda r: (str(r[1]), str(r[2] or "").lower()))
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", _NUMBERS_LOCK_KEY)
            await conn.execute("DELETE FROM block_itoolabs.numbers")
            if sorted_records:
                await conn.copy_records_to_table(
                    "numbers",
                    schema_name="block_itoolabs",
                    records=sorted_records,
                    columns=_COPY_COLUMNS,
                )
                await _refresh_itoolabs_missing_in_rtu_in_tx(conn)
        await conn.execute("ANALYZE block_itoolabs.numbers")
    return len(sorted_records)


async def collect_itoolabs_numbers(
    ctx: CollectorContext,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """Strictly read-only collector loading VPBX phone numbers from iTooLabs BOSS REST API.

    Combines:
    1. Global pool (`GET /telnums` + `GET /telnums/{telnum}`), including free unassigned numbers.
    2. Per-domain numbers (`GET /domains/{domain}/telnums`) for all non-system domains so
       external-operator numbers (`local: true`) are also captured.
    3. Per-domain number details (`GET /domains/{domain}/telnums/{telnum}`).
    Numbers allocated exclusively to system domains (`sysdomain: true`) are excluded.
    """
    cfg = await load_itoolabs_config(ctx.pool)

    async with ItooLabsBossClient(cfg, transport=transport) as client:
        raw_global_telnums, raw_all_domains, gateways_map = await asyncio.gather(
            client.list_telnums(),
            client.list_domains(),
            client.list_gateways_map(),
        )
        global_telnums = list(dict.fromkeys(raw_global_telnums))
        all_domains = list(dict.fromkeys(raw_all_domains))

        sem = asyncio.Semaphore(cfg.max_concurrency)

        # 1. Inspect domains to filter out sysdomain=true and gather client names
        system_domains: set[str] = set()
        non_system_domains: list[str] = []
        client_by_domain: dict[str, str | None] = {}

        async def _inspect_domain(dom: str) -> None:
            async with sem:
                info = await client.get_domain(dom)
                if info is None:
                    return
                if bool(info.get("sysdomain")):
                    system_domains.add(dom)
                    return
                non_system_domains.append(dom)
                client_by_domain[dom] = _clean_str(info.get("client"))

        await asyncio.gather(*(_inspect_domain(d) for d in all_domains))

        # 2. Fetch global telnum metadata (`gateways`, `allocatedTo`, `isFmc`)
        global_info_by_num: dict[str, dict[str, Any]] = {}

        async def _fetch_global_telnum(num: str) -> None:
            async with sem:
                info = await client.get_telnum(num)
                if info is not None:
                    global_info_by_num[num] = info

        await asyncio.gather(*(_fetch_global_telnum(n) for n in global_telnums))

        # 3. Fetch per-domain telnum lists for all non-system domains
        domain_telnums_map: dict[str, list[str]] = {}

        async def _fetch_domain_telnums(dom: str) -> None:
            async with sem:
                nums = await client.list_domain_telnums(dom)
                domain_telnums_map[dom] = nums

        await asyncio.gather(*(_fetch_domain_telnums(d) for d in non_system_domains))

        # 4. Build unified `(telnum, domain)` pairs (excluding system domains)
        pairs: dict[tuple[str, str | None], None] = {}
        for num in global_telnums:
            clean_num = _clean_str(num)
            if not clean_num:
                continue
            g_info = global_info_by_num.get(num) or {}
            allocated = _clean_str(g_info.get("allocatedTo"))
            if allocated and allocated in system_domains:
                continue
            pairs[(clean_num, allocated)] = None

        for dom, nums in domain_telnums_map.items():
            clean_dom = _clean_str(dom)
            if not clean_dom:
                continue
            for num in nums:
                clean_num = _clean_str(num)
                if not clean_num:
                    continue
                pairs[(clean_num, clean_dom)] = None

        # 5. Fetch per-domain number details for all assigned numbers
        async def _build_record(num: str, dom: str | None) -> tuple[Any, ...]:
            domain_detail: dict[str, Any] | None = None
            if dom:
                async with sem:
                    domain_detail = await client.get_domain_telnum(dom, num)
            return transform_number_record(
                telnum=num,
                domain=dom,
                client_name=client_by_domain.get(dom) if dom else None,
                global_info=global_info_by_num.get(num),
                domain_info=domain_detail,
                gateways_map=gateways_map,
            )

        raw_records = await asyncio.gather(*(_build_record(num, dom) for num, dom in pairs))

    dedup_by_key: dict[str, tuple[Any, ...]] = {}
    for rec in raw_records:
        dedup_by_key[str(rec[0])] = rec
    records = list(dedup_by_key.values())

    loaded = await load_itoolabs_numbers_into_db(ctx.pool, records=records)
    logger.info(
        "Loaded %d iTooLabs VPBX numbers (global pool: %d, non-system domains: %d)",
        loaded,
        len(global_telnums),
        len(non_system_domains),
    )

    try:
        from blocks.management.rtu_descriptions_service import (
            rebuild_rtu_descriptions_and_notify,
        )

        await rebuild_rtu_descriptions_and_notify(ctx.pool)
    except Exception:  # noqa: BLE001
        logger.warning(
            "Downstream rebuild of block_management.rtu_descriptions failed after iTooLabs numbers sync",
            exc_info=True,
        )

    return loaded
