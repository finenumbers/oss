from __future__ import annotations

import logging
import re
import time
from contextlib import suppress
from datetime import datetime
from typing import Any, Mapping, Sequence

import asyncpg

from app.core.block_contract import CollectorContext
from blocks.rtu.client import RtuMttConfig, RtuMttSoapClient, load_rtu_config
from blocks.variables.tariffs_service import (
    TariffPrefixIndex,
    fetch_tariff_lookup_index,
    match_tariff_by_number,
)

logger = logging.getLogger("oss.rtu.calls")

CALL_STATE_TRYING = "Соединение"
CALL_STATE_CONNECTED = "Соединение установлено"

CALL_CATEGORY_OUTGOING = "Исходящий"
CALL_CATEGORY_INCOMING = "Входящий"
CALL_CATEGORY_PHANTOM = "Фантомный"

DEFAULT_CALL_STATE_LABELS: dict[str, str] = {
    "trying": CALL_STATE_TRYING,
    "connected": CALL_STATE_CONNECTED,
}

_ZERO_TIMESTAMPS: frozenset[str] = frozenset(
    {
        "00:00:00",
        "00.00.00 00:00:00",
        "00.00.0000 00:00:00",
        "0000-00-00 00:00:00",
        "0000-00-00t00:00:00",
        "null",
        "none",
    }
)

_API_DATETIME_FORMATS: tuple[str, ...] = (
    "%d.%m.%Y %H:%M:%S",
    "%d.%m.%Y %H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M:%S.%f",
)

_HHMMSS_RE = re.compile(r"^(\d+):([0-5]\d):([0-5]\d)$")
_NUMBER_SPLIT_RE = re.compile(r"[;,\s]+")
_LIVE_SESSION_CACHE_KEY = "rtu_calls_soap_session"
_LIVE_SESSION_TTL_SECONDS = 1800.0
_LIVE_LOOKUPS_CACHE_KEY = "rtu_calls_lookups"
_LIVE_LOOKUPS_TTL_SECONDS = 45.0
_LIVE_SNAPSHOT_CACHE_KEY = "rtu_calls_snapshot"

_ACTIVE_CALLS_COLUMNS: tuple[str, ...] = (
    "conf_id",
    "category",
    "call_state",
    "setup_time",
    "connect_time",
    "a_number",
    "a_party",
    "b_number",
    "b_party",
    "direction",
    "duration_sec",
    "incoming_device",
    "outgoing_device",
    "dialpeer",
    "initiator_addr",
    "terminator_addr",
)


def _clean_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.lower() == "null":
        return None
    return s


def _clean_int(val: Any) -> int | None:
    s = _clean_str(val)
    if s is None:
        return None
    try:
        return int(s)
    except ValueError:
        return None


def parse_rtu_api_timestamp(raw: Any) -> datetime | None:
    """Parse an RTU MTT 2.2 timestamp verbatim into a naive datetime (no timezone shift).

    Zero-placeholder strings such as `00.00.00 00:00:00` or `00:00:00` are converted to None.
    """
    text = _clean_str(raw)
    if text is None:
        return None
    if text.lower() in _ZERO_TIMESTAMPS:
        return None
    cleaned = text.rstrip("Z")
    for fmt in _API_DATETIME_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    return None


def parse_duration_seconds(incall_time: Any, pkomm_duration: Any = None) -> int | None:
    """Resolve call talk duration in whole seconds from ПУпр `incall_time` or ПКомм `duration` (HH:MM:SS)."""
    direct = _clean_int(incall_time)
    if direct is not None and direct >= 0:
        return direct

    dur_text = _clean_str(pkomm_duration)
    if dur_text is None:
        return None
    match = _HHMMSS_RE.match(dur_text)
    if match:
        hours, minutes, seconds = int(match.group(1)), int(match.group(2)), int(match.group(3))
        return hours * 3600 + minutes * 60 + seconds
    fallback = _clean_int(dur_text)
    if fallback is not None and fallback >= 0:
        return fallback
    return None


