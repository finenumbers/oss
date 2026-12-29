from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

import asyncpg

from app.core.block_contract import CollectorContext, quote_ident
from app.core.migrations import MIGRATION_ADVISORY_LOCK_NS
from app.db import BLOCK_UPDATED_CHANNEL
from blocks.rtu.calls_collector import (
    fetch_equipment_description_by_number,
    lookup_party_description,
)
from blocks.rtu_cdr.month_scope import MONTH_CONTROL_ID, month_bounds_naive_utc, parse_month_key
from blocks.smg_cdr.config import SMG_CDR_DETAILS_BLOCK_ID
from blocks.smg_cdr.scope import (
    ALL_FILES_NODE_VALUE,
    NODE_CONTROL_ID,
    UNASSIGNED_NODE_VALUE,
    VIEW_KEY_DETAILS,
    increment_monthly_node_stats,
    rebuild_monthly_node_stats,
    refresh_monthly_node_stats_for_slices,
)
from blocks.smg_syslog.config import load_antifraud_servers_by_ip
from blocks.smg_syslog.parser import (
    AF_CATEGORY_BLOCKED,
    AF_CATEGORY_NONE,
    normalize_unique_tag,
    summarize_antifraud_exchange,
)

logger = logging.getLogger("oss.smg_cdr.details")

_COPY_BATCH_SIZE = 50_000
_BACKFILL_CHUNK_SIZE = 50_000
_PARTY_BACKFILL_SCOPE = "block:block_smg_cdr"
_PARTY_BACKFILL_VERSION = "backfill_009_party_columns_v1"
_ANTIFRAUD_BACKFILL_VERSION = "backfill_010_antifraud_columns_v1"
_ANTIFRAUD_MULTISERVER_BACKFILL_VERSION = "backfill_011_antifraud_multiserver_v1"

SMG_CALL_CATEGORY_INCOMING = "Входящий"
SMG_CALL_CATEGORY_OUTGOING = "Исходящий"
SMG_CALL_CATEGORY_INTERNAL = "Внутренний"
SMG_CALL_CATEGORY_TRANSIT = "Транзит"

SMG_CALL_STATUS_SUCCESS = "Успешный"
SMG_CALL_STATUS_FAILED = "Неуспешный"

_RTU_TRUNK_RE = re.compile(r"(?:^|[_\-\s])rtu$", re.IGNORECASE)

SMG_RELEASE_SIDE_LABELS: Mapping[str, str] = {
    "originate": "Абонент А",
    "calling": "Абонент А",
    "answer": "Абонент Б",
    "called": "Абонент Б",
    "system": "Шлюз",
    "gateway": "Шлюз",
    "smg": "Шлюз",
    "local": "Шлюз",
    "internal": "Шлюз",
}

SMG_CDR_DETAILS_COPY_COLUMNS: tuple[str, ...] = (
    "file_id",
    "source_marker",
    "call_time",
    "record_uid",
    "call_date",
    "call_hms",
    "category",
    "call_status",
    "a_number",
    "a_party",
    "b_number",
    "b_party",
    "redirect_number",
    "duration_sec",
    "wait_sec",
    "in_trunk",
    "out_trunk",
    "release_code",
    "release_side",
    "release_success",
    "radius_acct_session_id",
    "rejecting_radius_server",
    "antifraud_status",
    "antifraud_attempt_status",
    "af_delay_dev",
    "af_delay_prod",
    "af_delay_parking",
)

_COPY_COLUMNS_SQL = ", ".join(quote_ident(col) for col in SMG_CDR_DETAILS_COPY_COLUMNS)

_INSERT_DETAILS_DO_NOTHING_SQL = f"""
WITH ins AS (
    INSERT INTO block_smg_cdr.cdr_details ({_COPY_COLUMNS_SQL})
    SELECT {_COPY_COLUMNS_SQL}
    FROM _smg_cdr_details_stage
    ON CONFLICT (call_time, source_marker, record_uid) DO NOTHING
    RETURNING call_time, source_marker
)
SELECT
    to_char(date_trunc('month', call_time), 'YYYY-MM') AS month_key,
    source_marker,
    COUNT(*)::bigint AS cnt
FROM ins
GROUP BY 1, 2
"""

_UPSERT_DETAILS_SQL = f"""
WITH ins AS (
    INSERT INTO block_smg_cdr.cdr_details ({_COPY_COLUMNS_SQL})
    SELECT {_COPY_COLUMNS_SQL}
    FROM _smg_cdr_details_stage
    ON CONFLICT (call_time, source_marker, record_uid) DO UPDATE SET
        file_id = EXCLUDED.file_id,
        call_date = EXCLUDED.call_date,
        call_hms = EXCLUDED.call_hms,
        category = EXCLUDED.category,
        call_status = EXCLUDED.call_status,
        a_number = EXCLUDED.a_number,
        a_party = EXCLUDED.a_party,
        b_number = EXCLUDED.b_number,
        b_party = EXCLUDED.b_party,
        redirect_number = EXCLUDED.redirect_number,
        duration_sec = EXCLUDED.duration_sec,
        wait_sec = EXCLUDED.wait_sec,
        in_trunk = EXCLUDED.in_trunk,
        out_trunk = EXCLUDED.out_trunk,
        release_code = EXCLUDED.release_code,
        release_side = EXCLUDED.release_side,
        release_success = EXCLUDED.release_success,
        radius_acct_session_id = EXCLUDED.radius_acct_session_id,
        rejecting_radius_server = EXCLUDED.rejecting_radius_server,
        antifraud_status = EXCLUDED.antifraud_status,
        antifraud_attempt_status = EXCLUDED.antifraud_attempt_status,
        af_delay_dev = EXCLUDED.af_delay_dev,
        af_delay_prod = EXCLUDED.af_delay_prod,
        af_delay_parking = EXCLUDED.af_delay_parking
    RETURNING 1
)
SELECT COUNT(*) FROM ins
"""

_RAW_SOURCE_COLUMNS_SQL = """
    id,
    file_id,
    source_marker,
    call_time,
    record_uid,
    setup_time,
    connect_time,
    disconnect_time,
    duration,
    release_cause,
    call_release_info,
    release_side_mark,
    incoming_description,
    outgoing_description,
    incoming_cgpn,
    outgoing_cgpn,
    incoming_cdpn,
    outgoing_cdpn,
    incoming_redirecting_number,
    outgoing_redirecting_number,
    radius_acct_session_id,
    rejecting_radius_server
"""


