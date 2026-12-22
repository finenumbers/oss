from __future__ import annotations

import ipaddress
import logging
from datetime import datetime
from typing import Any, Mapping, Sequence

import asyncpg

from app.core.block_contract import CollectorContext
from blocks.rtu.client import RtuMttSoapClient, load_rtu_config

logger = logging.getLogger("oss.rtu.registrations")

_REGISTRATIONS_LOCK_KEY = "block_rtu.registrations"

STATE_REGISTERED = "Зарегистрирован"
STATE_UNREGISTERED = "Не зарегистрирован"

# Stable binary state semantics for Satel RTU MTT 2.2:
# - Passed / Suspended (active registration renewing its TTL) -> "Зарегистрирован"
# - Initial / Unregistering / Unknown / absent -> "Не зарегистрирован"
_REGISTERED_RAW_STATES: frozenset[str] = frozenset({"passed", "suspended"})
_STATE_PRIORITY: dict[str, int] = {
    "passed": 5,
    "suspended": 4,
    "initial": 3,
    "unknown": 2,
    "unregistering": 1,
}

_EXPIRATION_FORMATS: tuple[str, ...] = (
    "%d.%m.%Y %H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
)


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


def parse_rtu_expiration(raw: Any) -> datetime:
    """Parse RTU MTT 2.2 `expiration` timestamp (`DD.MM.YYYY HH:MM:SS`) for deterministic freshness ordering."""
    text = _clean_str(raw)
    if text is None:
        return datetime.min
    cleaned = text.rstrip("Z")
    for fmt in _EXPIRATION_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    return datetime.min


def is_registered_state(raw_state: Any) -> bool:
    """Return True iff the RTU registration state represents a stable registered session."""
    s = _clean_str(raw_state)
    if s is None:
        return False
    return s.lower() in _REGISTERED_RAW_STATES


def normalize_stable_state(raw_state: Any) -> str:
    """Collapse transient RTU states into strictly two stable values: Зарегистрирован / Не зарегистрирован."""
    return STATE_REGISTERED if is_registered_state(raw_state) else STATE_UNREGISTERED


def extract_ip_host(address: Any) -> str | None:
    """Extract a normalized IPv4/IPv6 host string from `IP:port`, `[IPv6]:port`, or bare IP."""
    raw = _clean_str(address)
    if raw is None:
        return None
    # Strip optional SIP URI parameters such as `;transport=udp`
    if ";" in raw:
        raw = raw.split(";", 1)[0].strip()
        if not raw:
            return None

    if raw.startswith("["):
        end_idx = raw.find("]")
        candidate = raw[1:end_idx] if end_idx != -1 else raw
    elif raw.count(":") == 1:
        candidate = raw.split(":", 1)[0]
    else:
        candidate = raw

    candidate = candidate.strip()
    if not candidate:
        return None
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def resolve_rtu_registration_tables(
    objects: Sequence[Mapping[str, Any]],
) -> tuple[str, str]:
    """Dynamically resolve (`pupr_hi`, `pkomm_hi`) table object_ids from `getObjects()` metadata.

    Carefully disambiguates `Регистрации (ПУпр)` (`08.2518.01`), `Регистрации (ПКомм)` (`08.2501.01`),
    and the per-module duplicate `Данные по модулям;;Регистрации` (`08.2520.01`).
    """
    tables = [obj for obj in objects if (obj.get("type") or "").strip().lower() == "table"]

    pupr_hi: str | None = None
    pkomm_hi: str | None = None

    for obj in tables:
        path = (obj.get("path") or "").strip().lower()
        oid = _clean_str(obj.get("object_id"))
        if not oid:
            continue
        if path == "подсистема коммутации;мониторинг пкомм;регистрации (пупр)":
            pupr_hi = oid
            break

    if pupr_hi is None:
        for obj in tables:
            title = (obj.get("title") or "").strip().lower()
            path = (obj.get("path") or "").strip().lower()
            oid = _clean_str(obj.get("object_id"))
            if not oid:
                continue
            if title == "регистрации (пупр)" and "данные по модулям" not in path:
                pupr_hi = oid
                break

    for obj in tables:
        title = (obj.get("title") or "").strip().lower()
        oid = _clean_str(obj.get("object_id"))
        if not oid:
            continue
        if title == "регистрации (пкомм)":
            pkomm_hi = oid
            break

    if pupr_hi is None:
        raise RuntimeError(
            "Не удалось найти таблицу «Регистрации (ПУпр)» в каталоге объектов РТУ МТТ 2.2 (getObjects)."
        )
    if pkomm_hi is None:
        raise RuntimeError(
            "Не удалось найти таблицу «Регистрации (ПКомм)» в каталоге объектов РТУ МТТ 2.2 (getObjects)."
        )

    return pupr_hi, pkomm_hi