def normalize_call_state(
    raw_state: Any,
    *,
    state_lookup: Mapping[str, str] | None = None,
    connect_time: datetime | None = None,
    duration_sec: int | None = None,
) -> str:
    """Translate raw RTU `call_state` into human-readable Russian status using RTU lookup."""
    s = _clean_str(raw_state)
    if s is not None:
        if state_lookup:
            if s in state_lookup and state_lookup[s].strip():
                return state_lookup[s].strip()
            low = s.lower()
            for k, v in state_lookup.items():
                if k.strip().lower() == low and v.strip():
                    return v.strip()
        low = s.lower()
        if low in DEFAULT_CALL_STATE_LABELS:
            return DEFAULT_CALL_STATE_LABELS[low]
        return s

    if connect_time is not None or (duration_sec is not None and duration_sec > 0):
        return CALL_STATE_CONNECTED
    return CALL_STATE_TRYING


def resolve_rtu_call_tables(
    objects: Sequence[Mapping[str, Any]],
) -> tuple[str, str]:
    """Dynamically resolve (`pupr_hi`, `pkomm_hi`) active call table object_ids from `getObjects()`."""
    tables = [obj for obj in objects if (obj.get("type") or "").strip().lower() == "table"]

    pupr_hi: str | None = None
    pkomm_hi: str | None = None

    for obj in tables:
        path = (obj.get("path") or "").strip().lower()
        oid = _clean_str(obj.get("object_id"))
        if not oid:
            continue
        if path == "подсистема коммутации;мониторинг пкомм;данные по модулям;;вызовы":
            pupr_hi = oid
            break

    if pupr_hi is None:
        for obj in tables:
            title = (obj.get("title") or "").strip().lower()
            oid = _clean_str(obj.get("object_id"))
            if oid and title == "транзитные вызовы (пупр)":
                pupr_hi = oid
                break

    for obj in tables:
        path = (obj.get("path") or "").strip().lower()
        oid = _clean_str(obj.get("object_id"))
        if not oid:
            continue
        if path == "подсистема коммутации;мониторинг пкомм;данные по модулям;;конференции class 4":
            pkomm_hi = oid
            break

    if pkomm_hi is None:
        for obj in tables:
            title = (obj.get("title") or "").strip().lower()
            oid = _clean_str(obj.get("object_id"))
            if oid and title == "транзитные вызовы (пкомм)":
                pkomm_hi = oid
                break

    if pupr_hi is None:
        raise RuntimeError(
            "Не удалось найти таблицу «Транзитные вызовы (ПУпр)» в каталоге объектов РТУ МТТ 2.2 (getObjects)."
        )
    if pkomm_hi is None:
        raise RuntimeError(
            "Не удалось найти таблицу «Транзитные вызовы (ПКомм)» в каталоге объектов РТУ МТТ 2.2 (getObjects)."
        )

    return pupr_hi, pkomm_hi


def lookup_party_description(
    phone_number: str | None,
    description_by_number: Mapping[str, str],
) -> str | None:
    """Resolve RTU equipment `description` strictly by phone number; returns None if not found."""
    num = _clean_str(phone_number)
    if num is None or not description_by_number:
        return None

    direct = description_by_number.get(num)
    if direct is not None:
        return direct

    # Support 7XXXXXXXXXX <-> 8XXXXXXXXXX equivalence for 11-digit Russian numbers if exact match absent.
    if len(num) == 11 and num.isdigit():
        if num.startswith("7"):
            alt = "8" + num[1:]
            if alt in description_by_number:
                return description_by_number[alt]
        elif num.startswith("8"):
            alt = "7" + num[1:]
            if alt in description_by_number:
                return description_by_number[alt]

    return None


def classify_call_category(a_party: str | None, b_party: str | None) -> str:
    """Classify active call category based on whether Сторона A / Сторона Б is known."""
    if _clean_str(a_party) is not None:
        return CALL_CATEGORY_OUTGOING
    if _clean_str(b_party) is not None:
        return CALL_CATEGORY_INCOMING
    return CALL_CATEGORY_PHANTOM