def _clean_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def is_rtu_trunk_name(name: str | None) -> bool:
    """Return True when an SMG trunk description denotes the internal RTU leg (`*_RTU`)."""
    cleaned = _clean_str(name)
    if not cleaned:
        return False
    return bool(_RTU_TRUNK_RE.search(cleaned))


def classify_smg_call_category(in_trunk: str | None, out_trunk: str | None) -> str:
    """Classify an SMG trunk gateway call relative to the internal `*_RTU` leg."""
    in_clean = _clean_str(in_trunk)
    out_clean = _clean_str(out_trunk)
    in_rtu = is_rtu_trunk_name(in_clean)
    out_rtu = is_rtu_trunk_name(out_clean)

    if in_rtu and out_rtu:
        return SMG_CALL_CATEGORY_INTERNAL
    if in_rtu:
        return SMG_CALL_CATEGORY_OUTGOING
    if out_rtu:
        return SMG_CALL_CATEGORY_INCOMING
    if in_clean and not out_clean:
        return SMG_CALL_CATEGORY_INCOMING
    return SMG_CALL_CATEGORY_TRANSIT


def compute_smg_call_status(duration_sec: int) -> str:
    return SMG_CALL_STATUS_SUCCESS if int(duration_sec) > 0 else SMG_CALL_STATUS_FAILED


def compute_smg_wait_sec(
    setup_time: datetime | None,
    connect_time: datetime | None,
    disconnect_time: datetime | None,
) -> int | None:
    """Compute ringing / post-dial wait time in whole seconds without timezone shifts."""
    if setup_time is None:
        return None
    end_ts = connect_time or disconnect_time
    if end_ts is None:
        return None
    delta = int(round((end_ts - setup_time).total_seconds()))
    return max(0, delta)


def format_smg_release_code(
    release_cause: int | None,
    call_release_info: str | None,
) -> str | None:
    info = _clean_str(call_release_info)
    if release_cause is not None and info:
        return f"{int(release_cause)} — {info}"
    if release_cause is not None:
        return str(int(release_cause))
    return info


def format_smg_release_side(release_side_mark: str | None) -> str | None:
    cleaned = _clean_str(release_side_mark)
    if not cleaned:
        return None
    return SMG_RELEASE_SIDE_LABELS.get(cleaned.lower(), cleaned)


def build_smg_cdr_detail_record(
    raw_row: Mapping[str, Any],
    description_by_number: Mapping[str, str] | None = None,
    antifraud_status_by_sid: Mapping[str, Any] | None = None,
) -> tuple[datetime, tuple[Any, ...]]:
    """Transform one `block_smg_cdr.raw_cdrs` row into a `block_smg_cdr.cdr_details` tuple."""
    call_time: datetime = raw_row["call_time"]
    call_date = call_time.date()
    call_hms = call_time.strftime("%H:%M:%S")

    in_trunk = _clean_str(raw_row.get("incoming_description"))
    out_trunk = _clean_str(raw_row.get("outgoing_description"))
    category = classify_smg_call_category(in_trunk, out_trunk)

    raw_duration = raw_row.get("duration")
    duration_sec = max(0, int(raw_duration)) if raw_duration is not None else 0
    call_status = compute_smg_call_status(duration_sec)

    # Prefer normalized outgoing numbers (canonical 11-digit 7xxxxxxxxxx on all 4 gateways),
    # falling back to incoming numbers on unrouted/early-rejected calls.
    a_number = _clean_str(raw_row.get("outgoing_cgpn")) or _clean_str(raw_row.get("incoming_cgpn"))
    b_number = _clean_str(raw_row.get("outgoing_cdpn")) or _clean_str(raw_row.get("incoming_cdpn"))
    desc_map = description_by_number or {}
    a_party = lookup_party_description(a_number, desc_map)
    b_party = lookup_party_description(b_number, desc_map)
    redirect_number = _clean_str(raw_row.get("outgoing_redirecting_number")) or _clean_str(
        raw_row.get("incoming_redirecting_number")
    )

    wait_sec = compute_smg_wait_sec(
        raw_row.get("setup_time"),
        raw_row.get("connect_time"),
        raw_row.get("disconnect_time"),
    )

    raw_cause = raw_row.get("release_cause")
    release_code = format_smg_release_code(raw_cause, raw_row.get("call_release_info"))
    release_side = format_smg_release_side(raw_row.get("release_side_mark"))
    release_success = raw_cause is not None and int(raw_cause) == 16

    radius_sid = _clean_str(raw_row.get("radius_acct_session_id"))
    rejecting_srv = _clean_str(raw_row.get("rejecting_radius_server"))
    af_map = antifraud_status_by_sid or {}
    af_entry = af_map.get(radius_sid) if radius_sid else None
    antifraud_status = ""
    antifraud_attempt_status: str | None = None
    af_delay_dev: str | None = None
    af_delay_prod: str | None = None
    af_delay_parking: str | None = None
    if isinstance(af_entry, Mapping):
        antifraud_status = str(af_entry.get("category") or "")
        antifraud_attempt_status = af_entry.get("exchange_status")
        delays = af_entry.get("delays") if isinstance(af_entry.get("delays"), Mapping) else {}
        af_delay_dev = delays.get("dev")
        af_delay_prod = delays.get("prod")
        af_delay_parking = delays.get("parking")
        if rejecting_srv and antifraud_status in ("", AF_CATEGORY_NONE, "Отказ не применён"):
            antifraud_status = AF_CATEGORY_BLOCKED
    elif isinstance(af_entry, str):
        antifraud_status = af_entry

    if not antifraud_status:
        antifraud_status = AF_CATEGORY_BLOCKED if rejecting_srv else AF_CATEGORY_NONE

    record = (
        int(raw_row["file_id"]),
        str(raw_row["source_marker"]),
        call_time,
        str(raw_row["record_uid"]),
        call_date,
        call_hms,
        category,
        call_status,
        a_number,
        a_party,
        b_number,
        b_party,
        redirect_number,
        duration_sec,
        wait_sec,
        in_trunk,
        out_trunk,
        release_code,
        release_side,
        release_success,
        radius_sid,
        rejecting_srv,
        antifraud_status,
        antifraud_attempt_status,
        af_delay_dev,
        af_delay_prod,
        af_delay_parking,
    )
    return call_time, record