def _session_rank(session: Mapping[str, Any]) -> tuple[int, int, datetime, int, int, str]:
    raw_state = (_clean_str(session.get("raw_state")) or "").lower()
    return (
        1 if raw_state in _REGISTERED_RAW_STATES else 0,
        _STATE_PRIORITY.get(raw_state, 0),
        parse_rtu_expiration(session.get("expiration")),
        1 if _clean_str(session.get("ip_address")) else 0,
        1 if _clean_str(session.get("user_agent")) else 0,
        _clean_str(session.get("reg_id")) or "",
    )


def build_registration_records(
    *,
    pupr_rows: Sequence[Mapping[str, Any]],
    pkomm_rows: Sequence[Mapping[str, Any]],
    registered_trunks: Sequence[Mapping[str, Any]],
    equipment_by_id: Mapping[int, Mapping[str, Any]],
    equipment_by_number: Mapping[str, Mapping[str, Any]],
    geoip_by_ip: Mapping[str, Mapping[str, Any]],
) -> list[tuple[Any, ...]]:
    """Build strictly 1-row-per-equipment registration table covering all registered trunks.

    - Deduplicates multiple active sessions per equipment by picking the healthiest, freshest
      (`expiration` DESC) session.
    - Maps all RTU states strictly to two stable labels: `Зарегистрирован` / `Не зарегистрирован`.
    - Includes every trunk from `v_equipment_reg_trunks` (equipment_type=6, reg_enable=TRUE);
      trunks without an active registered session appear with `Не зарегистрирован` and their
      number, capacity, and description taken from `block_rtu.equipment`.
    """
    pupr_by_id: dict[str, Mapping[str, Any]] = {}
    for row in pupr_rows:
        rid = _clean_str(row.get("reg_id"))
        if rid:
            pupr_by_id[rid] = row

    pkomm_by_id: dict[str, Mapping[str, Any]] = {}
    for row in pkomm_rows:
        rid = _clean_str(row.get("id"))
        if rid:
            pkomm_by_id[rid] = row

    # 1. Combine ПУпр + ПКомм by reg_id and deduplicate to a single best session per equipment key
    best_by_eq_key: dict[str, dict[str, Any]] = {}
    for reg_id in dict.fromkeys([*pupr_by_id.keys(), *pkomm_by_id.keys()]):
        pupr = pupr_by_id.get(reg_id) or {}
        pkomm = pkomm_by_id.get(reg_id) or {}

        phone_number = _clean_str(pupr.get("user_name")) or _clean_str(pkomm.get("username"))
        gateway_id = _clean_int(pupr.get("gateway_id"))
        if gateway_id is None and phone_number is not None:
            eq_match = equipment_by_number.get(phone_number)
            if eq_match is not None:
                gateway_id = _clean_int(eq_match.get("id"))

        if gateway_id is not None:
            eq_key = f"gw:{gateway_id}"
        elif phone_number is not None:
            eq_key = f"num:{phone_number}"
        else:
            continue

        candidate = {
            "row_key": eq_key,
            "reg_id": reg_id,
            "gateway_id": gateway_id,
            "phone_number": phone_number,
            "raw_state": _clean_str(pkomm.get("state")),
            "expiration": _clean_str(pkomm.get("expiration")),
            "ip_address": _clean_str(pkomm.get("address")),
            "user_agent": _clean_str(pupr.get("src_vendor")),
        }

        existing = best_by_eq_key.get(eq_key)
        if existing is None or _session_rank(candidate) > _session_rank(existing):
            best_by_eq_key[eq_key] = candidate

    # Secondary index by phone_number for orphan sessions lacking gateway_id
    orphan_by_number: dict[str, str] = {}
    for eq_key, sess in best_by_eq_key.items():
        if sess["gateway_id"] is None and sess["phone_number"]:
            orphan_by_number[sess["phone_number"]] = eq_key

    consumed_keys: set[str] = set()
    records: list[tuple[Any, ...]] = []

    def _make_record(
        *,
        row_key: str,
        gateway_id: int | None,
        phone_number: str,
        capacity: int | None,
        description: str | None,
        session: Mapping[str, Any] | None,
        enabled: bool = True,
    ) -> tuple[Any, ...]:
        if session is not None and is_registered_state(session.get("raw_state")):
            ip_address = _clean_str(session.get("ip_address"))
            ip_host = extract_ip_host(ip_address)
            geo = geoip_by_ip.get(ip_host) if ip_host is not None else None
            return (
                row_key,
                _clean_str(session.get("reg_id")),
                gateway_id,
                phone_number,
                capacity,
                description,
                STATE_REGISTERED,
                ip_address,
                ip_host,
                _clean_str(session.get("user_agent")),
                _clean_str(geo.get("country_name")) if geo is not None else None,
                _clean_str(geo.get("city_name")) if geo is not None else None,
                _clean_str(geo.get("as_org")) if geo is not None else None,
                bool(enabled),
            )

        return (
            row_key,
            None,
            gateway_id,
            phone_number,
            capacity,
            description,
            STATE_UNREGISTERED,
            None,
            None,
            None,
            None,
            None,
            None,
            bool(enabled),
        )

    # 2. Emit exactly 1 row for every registered trunk configured in "Оборудование"
    seen_trunk_keys: set[str] = set()
    for trunk in registered_trunks:
        gw_id = _clean_int(trunk.get("id"))
        phone_number = (
            _clean_str(trunk.get("reg_login"))
            or _clean_str(trunk.get("endpoint_number"))
            or _clean_str(trunk.get("name"))
        )
        if gw_id is None or phone_number is None:
            continue

        row_key = f"gw:{gw_id}"
        if row_key in seen_trunk_keys:
            continue
        seen_trunk_keys.add(row_key)

        session = best_by_eq_key.get(row_key)
        if session is not None:
            consumed_keys.add(row_key)
        else:
            for cand_num in (
                phone_number,
                _clean_str(trunk.get("reg_login")),
                _clean_str(trunk.get("endpoint_number")),
            ):
                if cand_num and cand_num in orphan_by_number:
                    orphan_key = orphan_by_number[cand_num]
                    if orphan_key not in consumed_keys:
                        session = best_by_eq_key[orphan_key]
                        consumed_keys.add(orphan_key)
                        break

        records.append(
            _make_record(
                row_key=row_key,
                gateway_id=gw_id,
                phone_number=phone_number,
                capacity=_clean_int(trunk.get("dst_capacity")),
                description=_clean_str(trunk.get("description")),
                session=session,
                enabled=bool(trunk.get("enabled", True)),
            )
        )

    # 3. Preserve any active registered equipment that appeared in RTU before the next equipment sync
    for eq_key, session in best_by_eq_key.items():
        if eq_key in consumed_keys:
            continue
        if not is_registered_state(session.get("raw_state")):
            continue

        gw_id = session["gateway_id"]
        eq = equipment_by_id.get(gw_id) if gw_id is not None else None
        phone_number = _clean_str(session.get("phone_number"))
        if eq is None and phone_number is not None:
            eq = equipment_by_number.get(phone_number)
        if not phone_number and eq is not None:
            phone_number = _clean_str(eq.get("reg_login")) or _clean_str(eq.get("endpoint_number"))
        if not phone_number:
            continue

        records.append(
            _make_record(
                row_key=eq_key,
                gateway_id=gw_id,
                phone_number=phone_number,
                capacity=_clean_int(eq.get("dst_capacity")) if eq is not None else None,
                description=_clean_str(eq.get("description")) if eq is not None else None,
                session=session,
                enabled=bool(eq.get("enabled", True)) if eq is not None else True,
            )
        )

    return records