def build_active_call_records(
    *,
    pupr_rows: Sequence[Mapping[str, Any]],
    pkomm_rows: Sequence[Mapping[str, Any]],
    description_by_number: Mapping[str, str],
    state_lookup: Mapping[str, str] | None = None,
    tariff_index: TariffPrefixIndex = (),
) -> list[tuple[Any, ...]]:
    """Join ПУпр (`ts_conf_id`) and ПКомм (`conf_id`) active call rows into DB tuples."""
    pupr_by_id: dict[str, Mapping[str, Any]] = {}
    for row in pupr_rows:
        cid = _clean_str(row.get("ts_conf_id"))
        if cid:
            pupr_by_id[cid] = row

    pkomm_by_id: dict[str, Mapping[str, Any]] = {}
    for row in pkomm_rows:
        cid = _clean_str(row.get("conf_id"))
        if cid:
            pkomm_by_id[cid] = row

    records: list[tuple[Any, ...]] = []
    for conf_id in dict.fromkeys([*pupr_by_id.keys(), *pkomm_by_id.keys()]):
        pupr = pupr_by_id.get(conf_id) or {}
        pkomm = pkomm_by_id.get(conf_id) or {}

        setup_time = parse_rtu_api_timestamp(pupr.get("setup_time")) or parse_rtu_api_timestamp(
            pkomm.get("setup_time")
        )
        connect_time = parse_rtu_api_timestamp(pupr.get("connect_time")) or parse_rtu_api_timestamp(
            pkomm.get("connect_time")
        )
        duration_sec = parse_duration_seconds(pupr.get("incall_time"), pkomm.get("duration"))
        call_state = normalize_call_state(
            pupr.get("call_state"),
            state_lookup=state_lookup,
            connect_time=connect_time,
            duration_sec=duration_sec,
        )

        # Outgoing A/B numbers: ПУпр may still be null during early `trying`, whereas ПКомм already has to_src_num/to_dst_num.
        a_number = _clean_str(pupr.get("outgoing_src_number")) or _clean_str(pkomm.get("to_src_num"))
        b_number = _clean_str(pupr.get("outgoing_dst_number")) or _clean_str(pkomm.get("to_dst_num"))

        a_party = lookup_party_description(a_number, description_by_number)
        b_party = lookup_party_description(b_number, description_by_number)
        category = classify_call_category(a_party, b_party)

        direction: str | None = None
        if category == CALL_CATEGORY_OUTGOING and tariff_index:
            b_rule = match_tariff_by_number(b_number, tariff_index)
            if b_rule is not None:
                direction = b_rule.direction

        incoming_device = _clean_str(pupr.get("incoming_gateway_name"))
        outgoing_device = _clean_str(pupr.get("outgoing_gateway_name"))
        dialpeer = _clean_str(pupr.get("dialpeer"))
        initiator_addr = _clean_str(pkomm.get("from_address"))
        terminator_addr = _clean_str(pkomm.get("to_address"))

        records.append(
            (
                conf_id,
                category,
                call_state,
                setup_time,
                connect_time,
                a_number,
                a_party,
                b_number,
                b_party,
                direction,
                duration_sec,
                incoming_device,
                outgoing_device,
                dialpeer,
                initiator_addr,
                terminator_addr,
            )
        )

    return records


async def fetch_equipment_description_by_number(pool: asyncpg.Pool) -> dict[str, str]:
    """Read `block_rtu.equipment` number -> description lookup map (enabled equipment preferred)."""
    async with pool.acquire() as conn:
        exists = await conn.fetchval("SELECT to_regclass('block_rtu.equipment') IS NOT NULL")
        if not exists:
            return {}
        rows = await conn.fetch(
            """
            SELECT enabled, endpoint_number, reg_login, description
            FROM block_rtu.equipment
            WHERE description IS NOT NULL AND BTRIM(description) <> ''
            ORDER BY enabled DESC, id ASC
            """
        )

    by_number: dict[str, str] = {}
    for row in rows:
        desc = _clean_str(row["description"])
        if desc is None:
            continue
        for field in (row["reg_login"], row["endpoint_number"]):
            cleaned = _clean_str(field)
            if cleaned is None:
                continue
            by_number.setdefault(cleaned, desc)
            for token in _NUMBER_SPLIT_RE.split(cleaned):
                tok = token.strip()
                if tok:
                    by_number.setdefault(tok, desc)
    return by_number


