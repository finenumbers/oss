from __future__ import annotations

import logging
import re
from typing import Any, Mapping, Sequence

import asyncpg

from app.core.block_contract import CollectorContext
from blocks.rtu.client import RtuMttSoapClient, load_rtu_config

logger = logging.getLogger("oss.rtu.equipment")

EQUIPMENT_TYPE_GATEWAY = 1
EQUIPMENT_TYPE_TERMINAL = 6
PROTOCOL_H323 = 0

_GROUP_SEP_RE = re.compile(r"[;,]+")
_EQUIPMENT_LOCK_KEY = "block_rtu.equipment"


def _clean_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _clean_int(val: Any) -> int | None:
    s = _clean_str(val)
    if s is None:
        return None
    try:
        return int(s)
    except ValueError:
        return None


def _clean_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    s = _clean_str(val)
    if s is None:
        return False
    return s.lower() in ("1", "true", "yes", "да", "on")


def resolve_rtu_table_id(
    objects: Sequence[Mapping[str, Any]],
    *,
    preferred_paths: Sequence[str],
    preferred_titles: Sequence[str],
    label: str,
) -> str:
    """Resolve an RTU MTT 2.2 table object_id (`hi`) dynamically from `getObjects()` metadata."""
    tables = [obj for obj in objects if (obj.get("type") or "").strip().lower() == "table"]
    path_targets = {p.strip().lower() for p in preferred_paths}
    title_targets = {t.strip().lower() for t in preferred_titles}

    for obj in tables:
        path = (obj.get("path") or "").strip().lower()
        if path in path_targets and obj.get("object_id"):
            return str(obj["object_id"]).strip()

    for obj in tables:
        title = (obj.get("title") or "").strip().lower()
        if title in title_targets and obj.get("object_id"):
            return str(obj["object_id"]).strip()

    raise RuntimeError(
        f"Не удалось найти таблицу «{label}» в каталоге объектов РТУ МТТ 2.2 (getObjects)."
    )


def resolve_group_list(raw: Any, group_map: Mapping[str, str]) -> str | None:
    """Resolve comma/semicolon-separated incoming group IDs into human-readable names."""
    s = _clean_str(raw)
    if s is None:
        return None
    parts = [p.strip() for p in _GROUP_SEP_RE.split(s) if p.strip()]
    if not parts:
        return None
    resolved = [group_map.get(part, part) for part in parts]
    return "; ".join(resolved)


def transform_incoming_group_row(raw: Mapping[str, Any]) -> tuple[Any, ...] | None:
    """Normalize a single row from RTU table `Входящие группы`."""
    group_id = _clean_int(raw.get("routing_group_id"))
    group_name = _clean_str(raw.get("routing_group_name"))
    if group_id is None or group_name is None:
        return None
    return (
        group_id,
        group_name,
        _clean_str(raw.get("routing_group_description")),
        _clean_bool(raw.get("rg_ignore_own_routes")),
    )


def transform_equipment_row(
    raw: Mapping[str, Any],
    *,
    type_lookup: Mapping[str, str],
    protocol_lookup: Mapping[str, str],
    group_lookup: Mapping[str, str],
) -> tuple[Any, ...] | None:
    """Normalize a single row from RTU table `Оборудование` into `block_rtu.equipment` columns."""
    gw_id = _clean_int(raw.get("gateway_id"))
    name = _clean_str(raw.get("gateway_name"))
    eq_type_code = _clean_int(raw.get("equipment_type"))
    if gw_id is None or name is None or eq_type_code is None:
        return None

    enabled = _clean_bool(raw.get("enable"))
    description = _clean_str(raw.get("description"))
    eq_type_label = type_lookup.get(str(eq_type_code), str(eq_type_code))
    endpoint_number = _clean_str(raw.get("endpoint_number"))
    src_enable = _clean_bool(raw.get("src_enable"))
    dst_enable = _clean_bool(raw.get("dst_enable"))

    proto_code = _clean_int(raw.get("protocol"))
    proto_label = (
        protocol_lookup.get(str(proto_code), str(proto_code)) if proto_code is not None else None
    )

    reg_enable = _clean_bool(raw.get("reg_type"))
    use_ipv6 = _clean_bool(raw.get("ipv6"))

    src_address_list = _clean_str(
        raw.get("ipv6_src_address_list") if use_ipv6 else raw.get("ipv4_src_address_list")
    ) or _clean_str(raw.get("ipv4_src_address_list"))
    src_port = _clean_int(raw.get("src_port"))
    src_zone = _clean_str(raw.get("src_zone"))
    src_capacity = _clean_int(raw.get("src_capacity"))
    incoming_groups = resolve_group_list(raw.get("src_group_list"), group_lookup)

    dst_address_list = _clean_str(
        raw.get("ipv6_dst_address") if use_ipv6 else raw.get("ipv4_dst_address")
    ) or _clean_str(raw.get("ipv4_dst_address"))
    dst_port = (
        _clean_int(raw.get("dst_port_h323"))
        if proto_code == PROTOCOL_H323
        else _clean_int(raw.get("dst_port_sip"))
    )
    dst_zone = _clean_str(raw.get("dst_zone"))
    dst_capacity = _clean_int(raw.get("dst_capacity"))

    reg_zone = _clean_str(raw.get("reg_zone"))
    reg_login = _clean_str(raw.get("reg_login"))
    reg_password = _clean_str(raw.get("reg_password"))
    reg_address_list = _clean_str(
        raw.get("ipv6_reg_address_list") if use_ipv6 else raw.get("ipv4_reg_address_list")
    ) or _clean_str(raw.get("ipv4_reg_address_list"))

    # Align effective fields with Satel RTU MTT 2.2 semantics & XLSX structure:
    # - Registered terminals use registration zone/login/password/allowed-IPs (not static orig/term IP/port/zone).
    # - Unregistered terminals do not use registration zone/login/password/allowed-IPs.
    # - Gateways without origination enabled do not carry active orig fields.
    if eq_type_code == EQUIPMENT_TYPE_TERMINAL:
        if reg_enable:
            src_address_list = None
            src_port = None
            src_zone = None
            src_capacity = None
            dst_address_list = None
            dst_port = None
            dst_zone = None
        else:
            reg_zone = None
            reg_login = None
            reg_password = None
            reg_address_list = None
    elif eq_type_code == EQUIPMENT_TYPE_GATEWAY:
        if not src_enable:
            src_address_list = None
            src_port = None
            src_zone = None
            src_capacity = None
            incoming_groups = None
        if not reg_enable:
            reg_zone = None
            reg_login = None
            reg_password = None
            reg_address_list = None

    return (
        gw_id,
        enabled,
        name,
        description,
        eq_type_code,
        eq_type_label,
        endpoint_number,
        src_enable,
        dst_enable,
        proto_code,
        proto_label,
        reg_enable,
        reg_zone,
        src_address_list,
        src_port,
        src_zone,
        src_capacity,
        incoming_groups,
        dst_address_list,
        dst_port,
        dst_zone,
        dst_capacity,
        reg_login,
        reg_password,
        reg_address_list,
        _clean_str(raw.get("ts")),
    )