async def fetch_equipment_enrichment(
    pool: asyncpg.Pool,
) -> tuple[list[dict[str, Any]], dict[int, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Read local `block_rtu.equipment` roster of registered trunks and full lookup maps."""
    async with pool.acquire() as conn:
        exists = await conn.fetchval("SELECT to_regclass('block_rtu.equipment') IS NOT NULL")
        if not exists:
            return [], {}, {}
        rows = await conn.fetch(
            """
            SELECT id, enabled, name, equipment_type_code, reg_enable, reg_login, endpoint_number, dst_capacity, description
            FROM block_rtu.equipment
            ORDER BY
                CASE WHEN equipment_type_code = 6 AND reg_enable = TRUE THEN 0 ELSE 1 END,
                COALESCE(NULLIF(BTRIM(reg_login), ''), NULLIF(BTRIM(endpoint_number), ''), name) ASC,
                id ASC
            """
        )

    registered_trunks: list[dict[str, Any]] = []
    by_id: dict[int, dict[str, Any]] = {}
    by_number: dict[str, dict[str, Any]] = {}
    for row in rows:
        item = {
            "id": int(row["id"]),
            "enabled": bool(row["enabled"]),
            "name": row["name"],
            "reg_login": row["reg_login"],
            "endpoint_number": row["endpoint_number"],
            "dst_capacity": row["dst_capacity"],
            "description": row["description"],
        }
        by_id[int(row["id"])] = item
        if row["equipment_type_code"] == 6 and row["reg_enable"]:
            registered_trunks.append(item)
        for num_field in (row["reg_login"], row["endpoint_number"]):
            cleaned = _clean_str(num_field)
            if cleaned and cleaned not in by_number:
                by_number[cleaned] = item
    return registered_trunks, by_id, by_number


async def fetch_geoip_enrichment(
    pool: asyncpg.Pool,
    ip_hosts: Sequence[str],
) -> dict[str, dict[str, Any]]:
    """Batch-resolve Country, City, and AS Operator for IP hosts via `block_directories.grchc_ip_blocks`."""
    unique_ips = sorted({ip for ip in ip_hosts if ip})
    if not unique_ips:
        return {}

    async with pool.acquire() as conn:
        has_geoip = await conn.fetchval(
            """
            SELECT
                to_regclass('block_directories.grchc_ip_blocks') IS NOT NULL
                AND to_regclass('block_directories.grchc_locations') IS NOT NULL
                AND to_regclass('block_directories.grchc_asns') IS NOT NULL
            """
        )
        if not has_geoip:
            return {}

        rows = await conn.fetch(
            """
            SELECT
                u.ip_text,
                g.country_name,
                g.city_name,
                g.as_org
            FROM unnest($1::text[]) AS u(ip_text)
            LEFT JOIN LATERAL (
                SELECT
                    l.country_name,
                    l.city_name,
                    a.as_org
                FROM block_directories.grchc_ip_blocks b
                LEFT JOIN block_directories.grchc_locations l ON l.geoname_id = b.geoname_id
                LEFT JOIN block_directories.grchc_asns a ON a.asn = b.asn
                WHERE b.network >>= u.ip_text::inet
                ORDER BY masklen(b.network) DESC
                LIMIT 1
            ) g ON TRUE
            """,
            unique_ips,
        )

    return {
        str(r["ip_text"]): {
            "country_name": r["country_name"],
            "city_name": r["city_name"],
            "as_org": r["as_org"],
        }
        for r in rows
    }


async def load_rtu_registrations_into_db(
    pool: asyncpg.Pool,
    *,
    records: Sequence[tuple[Any, ...]],
) -> int:
    """Atomically replace `block_rtu.registrations` inside a transaction without blocking MVCC readers."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", _REGISTRATIONS_LOCK_KEY)
            await conn.execute("DELETE FROM block_rtu.registrations")
            if records:
                await conn.copy_records_to_table(
                    "registrations",
                    schema_name="block_rtu",
                    records=list(records),
                    columns=(
                        "row_key",
                        "reg_id",
                        "gateway_id",
                        "phone_number",
                        "capacity",
                        "description",
                        "state",
                        "ip_address",
                        "ip_host",
                        "user_agent",
                        "country",
                        "city",
                        "telecom_operator",
                        "enabled",
                    ),
                )
        await conn.execute("ANALYZE block_rtu.registrations")
    return len(records)


async def collect_rtu_registrations(ctx: CollectorContext) -> int:
    """Strictly read-only collector loading deduplicated RTU MTT 2.2 registrations for all reg trunks."""
    cfg = await load_rtu_config(ctx.pool)

    async with RtuMttSoapClient(cfg) as client:
        objects = await client.get_objects()
        pupr_hi, pkomm_hi = resolve_rtu_registration_tables(objects)

        pupr_rows = [
            row
            async for row in client.iter_rowset(
                pupr_hi,
                sort=[{"column": "reg_id", "dir": "asc"}],
                page_size=500,
                dedup_key="reg_id",
            )
        ]
        pkomm_rows = [
            row
            async for row in client.iter_rowset(
                pkomm_hi,
                sort=[{"column": "id", "dir": "asc"}],
                page_size=500,
                dedup_key="id",
            )
        ]

    registered_trunks, equipment_by_id, equipment_by_number = await fetch_equipment_enrichment(ctx.pool)

    ip_hosts = [
        host
        for row in pkomm_rows
        if is_registered_state(row.get("state"))
        and (host := extract_ip_host(row.get("address"))) is not None
    ]
    geoip_by_ip = await fetch_geoip_enrichment(ctx.pool, ip_hosts)

    records = build_registration_records(
        pupr_rows=pupr_rows,
        pkomm_rows=pkomm_rows,
        registered_trunks=registered_trunks,
        equipment_by_id=equipment_by_id,
        equipment_by_number=equipment_by_number,
        geoip_by_ip=geoip_by_ip,
    )

    loaded = await load_rtu_registrations_into_db(ctx.pool, records=records)
    registered_count = sum(1 for rec in records if rec[6] == STATE_REGISTERED)
    logger.info(
        "Loaded %d RTU registration rows (%d registered, %d unregistered; %d unique GeoIP lookups)",
        loaded,
        registered_count,
        loaded - registered_count,
        len(geoip_by_ip),
    )
    return loaded