async def load_rtu_active_calls_into_db(
    pool: asyncpg.Pool,
    *,
    records: Sequence[tuple[Any, ...]],
) -> int:
    """Atomically replace `block_rtu.active_calls` only when the active-call snapshot changed."""
    sorted_records = sorted((tuple(r) for r in records), key=lambda r: str(r[0]))
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext('block_rtu.active_calls'))"
            )
            existing_rows = await conn.fetch(
                f"SELECT {', '.join(_ACTIVE_CALLS_COLUMNS)} FROM block_rtu.active_calls ORDER BY conf_id ASC"
            )
            existing_records = [tuple(r[c] for c in _ACTIVE_CALLS_COLUMNS) for r in existing_rows]
            if existing_records == sorted_records:
                return len(sorted_records)
            await conn.execute("DELETE FROM block_rtu.active_calls")
            if sorted_records:
                await conn.copy_records_to_table(
                    "active_calls",
                    schema_name="block_rtu",
                    records=sorted_records,
                    columns=_ACTIVE_CALLS_COLUMNS,
                )
    return len(sorted_records)


class _RtuCallsLiveSession:
    """Reusable read-only SOAP session for high-frequency on-demand active calls polling."""

    def __init__(
        self,
        *,
        config: RtuMttConfig,
        client: RtuMttSoapClient,
        pupr_hi: str,
        pkomm_hi: str,
        state_lookup: dict[str, str],
    ) -> None:
        self.config = config
        self.client = client
        self.pupr_hi = pupr_hi
        self.pkomm_hi = pkomm_hi
        self.state_lookup = state_lookup
        self.opened_at = time.monotonic()

    def is_expired(self, ttl_seconds: float = _LIVE_SESSION_TTL_SECONDS) -> bool:
        return (time.monotonic() - self.opened_at) >= ttl_seconds

    async def aclose(self) -> None:
        await self.client.__aexit__(None, None, None)


async def _open_calls_session(cfg: RtuMttConfig) -> _RtuCallsLiveSession:
    client = RtuMttSoapClient(cfg)
    await client.__aenter__()
    try:
        objects = await client.get_objects()
        pupr_hi, pkomm_hi = resolve_rtu_call_tables(objects)
        try:
            state_lookup = await client.get_lookup_map(pupr_hi, "call_state")
        except Exception:  # noqa: BLE001
            state_lookup = dict(DEFAULT_CALL_STATE_LABELS)
        return _RtuCallsLiveSession(
            config=cfg,
            client=client,
            pupr_hi=pupr_hi,
            pkomm_hi=pkomm_hi,
            state_lookup=state_lookup or dict(DEFAULT_CALL_STATE_LABELS),
        )
    except BaseException:
        await client.__aexit__(None, None, None)
        raise


