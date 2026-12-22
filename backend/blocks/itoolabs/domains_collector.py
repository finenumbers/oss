from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

import asyncpg
import httpx

from app.core.block_contract import CollectorContext
from blocks.itoolabs.client import ItooLabsBossClient, load_itoolabs_config

logger = logging.getLogger("oss.itoolabs.domains")

_DOMAINS_LOCK_KEY = "block_itoolabs.domains"

STATUS_ACTIVE = "Активен"
STATUS_FROZEN = "Заморожен"
STATUS_DISABLED = "Отключён"

_COPY_COLUMNS: tuple[str, ...] = (
    "name",
    "client",
    "status",
    "telnums_count",
    "accounts_count",
    "accounts_limit",
    "group_count",
    "ext_digits",
    "route",
    "dialplan",
    "record_expiration_days",
    "created_at",
)


def _clean_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _clean_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if math.isfinite(val) else None
    s = _clean_str(val)
    if s is None:
        return None
    try:
        f = float(s)
        if not math.isfinite(f):
            return None
        return int(f)
    except (ValueError, OverflowError):
        return None


def _parse_unix_timestamp(val: Any) -> datetime | None:
    """Convert Unix timestamp (seconds or milliseconds, > 0) into UTC datetime."""
    if val is None or isinstance(val, bool):
        return None
    try:
        ts = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(ts) or ts <= 0:
        return None
    if ts > 1e11:
        ts /= 1000.0
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def resolve_named_values(val: Any, lookup_map: Mapping[str, str]) -> str | None:
    """Resolve a single ID or list of IDs into comma-separated human-readable names."""
    if val is None:
        return None
    raw_items: list[str] = []
    if isinstance(val, str):
        s = _clean_str(val)
        if s:
            raw_items.append(s)
    elif isinstance(val, Sequence):
        for item in val:
            s = _clean_str(item)
            if s:
                raw_items.append(s)
    else:
        s = _clean_str(val)
        if s:
            raw_items.append(s)

    if not raw_items:
        return None

    resolved: list[str] = []
    for item in raw_items:
        label = lookup_map.get(item, item)
        if label not in resolved:
            resolved.append(label)
    return ", ".join(resolved)


def resolve_domain_status(
    info: Mapping[str, Any],
    stat: Mapping[str, Any] | None = None,
) -> str:
    """Derive human-readable domain status from `frozen` and `/stat.state`."""
    stat_state = stat.get("state") if isinstance(stat, Mapping) else None
    if isinstance(stat_state, bool) and not stat_state:
        return STATUS_DISABLED
    if bool(info.get("frozen")):
        return STATUS_FROZEN
    return STATUS_ACTIVE


def transform_domain_record(
    domain_name: str,
    info: Mapping[str, Any],
    stat: Mapping[str, Any] | None,
    *,
    routes_map: Mapping[str, str] | None = None,
    dialplans_map: Mapping[str, str] | None = None,
) -> tuple[Any, ...] | None:
    """Transform `/domains/{domain}` + `/domains/{domain}/stat` into a DB tuple.

    Returns `None` for system domains (`sysdomain: true`), which are excluded from display.
    """
    if bool(info.get("sysdomain")):
        return None

    name = _clean_str(info.get("name")) or _clean_str(domain_name)
    if not name:
        return None

    stat_obj = stat if isinstance(stat, Mapping) else {}
    routes_lookup = routes_map or {}
    dialplans_lookup = dialplans_map or {}

    status = resolve_domain_status(info, stat_obj)
    accounts_count = _clean_int(info.get("accountsCount"))
    if accounts_count is None:
        accounts_count = _clean_int(stat_obj.get("accountsCount"))
    accounts_limit = _clean_int(info.get("accountsLimit"))
    if accounts_limit is None:
        accounts_limit = _clean_int(stat_obj.get("accountsLimit"))

    return (
        name,
        _clean_str(info.get("client")),
        status,
        _clean_int(stat_obj.get("telnumsCount")),
        accounts_count,
        accounts_limit,
        _clean_int(stat_obj.get("groupCount")),
        _clean_int(info.get("extDigits")),
        resolve_named_values(info.get("route"), routes_lookup),
        resolve_named_values(info.get("dialplan"), dialplans_lookup),
        _clean_int(stat_obj.get("recordExpirationDays")),
        _parse_unix_timestamp(stat_obj.get("created")),
    )


async def load_itoolabs_domains_into_db(
    pool: asyncpg.Pool,
    *,
    records: Sequence[tuple[Any, ...]],
) -> int:
    """Atomically replace `block_itoolabs.domains` inside a transaction."""
    sorted_records = sorted(records, key=lambda r: str(r[0]).lower())
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", _DOMAINS_LOCK_KEY)
            await conn.execute("DELETE FROM block_itoolabs.domains")
            if sorted_records:
                await conn.copy_records_to_table(
                    "domains",
                    schema_name="block_itoolabs",
                    records=sorted_records,
                    columns=_COPY_COLUMNS,
                )
        await conn.execute("ANALYZE block_itoolabs.domains")
    return len(sorted_records)


async def collect_itoolabs_domains(
    ctx: CollectorContext,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """Strictly read-only collector loading non-system VPBX domains from iTooLabs BOSS REST API."""
    cfg = await load_itoolabs_config(ctx.pool)

    async with ItooLabsBossClient(cfg, transport=transport) as client:
        raw_domain_names, routes_map, dialplans_map = await asyncio.gather(
            client.list_domains(),
            client.list_routes_map(),
            client.list_dialplans_map(),
        )
        domain_names = list(dict.fromkeys(raw_domain_names))

        sem = asyncio.Semaphore(cfg.max_concurrency)

        async def _fetch_one(domain_name: str) -> tuple[Any, ...] | None:
            async with sem:
                info = await client.get_domain(domain_name)
                if info is None or bool(info.get("sysdomain")):
                    return None
                stat = await client.get_domain_stat(domain_name)
                return transform_domain_record(
                    domain_name,
                    info,
                    stat,
                    routes_map=routes_map,
                    dialplans_map=dialplans_map,
                )

        fetched = await asyncio.gather(*(_fetch_one(d) for d in domain_names))

    dedup_by_name: dict[str, tuple[Any, ...]] = {}
    for rec in fetched:
        if rec is not None:
            dedup_by_name[str(rec[0])] = rec
    records = list(dedup_by_name.values())
    loaded = await load_itoolabs_domains_into_db(ctx.pool, records=records)
    logger.info(
        "Loaded %d non-system iTooLabs domains (total returned by API: %d)",
        loaded,
        len(domain_names),
    )
    return loaded