_INCOMING_GROUP_COLUMNS: tuple[str, ...] = (
    "id",
    "name",
    "description",
    "ignore_own_routes",
)

_EQUIPMENT_COLUMNS: tuple[str, ...] = (
    "id",
    "enabled",
    "name",
    "description",
    "equipment_type_code",
    "equipment_type",
    "endpoint_number",
    "src_enable",
    "dst_enable",
    "protocol_code",
    "protocol",
    "reg_enable",
    "reg_zone",
    "src_address_list",
    "src_port",
    "src_zone",
    "src_capacity",
    "incoming_groups",
    "dst_address_list",
    "dst_port",
    "dst_zone",
    "dst_capacity",
    "reg_login",
    "reg_password",
    "reg_address_list",
    "updated_at_rtu",
)


async def load_rtu_equipment_into_db_with_status(
    pool: asyncpg.Pool,
    *,
    incoming_group_records: Sequence[tuple[Any, ...]],
    equipment_records: Sequence[tuple[Any, ...]],
) -> tuple[int, bool]:
    """Atomically replace RTU equipment & incoming groups only when rows actually changed."""
    sorted_groups = sorted((tuple(r) for r in incoming_group_records), key=lambda r: int(r[0]))
    sorted_equipment = sorted((tuple(r) for r in equipment_records), key=lambda r: int(r[0]))

    changed = True
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", _EQUIPMENT_LOCK_KEY)
            existing_group_rows = await conn.fetch(
                f"SELECT {', '.join(_INCOMING_GROUP_COLUMNS)} FROM block_rtu.incoming_groups ORDER BY id ASC"
            )
            existing_eq_rows = await conn.fetch(
                f"SELECT {', '.join(_EQUIPMENT_COLUMNS)} FROM block_rtu.equipment ORDER BY id ASC"
            )
            existing_groups = [tuple(r[c] for c in _INCOMING_GROUP_COLUMNS) for r in existing_group_rows]
            existing_equipment = [tuple(r[c] for c in _EQUIPMENT_COLUMNS) for r in existing_eq_rows]

            if existing_groups == sorted_groups and existing_equipment == sorted_equipment:
                changed = False
            else:
                await conn.execute("DELETE FROM block_rtu.incoming_groups")
                await conn.execute("DELETE FROM block_rtu.equipment")

                if sorted_groups:
                    await conn.copy_records_to_table(
                        "incoming_groups",
                        schema_name="block_rtu",
                        records=sorted_groups,
                        columns=_INCOMING_GROUP_COLUMNS,
                    )

                if sorted_equipment:
                    await conn.copy_records_to_table(
                        "equipment",
                        schema_name="block_rtu",
                        records=sorted_equipment,
                        columns=_EQUIPMENT_COLUMNS,
                    )

        if changed:
            await conn.execute("ANALYZE block_rtu.incoming_groups; ANALYZE block_rtu.equipment;")

    if not changed:
        logger.debug(
            "RTU equipment unchanged (%d equipment, %d groups); skipping rewrite & downstream rebuilds",
            len(sorted_equipment),
            len(sorted_groups),
        )
        return len(sorted_equipment), False

    try:
        from blocks.variables.marking_service import sync_marking_and_notify

        await sync_marking_and_notify(pool)
    except Exception:  # noqa: BLE001
        logger.warning("Post-sync of block_variables.marking after RTU equipment load failed", exc_info=True)

    try:
        from blocks.management.rtu_numbers_service import rebuild_rtu_numbers_and_notify

        await rebuild_rtu_numbers_and_notify(pool)
    except Exception:  # noqa: BLE001
        logger.warning("Post-sync of block_management.rtu_numbers after RTU equipment load failed", exc_info=True)

    try:
        from blocks.numbering.sync_service import refresh_purchased_clients_and_notify

        await refresh_purchased_clients_and_notify(pool)
    except Exception:  # noqa: BLE001
        logger.warning(
            "Post-sync of block_numbering.purchased_numbers.client after RTU equipment load failed",
            exc_info=True,
        )

    try:
        from blocks.itoolabs.numbers_collector import (
            refresh_itoolabs_numbers_missing_in_rtu_and_notify,
        )

        await refresh_itoolabs_numbers_missing_in_rtu_and_notify(pool)
    except Exception:  # noqa: BLE001
        logger.warning(
            "Post-sync of block_itoolabs.numbers.missing_in_rtu after RTU equipment load failed",
            exc_info=True,
        )

    try:
        from blocks.numbering.sync_service import enqueue_finenumbers_sync_if_configured

        await enqueue_finenumbers_sync_if_configured(pool)
    except Exception:  # noqa: BLE001
        logger.warning(
            "Post-sync enqueue for Finenumbers numbering after RTU equipment load failed",
            exc_info=True,
        )

    return len(sorted_equipment), True