async def _fetch_from_session(
    session: _RtuCallsLiveSession,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    pupr_rows = [
        row
        async for row in session.client.iter_rowset(
            session.pupr_hi,
            sort=[{"column": "ts_conf_id", "dir": "asc"}],
            page_size=500,
            dedup_key="ts_conf_id",
        )
    ]
    pkomm_rows = [
        row
        async for row in session.client.iter_rowset(
            session.pkomm_hi,
            sort=[{"column": "conf_id", "dir": "asc"}],
            page_size=500,
            dedup_key="conf_id",
        )
    ]
    return pupr_rows, pkomm_rows


async def collect_rtu_active_calls(ctx: CollectorContext) -> int:
    """Strictly read-only collector loading live joined RTU MTT 2.2 transit calls (ПУпр + ПКомм)."""
    cfg = await load_rtu_config(ctx.pool)

    live_cache = ctx.live_cache
    if live_cache is not None:
        session = live_cache.get(_LIVE_SESSION_CACHE_KEY)
        reused = (
            isinstance(session, _RtuCallsLiveSession)
            and session.config == cfg
            and not session.is_expired()
        )
        if not reused:
            if isinstance(session, _RtuCallsLiveSession):
                live_cache.pop(_LIVE_SESSION_CACHE_KEY, None)
                with suppress(Exception):
                    await session.aclose()
            session = await _open_calls_session(cfg)
            live_cache[_LIVE_SESSION_CACHE_KEY] = session
        assert isinstance(session, _RtuCallsLiveSession)
        try:
            pupr_rows, pkomm_rows = await _fetch_from_session(session)
            state_lookup = session.state_lookup
        except Exception:
            # Always evict and close a broken cached SOAP session so subsequent polls recover cleanly.
            if live_cache.get(_LIVE_SESSION_CACHE_KEY) is session:
                live_cache.pop(_LIVE_SESSION_CACHE_KEY, None)
            with suppress(Exception):
                await session.aclose()
            if not reused:
                raise
            # One transparent reconnect attempt when a long-lived cached session went stale
            logger.debug("Reused RTU calls SOAP session failed; reopening once")
            session = await _open_calls_session(cfg)
            live_cache[_LIVE_SESSION_CACHE_KEY] = session
            try:
                pupr_rows, pkomm_rows = await _fetch_from_session(session)
                state_lookup = session.state_lookup
            except Exception:
                if live_cache.get(_LIVE_SESSION_CACHE_KEY) is session:
                    live_cache.pop(_LIVE_SESSION_CACHE_KEY, None)
                with suppress(Exception):
                    await session.aclose()
                raise
    else:
        session = await _open_calls_session(cfg)
        try:
            pupr_rows, pkomm_rows = await _fetch_from_session(session)
            state_lookup = session.state_lookup
        finally:
            await session.aclose()

    description_by_number: dict[str, str]
    tariff_index: TariffPrefixIndex
    if live_cache is not None:
        now_mono = time.monotonic()
        cached_lookups = live_cache.get(_LIVE_LOOKUPS_CACHE_KEY)
        if (
            isinstance(cached_lookups, tuple)
            and len(cached_lookups) == 3
            and now_mono < cached_lookups[0]
        ):
            description_by_number = cached_lookups[1]
            tariff_index = cached_lookups[2]
        else:
            description_by_number = await fetch_equipment_description_by_number(ctx.pool)
            tariff_index = await fetch_tariff_lookup_index(ctx.pool)
            live_cache[_LIVE_LOOKUPS_CACHE_KEY] = (
                time.monotonic() + _LIVE_LOOKUPS_TTL_SECONDS,
                description_by_number,
                tariff_index,
            )
    else:
        description_by_number = await fetch_equipment_description_by_number(ctx.pool)
        tariff_index = await fetch_tariff_lookup_index(ctx.pool)

    records = build_active_call_records(
        pupr_rows=pupr_rows,
        pkomm_rows=pkomm_rows,
        description_by_number=description_by_number,
        state_lookup=state_lookup,
        tariff_index=tariff_index,
    )
    snapshot = tuple(sorted((tuple(r) for r in records), key=lambda r: str(r[0])))
    if live_cache is not None and _LIVE_SNAPSHOT_CACHE_KEY in live_cache:
        if live_cache[_LIVE_SNAPSHOT_CACHE_KEY] == snapshot:
            ctx.data_changed = False
            return len(records)

    loaded = await load_rtu_active_calls_into_db(ctx.pool, records=records)
    if live_cache is not None:
        live_cache[_LIVE_SNAPSHOT_CACHE_KEY] = snapshot
    logger.debug("Loaded %d live RTU active call rows", loaded)
    return loaded