async def _fetch_antifraud_status_by_sid(
    conn: asyncpg.Connection,
    raw_rows: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Batch-resolve full multi-server AntiFraud summaries from `block_smg_syslog.antifraud_transactions`."""
    sids = sorted(
        {
            sid
            for r in raw_rows
            if (sid := _clean_str(r.get("radius_acct_session_id"))) is not None
        }
    )
    if not sids:
        return {}
    has_af = await conn.fetchval(
        "SELECT to_regclass('block_smg_syslog.antifraud_transactions') IS NOT NULL"
    )
    if not has_af:
        return {}

    rejecting_by_sid: dict[str, str] = {}
    for r in raw_rows:
        sid = _clean_str(r.get("radius_acct_session_id"))
        rej = _clean_str(r.get("rejecting_radius_server"))
        if sid and rej:
            rejecting_by_sid[sid] = rej

    tags_by_sid: dict[str, str] = {}
    unique_tags: list[str] = []
    seen_tags: set[str] = set()
    for sid in sids:
        nt = normalize_unique_tag(sid)
        if nt:
            tags_by_sid[sid] = nt
            if nt not in seen_tags:
                seen_tags.add(nt)
                unique_tags.append(nt)

    servers_by_ip = await load_antifraud_servers_by_ip(conn)
    rows = await conn.fetch(
        """
        SELECT
            id, event_time, packet_kind, request_id, radius_server,
            request_type, acct_session_id, h323_conf_id, unique_tag,
            reply_status, reply_time_ms, release_cause,
            send_count, attempts, retries_exhausted, call_released,
            CASE
                WHEN NOT call_released
                 AND release_cause IS NULL
                 AND lower(COALESCE(reply_status, '')) IN ('reject', 'timeout')
                THEN raw_lines
                ELSE NULL
            END AS raw_lines
        FROM block_smg_syslog.antifraud_transactions
        WHERE h323_conf_id = ANY($1::text[])
           OR acct_session_id = ANY($1::text[])
           OR unique_tag = ANY($2::text[])
        ORDER BY event_time ASC, id ASC
        """,
        sids,
        unique_tags,
    )

    txs_by_lookup: dict[str, list[Any]] = {}
    for row in rows:
        keys: set[str] = set()
        h323 = _clean_str(row["h323_conf_id"])
        if h323:
            keys.add(h323)
            nt = normalize_unique_tag(h323)
            if nt:
                keys.add(nt)
        acct = _clean_str(row["acct_session_id"])
        if acct:
            keys.add(acct)
        utag = _clean_str(row["unique_tag"])
        if utag:
            keys.add(utag.lower())
        for k in keys:
            txs_by_lookup.setdefault(k, []).append(row)

    result: dict[str, dict[str, Any]] = {}
    for sid in sids:
        matched: list[Any] = []
        seen_ids: set[int] = set()
        for k in (sid, tags_by_sid.get(sid)):
            if not k:
                continue
            for tr in txs_by_lookup.get(k, ()):
                tid = int(tr["id"])
                if tid not in seen_ids:
                    seen_ids.add(tid)
                    matched.append(tr)
        if not matched:
            continue
        matched.sort(key=lambda r: (r["event_time"], int(r["id"])))
        result[sid] = summarize_antifraud_exchange(
            matched,
            servers_by_ip,
            rejecting_radius_server=rejecting_by_sid.get(sid),
        )
    return result


async def ensure_smg_cdr_details_partitions(
    conn: asyncpg.Connection,
    months: set[tuple[int, int]] | Sequence[tuple[int, int]],
) -> None:
    """Create monthly `cdr_details` partitions in short statements before any bulk COPY transaction."""
    for year, month in sorted(set(months)):
        await conn.execute(
            "SELECT block_smg_cdr.ensure_cdr_details_partition($1::timestamp)",
            datetime(year, month, 1, 0, 0, 0),
        )


async def _write_smg_detail_records_in_tx(
    conn: asyncpg.Connection,
    raw_rows: Sequence[Mapping[str, Any]],
    description_by_number: Mapping[str, str] | None = None,
    *,
    upsert: bool = False,
    ensure_partitions: bool = True,
    refresh_stats: bool = True,
) -> tuple[int, set[tuple[int, int]]]:
    """COPY into a temp staging table and insert/upsert into `cdr_details`."""
    if not raw_rows:
        return 0, set()

    desc_map = description_by_number or {}
    af_status_map = await _fetch_antifraud_status_by_sid(conn, raw_rows)
    months: set[tuple[int, int]] = set()
    records: list[tuple[Any, ...]] = []
    for raw_row in raw_rows:
        call_dt, rec = build_smg_cdr_detail_record(raw_row, desc_map, af_status_map)
        months.add((call_dt.year, call_dt.month))
        records.append(rec)

    if ensure_partitions:
        await ensure_smg_cdr_details_partitions(conn, months)

    await conn.execute(
        f"""
        CREATE TEMP TABLE _smg_cdr_details_stage ON COMMIT DROP AS
        SELECT {_COPY_COLUMNS_SQL}
        FROM block_smg_cdr.cdr_details
        WHERE FALSE
        """
    )

    for start in range(0, len(records), _COPY_BATCH_SIZE):
        batch = records[start : start + _COPY_BATCH_SIZE]
        await conn.copy_records_to_table(
            "_smg_cdr_details_stage",
            records=batch,
            columns=SMG_CDR_DETAILS_COPY_COLUMNS,
        )

    if upsert:
        affected = int(await conn.fetchval(_UPSERT_DETAILS_SQL) or 0)
        if refresh_stats:
            await refresh_monthly_node_stats_for_slices(
                conn,
                view_key=VIEW_KEY_DETAILS,
                months=months,
            )
    else:
        ins_rows = await conn.fetch(_INSERT_DETAILS_DO_NOTHING_SQL)
        deltas = {
            (str(r["month_key"]), str(r["source_marker"] or "")): int(r["cnt"])
            for r in ins_rows
            if int(r["cnt"] or 0) > 0
        }
        affected = sum(deltas.values())
        if refresh_stats and deltas:
            await increment_monthly_node_stats(
                conn,
                view_key=VIEW_KEY_DETAILS,
                deltas=deltas,
            )
    return affected, months


async def sync_smg_cdr_details_for_file_in_tx(
    conn: asyncpg.Connection,
    *,
    file_id: int,
    description_by_number: Mapping[str, str] | None = None,
    min_call_time: datetime | None = None,
    max_call_time: datetime | None = None,
    ensure_partitions: bool = True,
) -> int:
    """Incrementally populate `block_smg_cdr.cdr_details` for all `raw_cdrs` rows belonging to `file_id`."""
    has_details = await conn.fetchval(
        "SELECT to_regclass('block_smg_cdr.cdr_details') IS NOT NULL"
    )
    if not has_details:
        return 0

    if min_call_time is not None and max_call_time is not None:
        raw_rows = await conn.fetch(
            f"""
            SELECT {_RAW_SOURCE_COLUMNS_SQL}
            FROM block_smg_cdr.raw_cdrs
            WHERE file_id = $1
              AND call_time >= $2
              AND call_time <= $3
            ORDER BY call_time ASC, id ASC
            """,
            file_id,
            min_call_time,
            max_call_time,
        )
    else:
        raw_rows = await conn.fetch(
            f"""
            SELECT {_RAW_SOURCE_COLUMNS_SQL}
            FROM block_smg_cdr.raw_cdrs
            WHERE file_id = $1
            ORDER BY call_time ASC, id ASC
            """,
            file_id,
        )
    if not raw_rows:
        return 0
    inserted, _months = await _write_smg_detail_records_in_tx(
        conn,
        raw_rows,
        description_by_number,
        upsert=False,
        ensure_partitions=ensure_partitions,
    )
    return inserted


async def notify_smg_cdr_details_updated(pool: asyncpg.Pool) -> int:
    """Update `core.block_state` for `smg_cdr_details` and broadcast PG NOTIFY for live SSE."""
    now = datetime.now(timezone.utc)
    async with pool.acquire() as conn:
        has_details = await conn.fetchval(
            "SELECT to_regclass('block_smg_cdr.cdr_details') IS NOT NULL"
        )
        if not has_details:
            return 0
        total_rows = int(
            await conn.fetchval(
                """
                SELECT COALESCE(SUM(row_count), 0)::bigint
                FROM block_smg_cdr.monthly_node_stats
                WHERE view_key = $1
                """,
                VIEW_KEY_DETAILS,
            )
            or 0
        )
        version: int = await conn.fetchval(
            """
            INSERT INTO core.block_state (
                block_id, data_version, sync_status, last_synced_at, last_error, row_count_estimate, updated_at
            )
            VALUES ($1, 1, 'ok', $2, NULL, $3, $2)
            ON CONFLICT (block_id) DO UPDATE SET
                data_version = core.block_state.data_version + 1,
                sync_status = 'ok',
                last_synced_at = $2,
                last_error = NULL,
                row_count_estimate = $3,
                updated_at = $2
            RETURNING data_version
            """,
            SMG_CDR_DETAILS_BLOCK_ID,
            now,
            total_rows,
        )
        payload = json.dumps(
            {
                "block_id": SMG_CDR_DETAILS_BLOCK_ID,
                "version": version,
                "sync_status": "ok",
                "last_error": None,
                "ts": now.isoformat(),
            }
        )
        await conn.execute("SELECT pg_notify($1, $2)", BLOCK_UPDATED_CHANNEL, payload)
    return total_rows


async def backfill_missing_smg_cdr_details(pool: asyncpg.Pool) -> int:
    """Backfill any `raw_cdrs` rows not yet present in `cdr_details` and sync `monthly_node_stats`."""
    async with pool.acquire() as conn:
        has_details = await conn.fetchval(
            "SELECT to_regclass('block_smg_cdr.cdr_details') IS NOT NULL"
        )
        if not has_details:
            return 0
        raw_count = int(await conn.fetchval("SELECT COUNT(*) FROM block_smg_cdr.raw_cdrs") or 0)
        det_count = int(await conn.fetchval("SELECT COUNT(*) FROM block_smg_cdr.cdr_details") or 0)

    if raw_count == 0:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await rebuild_monthly_node_stats(conn, view_key=VIEW_KEY_DETAILS)
        return 0

    if det_count >= raw_count:
        async with pool.acquire() as conn:
            has_stats = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM block_smg_cdr.monthly_node_stats WHERE view_key = $1)",
                VIEW_KEY_DETAILS,
            )
            if not has_stats:
                async with conn.transaction():
                    await rebuild_monthly_node_stats(conn, view_key=VIEW_KEY_DETAILS)
        return det_count

    description_by_number = await fetch_equipment_description_by_number(pool)
    total_inserted = 0
    while True:
        async with pool.acquire() as conn:
            missing_rows = await conn.fetch(
                f"""
                SELECT
                    r.id,
                    r.file_id,
                    r.source_marker,
                    r.call_time,
                    r.record_uid,
                    r.setup_time,
                    r.connect_time,
                    r.disconnect_time,
                    r.duration,
                    r.release_cause,
                    r.call_release_info,
                    r.release_side_mark,
                    r.incoming_description,
                    r.outgoing_description,
                    r.incoming_cgpn,
                    r.outgoing_cgpn,
                    r.incoming_cdpn,
                    r.outgoing_cdpn,
                    r.incoming_redirecting_number,
                    r.outgoing_redirecting_number,
                    r.radius_acct_session_id,
                    r.rejecting_radius_server
                FROM block_smg_cdr.raw_cdrs r
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM block_smg_cdr.cdr_details d
                    WHERE d.call_time = r.call_time
                      AND d.source_marker = r.source_marker
                      AND d.record_uid = r.record_uid
                )
                ORDER BY r.call_time ASC, r.id ASC
                LIMIT $1
                """,
                _BACKFILL_CHUNK_SIZE,
            )
            if not missing_rows:
                break
            chunk_months = {(r["call_time"].year, r["call_time"].month) for r in missing_rows}
            await ensure_smg_cdr_details_partitions(conn, chunk_months)
            async with conn.transaction():
                inserted, _months = await _write_smg_detail_records_in_tx(
                    conn,
                    missing_rows,
                    description_by_number,
                    upsert=False,
                    ensure_partitions=False,
                    refresh_stats=False,
                )
                total_inserted += inserted
            if len(missing_rows) < _BACKFILL_CHUNK_SIZE:
                break

    async with pool.acquire() as conn:
        async with conn.transaction():
            await rebuild_monthly_node_stats(conn, view_key=VIEW_KEY_DETAILS)
        if total_inserted > 0:
            await conn.execute("ANALYZE block_smg_cdr.cdr_details")
        final_count = int(
            await conn.fetchval(
                """
                SELECT COALESCE(SUM(row_count), 0)::bigint
                FROM block_smg_cdr.monthly_node_stats
                WHERE view_key = $1
                """,
                VIEW_KEY_DETAILS,
            )
            or 0
        )

    if total_inserted > 0:
        logger.info("Backfilled %d SMG CDR detail row(s) (total=%d)", total_inserted, final_count)
    return final_count


async def recalculate_smg_cdr_details(
    pool: asyncpg.Pool,
    *,
    month_key: str | None = None,
    source_marker: str | None = None,
) -> dict[str, int]:
    """Recompute `block_smg_cdr.cdr_details` from `raw_cdrs` and current RTU equipment descriptions in bounded 50k chunks."""
    description_by_number = await fetch_equipment_description_by_number(pool)
    clean_marker = _clean_str(source_marker)
    if clean_marker in (ALL_FILES_NODE_VALUE, UNASSIGNED_NODE_VALUE):
        clean_marker = None

    async with pool.acquire() as conn:
        if month_key:
            year, month, _ = parse_month_key(month_key)
            target_months = [(year, month)]
        else:
            if clean_marker:
                month_rows = await conn.fetch(
                    """
                    SELECT DISTINCT
                        EXTRACT(YEAR FROM call_time)::int AS y,
                        EXTRACT(MONTH FROM call_time)::int AS m
                    FROM block_smg_cdr.raw_cdrs
                    WHERE source_marker = $1
                    ORDER BY 1 ASC, 2 ASC
                    """,
                    clean_marker,
                )
            else:
                month_rows = await conn.fetch(
                    """
                    SELECT DISTINCT
                        EXTRACT(YEAR FROM call_time)::int AS y,
                        EXTRACT(MONTH FROM call_time)::int AS m
                    FROM block_smg_cdr.raw_cdrs
                    ORDER BY 1 ASC, 2 ASC
                    """
                )
            target_months = [(int(r["y"]), int(r["m"])) for r in month_rows]

    updated_total = 0
    for year, month in target_months:
        start, end = month_bounds_naive_utc(year, month)
        async with pool.acquire() as conn:
            await ensure_smg_cdr_details_partitions(conn, [(year, month)])

        cursor_ts: datetime | None = None
        cursor_id: int | None = None
        while True:
            async with pool.acquire() as conn:
                if clean_marker:
                    if cursor_ts is None:
                        raw_rows = await conn.fetch(
                            f"""
                            SELECT {_RAW_SOURCE_COLUMNS_SQL}
                            FROM block_smg_cdr.raw_cdrs
                            WHERE call_time >= $1 AND call_time < $2
                              AND source_marker = $3
                            ORDER BY call_time ASC, id ASC
                            LIMIT $4
                            """,
                            start,
                            end,
                            clean_marker,
                            _BACKFILL_CHUNK_SIZE,
                        )
                    else:
                        raw_rows = await conn.fetch(
                            f"""
                            SELECT {_RAW_SOURCE_COLUMNS_SQL}
                            FROM block_smg_cdr.raw_cdrs
                            WHERE call_time >= $1 AND call_time < $2
                              AND source_marker = $3
                              AND (call_time, id) > ($4, $5)
                            ORDER BY call_time ASC, id ASC
                            LIMIT $6
                            """,
                            start,
                            end,
                            clean_marker,
                            cursor_ts,
                            cursor_id,
                            _BACKFILL_CHUNK_SIZE,
                        )
                else:
                    if cursor_ts is None:
                        raw_rows = await conn.fetch(
                            f"""
                            SELECT {_RAW_SOURCE_COLUMNS_SQL}
                            FROM block_smg_cdr.raw_cdrs
                            WHERE call_time >= $1 AND call_time < $2
                            ORDER BY call_time ASC, id ASC
                            LIMIT $3
                            """,
                            start,
                            end,
                            _BACKFILL_CHUNK_SIZE,
                        )
                    else:
                        raw_rows = await conn.fetch(
                            f"""
                            SELECT {_RAW_SOURCE_COLUMNS_SQL}
                            FROM block_smg_cdr.raw_cdrs
                            WHERE call_time >= $1 AND call_time < $2
                              AND (call_time, id) > ($3, $4)
                            ORDER BY call_time ASC, id ASC
                            LIMIT $5
                            """,
                            start,
                            end,
                            cursor_ts,
                            cursor_id,
                            _BACKFILL_CHUNK_SIZE,
                        )

                if not raw_rows:
                    break

                async with conn.transaction():
                    affected, _months = await _write_smg_detail_records_in_tx(
                        conn,
                        raw_rows,
                        description_by_number,
                        upsert=True,
                        ensure_partitions=False,
                        refresh_stats=False,
                    )
                    updated_total += affected

                last = raw_rows[-1]
                cursor_ts = last["call_time"]
                cursor_id = int(last["id"])
                if len(raw_rows) < _BACKFILL_CHUNK_SIZE:
                    break

        async with pool.acquire() as conn:
            async with conn.transaction():
                await refresh_monthly_node_stats_for_slices(
                    conn,
                    view_key=VIEW_KEY_DETAILS,
                    months=[(year, month)],
                )

    async with pool.acquire() as conn:
        if month_key is None and clean_marker is None:
            async with conn.transaction():
                await rebuild_monthly_node_stats(conn, view_key=VIEW_KEY_DETAILS)
        if updated_total > 0:
            await conn.execute("ANALYZE block_smg_cdr.cdr_details")
        total_rows = int(
            await conn.fetchval(
                """
                SELECT COALESCE(SUM(row_count), 0)::bigint
                FROM block_smg_cdr.monthly_node_stats
                WHERE view_key = $1
                """,
                VIEW_KEY_DETAILS,
            )
            or 0
        )

    logger.info(
        "Recalculated SMG CDR details (month=%s, node=%s): updated=%d, total=%d",
        month_key or "all",
        clean_marker or "all",
        updated_total,
        total_rows,
    )
    return {"updated": updated_total, "total": total_rows}


async def _ensure_party_columns_backfill_once(pool: asyncpg.Pool) -> None:
    """One-time idempotent recalculation of existing `cdr_details` rows to populate `a_party`/`b_party`."""
    lock_key = f"{_PARTY_BACKFILL_SCOPE}:{_PARTY_BACKFILL_VERSION}"
    async with pool.acquire() as conn:
        await conn.execute(
            "SELECT pg_advisory_lock($1, hashtext($2))",
            MIGRATION_ADVISORY_LOCK_NS,
            lock_key,
        )
        try:
            already = await conn.fetchval(
                "SELECT 1 FROM core.schema_migrations WHERE scope = $1 AND version = $2",
                _PARTY_BACKFILL_SCOPE,
                _PARTY_BACKFILL_VERSION,
            )
            if already is not None:
                return

            has_details = await conn.fetchval(
                "SELECT to_regclass('block_smg_cdr.cdr_details') IS NOT NULL"
            )
            if not has_details:
                return

            det_count = int(
                await conn.fetchval("SELECT COUNT(*) FROM block_smg_cdr.cdr_details") or 0
            )
            if det_count > 0:
                has_equipment = await conn.fetchval(
                    "SELECT to_regclass('block_rtu.equipment') IS NOT NULL"
                )
                if not has_equipment:
                    return
                eq_count = int(
                    await conn.fetchval(
                        """
                        SELECT COUNT(*)
                        FROM block_rtu.equipment
                        WHERE description IS NOT NULL AND BTRIM(description) <> ''
                        """
                    )
                    or 0
                )
                if eq_count == 0:
                    return
                await recalculate_smg_cdr_details(pool, month_key=None, source_marker=None)
                await notify_smg_cdr_details_updated(pool)

            await conn.execute(
                """
                INSERT INTO core.schema_migrations (scope, version)
                VALUES ($1, $2)
                ON CONFLICT DO NOTHING
                """,
                _PARTY_BACKFILL_SCOPE,
                _PARTY_BACKFILL_VERSION,
            )
        finally:
            if not conn.is_closed():
                await conn.execute(
                    "SELECT pg_advisory_unlock($1, hashtext($2))",
                    MIGRATION_ADVISORY_LOCK_NS,
                    lock_key,
                )


async def _ensure_antifraud_columns_backfill_once(pool: asyncpg.Pool) -> None:
    """One-time idempotent backfill of `radius_acct_session_id`, `rejecting_radius_server`, `antifraud_status`."""
    lock_key = f"{_PARTY_BACKFILL_SCOPE}:{_ANTIFRAUD_BACKFILL_VERSION}"
    async with pool.acquire() as conn:
        await conn.execute(
            "SELECT pg_advisory_lock($1, hashtext($2))",
            MIGRATION_ADVISORY_LOCK_NS,
            lock_key,
        )
        try:
            already = await conn.fetchval(
                "SELECT 1 FROM core.schema_migrations WHERE scope = $1 AND version = $2",
                _PARTY_BACKFILL_SCOPE,
                _ANTIFRAUD_BACKFILL_VERSION,
            )
            if already is not None:
                return

            has_details = await conn.fetchval(
                "SELECT to_regclass('block_smg_cdr.cdr_details') IS NOT NULL"
            )
            if not has_details:
                return

            det_count = int(
                await conn.fetchval("SELECT COUNT(*) FROM block_smg_cdr.cdr_details") or 0
            )
            if det_count > 0:
                await recalculate_smg_cdr_details(pool, month_key=None, source_marker=None)
                await notify_smg_cdr_details_updated(pool)

            await conn.execute(
                """
                INSERT INTO core.schema_migrations (scope, version)
                VALUES ($1, $2)
                ON CONFLICT DO NOTHING
                """,
                _PARTY_BACKFILL_SCOPE,
                _ANTIFRAUD_BACKFILL_VERSION,
            )
        finally:
            if not conn.is_closed():
                await conn.execute(
                    "SELECT pg_advisory_unlock($1, hashtext($2))",
                    MIGRATION_ADVISORY_LOCK_NS,
                    lock_key,
                )


_AF_REFRESH_BATCH_SIZE = 2000


async def _refresh_antifraud_cdr_batch_in_tx(
    conn: asyncpg.Connection,
    cdr_rows: Sequence[Any],
    servers_by_ip: Mapping[str, Any],
    *,
    has_af: bool,
) -> int:
    """Recompute and bulk-update changed AntiFraud columns for one bounded batch of `cdr_details` rows."""
    if not cdr_rows:
        return 0

    txs_by_key: dict[str, list[Any]] = {}
    if has_af:
        batch_sids: set[str] = set()
        batch_tags: set[str] = set()
        for cr in cdr_rows:
            rsid = _clean_str(cr["radius_acct_session_id"])
            if not rsid:
                continue
            batch_sids.add(rsid)
            rtag = normalize_unique_tag(rsid)
            if rtag:
                batch_tags.add(rtag)

        if batch_sids or batch_tags:
            tx_rows = await conn.fetch(
                """
                SELECT
                    id, event_time, packet_kind, request_id, radius_server,
                    request_type, acct_session_id, h323_conf_id, unique_tag,
                    reply_status, reply_time_ms, release_cause,
                    send_count, attempts, retries_exhausted, call_released,
                    CASE
                        WHEN NOT call_released
                         AND release_cause IS NULL
                         AND lower(COALESCE(reply_status, '')) IN ('reject', 'timeout')
                        THEN raw_lines
                        ELSE NULL
                    END AS raw_lines
                FROM block_smg_syslog.antifraud_transactions
                WHERE h323_conf_id = ANY($1::text[])
                   OR acct_session_id = ANY($1::text[])
                   OR unique_tag = ANY($2::text[])
                ORDER BY event_time ASC, id ASC
                """,
                sorted(batch_sids),
                sorted(batch_tags),
            )
            for tr in tx_rows:
                keys: set[str] = set()
                h323 = _clean_str(tr["h323_conf_id"])
                if h323:
                    keys.add(h323)
                    nt = normalize_unique_tag(h323)
                    if nt:
                        keys.add(nt)
                acct = _clean_str(tr["acct_session_id"])
                if acct:
                    keys.add(acct)
                utag = _clean_str(tr["unique_tag"])
                if utag:
                    keys.add(utag.lower())
                for k in keys:
                    txs_by_key.setdefault(k, []).append(tr)

    upd_ids: list[int] = []
    upd_times: list[datetime] = []
    upd_statuses: list[str] = []
    upd_att_statuses: list[str | None] = []
    upd_dev: list[str | None] = []
    upd_prod: list[str | None] = []
    upd_parking: list[str | None] = []

    for cr in cdr_rows:
        rsid = _clean_str(cr["radius_acct_session_id"])
        rtag = normalize_unique_tag(rsid) if rsid else None
        matched: list[Any] = []
        seen_ids: set[int] = set()
        for k in (rsid, rtag):
            if not k:
                continue
            for tr in txs_by_key.get(k, ()):
                tid = int(tr["id"])
                if tid not in seen_ids:
                    seen_ids.add(tid)
                    matched.append(tr)
        matched.sort(key=lambda r: (r["event_time"], int(r["id"])))

        if matched:
            summary = summarize_antifraud_exchange(
                matched,
                servers_by_ip,
                rejecting_radius_server=cr["rejecting_radius_server"],
            )
            cat = summary["category"]
            att_st = summary["exchange_status"]
            delays = summary["delays"]
        else:
            cur = str(cr["antifraud_status"] or "")
            if cr["rejecting_radius_server"] or cur == "Reject":
                cat = AF_CATEGORY_BLOCKED
            elif cur == "Accept":
                cat = "Пропущен"
            elif cur == "Timeout":
                cat = "Нет ответа"
            else:
                cat = cur or AF_CATEGORY_NONE
            att_st = None
            delays = {"dev": None, "prod": None, "parking": None}

        if (
            cr["antifraud_status"] == cat
            and cr["antifraud_attempt_status"] == att_st
            and cr["af_delay_dev"] == delays["dev"]
            and cr["af_delay_prod"] == delays["prod"]
            and cr["af_delay_parking"] == delays["parking"]
        ):
            continue

        upd_ids.append(int(cr["id"]))
        upd_times.append(cr["call_time"])
        upd_statuses.append(cat)
        upd_att_statuses.append(att_st)
        upd_dev.append(delays["dev"])
        upd_prod.append(delays["prod"])
        upd_parking.append(delays["parking"])

    if not upd_ids:
        return 0

    await conn.execute(
        """
        UPDATE block_smg_cdr.cdr_details AS d
        SET antifraud_status = v.antifraud_status,
            antifraud_attempt_status = v.antifraud_attempt_status,
            af_delay_dev = v.af_delay_dev,
            af_delay_prod = v.af_delay_prod,
            af_delay_parking = v.af_delay_parking
        FROM unnest(
            $1::bigint[],
            $2::timestamp[],
            $3::text[],
            $4::text[],
            $5::text[],
            $6::text[],
            $7::text[]
        ) AS v(
            id,
            call_time,
            antifraud_status,
            antifraud_attempt_status,
            af_delay_dev,
            af_delay_prod,
            af_delay_parking
        )
        WHERE d.id = v.id
          AND d.call_time = v.call_time
        """,
        upd_ids,
        upd_times,
        upd_statuses,
        upd_att_statuses,
        upd_dev,
        upd_prod,
        upd_parking,
    )
    return len(upd_ids)


async def _fetch_existing_af_cdr_batch(
    conn: asyncpg.Connection,
    *,
    last_call_time: datetime | None,
    last_id: int | None,
    batch_size: int,
) -> list[Any]:
    if last_call_time is None or last_id is None:
        return await conn.fetch(
            """
            SELECT
                id, call_time, radius_acct_session_id, rejecting_radius_server,
                antifraud_status, antifraud_attempt_status,
                af_delay_dev, af_delay_prod, af_delay_parking
            FROM block_smg_cdr.cdr_details
            WHERE antifraud_status <> 'Нет'
               OR af_delay_dev IS NOT NULL
               OR af_delay_prod IS NOT NULL
               OR af_delay_parking IS NOT NULL
               OR rejecting_radius_server IS NOT NULL
            ORDER BY call_time ASC, id ASC
            LIMIT $1
            """,
            batch_size,
        )
    return await conn.fetch(
        """
        SELECT
            id, call_time, radius_acct_session_id, rejecting_radius_server,
            antifraud_status, antifraud_attempt_status,
            af_delay_dev, af_delay_prod, af_delay_parking
        FROM block_smg_cdr.cdr_details
        WHERE (
            antifraud_status <> 'Нет'
            OR af_delay_dev IS NOT NULL
            OR af_delay_prod IS NOT NULL
            OR af_delay_parking IS NOT NULL
            OR rejecting_radius_server IS NOT NULL
        )
          AND (call_time > $1 OR (call_time = $1 AND id > $2))
        ORDER BY call_time ASC, id ASC
        LIMIT $3
        """,
        last_call_time,
        last_id,
        batch_size,
    )


async def _fetch_unlinked_af_cdr_batch_by_tx_cursor(
    conn: asyncpg.Connection,
    *,
    last_tx_id: int,
    batch_size: int,
) -> tuple[list[Any], int | None]:
    tx_key_rows = await conn.fetch(
        """
        SELECT id, h323_conf_id, acct_session_id
        FROM block_smg_syslog.antifraud_transactions
        WHERE id > $1
        ORDER BY id ASC
        LIMIT $2
        """,
        last_tx_id,
        batch_size,
    )
    if not tx_key_rows:
        return [], None
    next_tx_id = int(tx_key_rows[-1]["id"])
    sids: set[str] = set()
    for row in tx_key_rows:
        h323 = _clean_str(row["h323_conf_id"])
        if h323:
            sids.add(h323)
        acct = _clean_str(row["acct_session_id"])
        if acct:
            sids.add(acct)
    if not sids:
        return [], next_tx_id
    cdr_rows = await conn.fetch(
        """
        SELECT
            id, call_time, radius_acct_session_id, rejecting_radius_server,
            antifraud_status, antifraud_attempt_status,
            af_delay_dev, af_delay_prod, af_delay_parking
        FROM block_smg_cdr.cdr_details
        WHERE antifraud_status = 'Нет'
          AND radius_acct_session_id = ANY($1::text[])
        ORDER BY call_time ASC, id ASC
        """,
        sorted(sids),
    )
    return list(cdr_rows), next_tx_id


async def refresh_smg_cdr_antifraud_columns_in_tx(
    conn: asyncpg.Connection,
    *,
    only_existing_af: bool = False,
    batch_size: int = _AF_REFRESH_BATCH_SIZE,
) -> int:
    """Recompute AntiFraud columns on `cdr_details` in bounded set-based batches within one connection."""
    has_details = await conn.fetchval(
        "SELECT to_regclass('block_smg_cdr.cdr_details') IS NOT NULL"
    )
    if not has_details:
        return 0
    has_af = await conn.fetchval(
        "SELECT to_regclass('block_smg_syslog.antifraud_transactions') IS NOT NULL"
    )
    servers_by_ip = await load_antifraud_servers_by_ip(conn) if has_af else {}

    updated = 0
    last_call_time: datetime | None = None
    last_id: int | None = None
    while True:
        batch = await _fetch_existing_af_cdr_batch(
            conn,
            last_call_time=last_call_time,
            last_id=last_id,
            batch_size=batch_size,
        )
        if not batch:
            break
        updated += await _refresh_antifraud_cdr_batch_in_tx(
            conn,
            batch,
            servers_by_ip,
            has_af=has_af,
        )
        last_call_time = batch[-1]["call_time"]
        last_id = int(batch[-1]["id"])
        if len(batch) < batch_size:
            break

    if not only_existing_af and has_af:
        last_tx_id = 0
        while True:
            extra_rows, next_tx_id = await _fetch_unlinked_af_cdr_batch_by_tx_cursor(
                conn,
                last_tx_id=last_tx_id,
                batch_size=batch_size,
            )
            if next_tx_id is None:
                break
            if extra_rows:
                updated += await _refresh_antifraud_cdr_batch_in_tx(
                    conn,
                    extra_rows,
                    servers_by_ip,
                    has_af=True,
                )
            last_tx_id = next_tx_id

    return updated


async def refresh_smg_cdr_antifraud_columns(
    pool: asyncpg.Pool,
    *,
    only_existing_af: bool = False,
    batch_size: int = _AF_REFRESH_BATCH_SIZE,
) -> int:
    """Recompute AntiFraud columns on `cdr_details` in short chunked transactions (non-blocking & deadlock-safe)."""
    async with pool.acquire() as conn:
        has_details = await conn.fetchval(
            "SELECT to_regclass('block_smg_cdr.cdr_details') IS NOT NULL"
        )
        if not has_details:
            return 0
        has_af = await conn.fetchval(
            "SELECT to_regclass('block_smg_syslog.antifraud_transactions') IS NOT NULL"
        )
        servers_by_ip = await load_antifraud_servers_by_ip(conn) if has_af else {}

    updated = 0
    last_call_time: datetime | None = None
    last_id: int | None = None
    while True:
        async with pool.acquire() as conn:
            async with conn.transaction():
                batch = await _fetch_existing_af_cdr_batch(
                    conn,
                    last_call_time=last_call_time,
                    last_id=last_id,
                    batch_size=batch_size,
                )
                if not batch:
                    break
                updated += await _refresh_antifraud_cdr_batch_in_tx(
                    conn,
                    batch,
                    servers_by_ip,
                    has_af=has_af,
                )
                last_call_time = batch[-1]["call_time"]
                last_id = int(batch[-1]["id"])
                if len(batch) < batch_size:
                    break

    if not only_existing_af and has_af:
        last_tx_id = 0
        while True:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    extra_rows, next_tx_id = await _fetch_unlinked_af_cdr_batch_by_tx_cursor(
                        conn,
                        last_tx_id=last_tx_id,
                        batch_size=batch_size,
                    )
                    if next_tx_id is None:
                        break
                    if extra_rows:
                        updated += await _refresh_antifraud_cdr_batch_in_tx(
                            conn,
                            extra_rows,
                            servers_by_ip,
                            has_af=True,
                        )
                    last_tx_id = next_tx_id

    return updated


async def _ensure_antifraud_multiserver_backfill_once(pool: asyncpg.Pool) -> None:
    """One-time idempotent backfill migrating legacy AntiFraud labels and populating attempt status & delays."""
    lock_key = f"{_PARTY_BACKFILL_SCOPE}:{_ANTIFRAUD_MULTISERVER_BACKFILL_VERSION}"
    async with pool.acquire() as conn:
        await conn.execute(
            "SELECT pg_advisory_lock($1, hashtext($2))",
            MIGRATION_ADVISORY_LOCK_NS,
            lock_key,
        )
        try:
            already = await conn.fetchval(
                "SELECT 1 FROM core.schema_migrations WHERE scope = $1 AND version = $2",
                _PARTY_BACKFILL_SCOPE,
                _ANTIFRAUD_MULTISERVER_BACKFILL_VERSION,
            )
            if already is not None:
                return

            updated = await refresh_smg_cdr_antifraud_columns(pool, only_existing_af=False)
            await conn.execute(
                """
                INSERT INTO core.schema_migrations (scope, version)
                VALUES ($1, $2)
                ON CONFLICT DO NOTHING
                """,
                _PARTY_BACKFILL_SCOPE,
                _ANTIFRAUD_MULTISERVER_BACKFILL_VERSION,
            )
            if updated > 0:
                await notify_smg_cdr_details_updated(pool)
        finally:
            if not conn.is_closed():
                await conn.execute(
                    "SELECT pg_advisory_unlock($1, hashtext($2))",
                    MIGRATION_ADVISORY_LOCK_NS,
                    lock_key,
                )


async def startup_backfill_smg_cdr_details(pool: asyncpg.Pool) -> int | None:
    count = await backfill_missing_smg_cdr_details(pool)
    await _ensure_party_columns_backfill_once(pool)
    await _ensure_antifraud_columns_backfill_once(pool)
    await _ensure_antifraud_multiserver_backfill_once(pool)
    return count


async def handle_refresh_smg_antifraud_action(
    _payload: dict[str, Any],
    ctx: CollectorContext,
) -> dict[str, Any]:
    """Background worker handler refreshing AntiFraud delay columns after RADIUS server settings change."""
    updated = await refresh_smg_cdr_antifraud_columns(ctx.pool, only_existing_af=True)
    await ctx.notify_updated(
        sync_status="ok",
        last_error=None,
    )
    return {"updated": updated}


async def handle_recalculate_smg_details_action(
    payload: dict[str, Any],
    ctx: CollectorContext,
) -> dict[str, Any]:
    raw_month = payload.get(MONTH_CONTROL_ID) if isinstance(payload, dict) else None
    raw_node = payload.get(NODE_CONTROL_ID) if isinstance(payload, dict) else None
    month_key = str(raw_month).strip() if raw_month else None
    source_marker = str(raw_node).strip() if raw_node else None

    stats = await recalculate_smg_cdr_details(
        ctx.pool,
        month_key=month_key,
        source_marker=source_marker,
    )
    await ctx.notify_updated(
        sync_status="ok",
        row_count_estimate=stats["total"],
        last_error=None,
    )
    return stats