async def load_rtu_equipment_into_db(
    pool: asyncpg.Pool,
    *,
    incoming_group_records: Sequence[tuple[Any, ...]],
    equipment_records: Sequence[tuple[Any, ...]],
) -> int:
    """Atomically replace block_rtu.incoming_groups and block_rtu.equipment without blocking MVCC readers."""
    loaded, _changed = await load_rtu_equipment_into_db_with_status(
        pool,
        incoming_group_records=incoming_group_records,
        equipment_records=equipment_records,
    )
    return loaded


async def collect_rtu_equipment(ctx: CollectorContext) -> int:
    """Strictly read-only collector loading RTU MTT 2.2 equipment & incoming groups via SOAP v.2."""
    cfg = await load_rtu_config(ctx.pool)

    async with RtuMttSoapClient(cfg) as client:
        objects = await client.get_objects()
        equipment_hi = resolve_rtu_table_id(
            objects,
            preferred_paths=("Оборудование;Оборудование", "Equipment;Equipment"),
            preferred_titles=("Оборудование", "Equipment"),
            label="Оборудование",
        )
        groups_hi = resolve_rtu_table_id(
            objects,
            preferred_paths=("Оборудование;Входящие группы", "Equipment;Incoming groups"),
            preferred_titles=("Входящие группы", "Incoming groups"),
            label="Входящие группы",
        )

        type_lookup = await client.get_lookup_map(equipment_hi, "equipment_type")
        protocol_lookup = await client.get_lookup_map(equipment_hi, "protocol")
        group_lookup = await client.get_lookup_map(equipment_hi, "src_group_list")

        raw_groups = [
            row
            async for row in client.iter_rowset(
                groups_hi,
                sort=[{"column": "routing_group_id", "dir": "asc"}],
                page_size=500,
                dedup_key="routing_group_id",
            )
        ]
        raw_equipment = [
            row
            async for row in client.iter_rowset(
                equipment_hi,
                sort=[{"column": "gateway_id", "dir": "asc"}],
                page_size=500,
                dedup_key="gateway_id",
            )
        ]

    group_records_by_id: dict[int, tuple[Any, ...]] = {}
    merged_group_lookup = dict(group_lookup)
    for raw_grp in raw_groups:
        rec = transform_incoming_group_row(raw_grp)
        if rec is not None:
            group_records_by_id[int(rec[0])] = rec
            merged_group_lookup[str(rec[0])] = str(rec[1])
    group_records = list(group_records_by_id.values())

    equipment_records_by_id: dict[int, tuple[Any, ...]] = {}
    for raw_eq in raw_equipment:
        rec = transform_equipment_row(
            raw_eq,
            type_lookup=type_lookup,
            protocol_lookup=protocol_lookup,
            group_lookup=merged_group_lookup,
        )
        if rec is not None:
            equipment_records_by_id[int(rec[0])] = rec
    equipment_records = list(equipment_records_by_id.values())

    loaded, changed = await load_rtu_equipment_into_db_with_status(
        ctx.pool,
        incoming_group_records=group_records,
        equipment_records=equipment_records,
    )
    ctx.data_changed = changed
    if changed:
        logger.info(
            "Loaded %d RTU equipment rows and %d incoming groups (read-only SOAP v.2)",
            loaded,
            len(group_records),
        )
    return loaded
