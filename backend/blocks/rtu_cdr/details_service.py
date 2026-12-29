from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, AsyncIterator, Mapping, Sequence

import asyncpg

from app.core.block_contract import CollectorContext, quote_ident
from app.core.migrations import MIGRATION_ADVISORY_LOCK_NS
from app.db import BLOCK_UPDATED_CHANNEL, enqueue_worker_command_with_pool
from blocks.rtu.calls_collector import (
    CALL_CATEGORY_INCOMING,
    CALL_CATEGORY_OUTGOING,
    CALL_CATEGORY_PHANTOM,
    classify_call_category,
    fetch_equipment_description_by_number,
    lookup_party_description,
)
from blocks.rtu_cdr.marking_enrichment import (
    MarkingEnrichmentContext,
    build_mintsifry_lookup_for_n10s,
    extract_ru_n10,
    fetch_marking_enrichment_context,
    is_marking_eligible,
    resolve_call_marking_fields,
)
from blocks.rtu_cdr.month_scope import (
    MONTH_CONTROL_ID,
    VIEW_KEY_DETAILS,
    VIEW_KEY_FILES,
    VIEW_KEY_MARKING,
    VIEW_KEY_RAW,
    current_utc_month_key,
    increment_monthly_stats,
    month_bounds_naive_utc,
    parse_month_key,
    rebuild_monthly_stats,
    refresh_monthly_stats_for_months,
)
from blocks.variables.tariffs_service import (
    TariffPrefixIndex,
    fetch_tariff_lookup_index,
    match_tariff_by_number,
)

logger = logging.getLogger("oss.rtu_cdr.details")

RTU_CDR_DETAILS_BLOCK_ID = "rtu_cdr_details"
RTU_CDR_MARKING_BLOCK_ID = "rtu_cdr_marking"
CDR_DETAILS_WRITE_LOCK_KEY = "block_rtu_cdr:cdr_details_write"
_COPY_BATCH_SIZE = 50_000
_BACKFILL_CHUNK_SIZE = 50_000
_COST_QUANT = Decimal("0.01")
_TARIFFS_BACKFILL_SCOPE = "block:block_rtu_cdr"
_TARIFFS_BACKFILL_VERSION = "backfill_006_call_status_v1"
_MARKING_BACKFILL_VERSION = "backfill_011_cdr_marking_v2"
CALL_TYPE_LOCAL = "Местный"
LOCAL_DIRECTION_PREFIX = "г. "
CALL_STATUS_PARKING = "Паркинг"
CALL_STATUS_SUCCESS = "Успешный"
CALL_STATUS_FAILED = "Неуспешный"
SERVICE_PARKING_DIALPEER = "Service_Parking"

CDR_DETAILS_COPY_COLUMNS: tuple[str, ...] = (
    "file_id",
    "cdr_id",
    "cdr_date",
    "call_date",
    "call_time",
    "category",
    "call_type",
    "call_status",
    "a_number",
    "a_party",
    "b_number",
    "b_party",
    "redirect_number",
    "direction",
    "duration_sec",
    "bill_minutes",
    "cost",
    "src_device",
    "dst_device",
    "dialpeer",
    "disconnect_code",
    "calltrace_in",
    "calltrace_out",
    "last_cdr",
    "disconnect_code_success",
    "b_operator",
    "oprs_network",
    "marking_value",
    "mav_value",
)

_COPY_COLUMNS_SQL = ", ".join(quote_ident(col) for col in CDR_DETAILS_COPY_COLUMNS)

_INSERT_DETAILS_FROM_STAGE_DO_NOTHING_SQL = f"""
WITH ins AS (
    INSERT INTO block_rtu_cdr.cdr_details ({_COPY_COLUMNS_SQL})
    SELECT {_COPY_COLUMNS_SQL}
    FROM _rtu_cdr_details_stage
    ON CONFLICT (cdr_date, cdr_id) DO NOTHING
    RETURNING cdr_date, category, call_type, call_status
)
SELECT
    to_char(date_trunc('month', cdr_date), 'YYYY-MM') AS month_key,
    COUNT(*)::bigint AS cnt,
    COUNT(*) FILTER (
        WHERE category = 'Исходящий'
          AND call_type = 'Мобильный'
          AND call_status IN ('Успешный', 'Неуспешный')
    )::bigint AS marking_cnt
FROM ins
GROUP BY 1
"""

_UPSERT_DETAILS_FROM_STAGE_SQL = f"""
WITH ins AS (
    INSERT INTO block_rtu_cdr.cdr_details ({_COPY_COLUMNS_SQL})
    SELECT {_COPY_COLUMNS_SQL}
    FROM _rtu_cdr_details_stage
    ON CONFLICT (cdr_date, cdr_id) DO UPDATE SET
        file_id = EXCLUDED.file_id,
        call_date = EXCLUDED.call_date,
        call_time = EXCLUDED.call_time,
        category = EXCLUDED.category,
        call_type = EXCLUDED.call_type,
        call_status = EXCLUDED.call_status,
        a_number = EXCLUDED.a_number,
        a_party = EXCLUDED.a_party,
        b_number = EXCLUDED.b_number,
        b_party = EXCLUDED.b_party,
        redirect_number = EXCLUDED.redirect_number,
        direction = EXCLUDED.direction,
        duration_sec = EXCLUDED.duration_sec,
        bill_minutes = EXCLUDED.bill_minutes,
        cost = EXCLUDED.cost,
        src_device = EXCLUDED.src_device,
        dst_device = EXCLUDED.dst_device,
        dialpeer = EXCLUDED.dialpeer,
        disconnect_code = EXCLUDED.disconnect_code,
        last_cdr = EXCLUDED.last_cdr,
        disconnect_code_success = EXCLUDED.disconnect_code_success,
        b_operator = EXCLUDED.b_operator,
        oprs_network = EXCLUDED.oprs_network,
        marking_value = EXCLUDED.marking_value,
        mav_value = EXCLUDED.mav_value
    RETURNING 1
)
SELECT COUNT(*) FROM ins
"""

# Used during `recalculate_cdr_details` when `block_directories.numbering_resource` is empty:
# preserves existing materialized marking fields on eligible rows while still clearing them
# if a row transitioned out of the marking slice (e.g. Паркинг / Местный / Входящий).
_UPSERT_DETAILS_FROM_STAGE_PRESERVE_MARKING_SQL = f"""
WITH ins AS (
    INSERT INTO block_rtu_cdr.cdr_details ({_COPY_COLUMNS_SQL})
    SELECT {_COPY_COLUMNS_SQL}
    FROM _rtu_cdr_details_stage
    ON CONFLICT (cdr_date, cdr_id) DO UPDATE SET
        file_id = EXCLUDED.file_id,
        call_date = EXCLUDED.call_date,
        call_time = EXCLUDED.call_time,
        category = EXCLUDED.category,
        call_type = EXCLUDED.call_type,
        call_status = EXCLUDED.call_status,
        a_number = EXCLUDED.a_number,
        a_party = EXCLUDED.a_party,
        b_number = EXCLUDED.b_number,
        b_party = EXCLUDED.b_party,
        redirect_number = EXCLUDED.redirect_number,
        direction = EXCLUDED.direction,
        duration_sec = EXCLUDED.duration_sec,
        bill_minutes = EXCLUDED.bill_minutes,
        cost = EXCLUDED.cost,
        src_device = EXCLUDED.src_device,
        dst_device = EXCLUDED.dst_device,
        dialpeer = EXCLUDED.dialpeer,
        disconnect_code = EXCLUDED.disconnect_code,
        last_cdr = EXCLUDED.last_cdr,
        disconnect_code_success = EXCLUDED.disconnect_code_success,
        b_operator = CASE
            WHEN EXCLUDED.category = 'Исходящий'
             AND EXCLUDED.call_type = 'Мобильный'
             AND EXCLUDED.call_status IN ('Успешный', 'Неуспешный')
            THEN block_rtu_cdr.cdr_details.b_operator
            ELSE NULL
        END,
        oprs_network = CASE
            WHEN EXCLUDED.category = 'Исходящий'
             AND EXCLUDED.call_type = 'Мобильный'
             AND EXCLUDED.call_status IN ('Успешный', 'Неуспешный')
            THEN block_rtu_cdr.cdr_details.oprs_network
            ELSE NULL
        END,
        marking_value = CASE
            WHEN EXCLUDED.category = 'Исходящий'
             AND EXCLUDED.call_type = 'Мобильный'
             AND EXCLUDED.call_status IN ('Успешный', 'Неуспешный')
            THEN block_rtu_cdr.cdr_details.marking_value
            ELSE NULL
        END,
        mav_value = CASE
            WHEN EXCLUDED.category = 'Исходящий'
             AND EXCLUDED.call_type = 'Мобильный'
             AND EXCLUDED.call_status IN ('Успешный', 'Неуспешный')
            THEN block_rtu_cdr.cdr_details.mav_value
            ELSE NULL
        END
    RETURNING 1
)
SELECT COUNT(*) FROM ins
"""

_RAW_SOURCE_COLUMNS_SQL = """
    id,
    file_id,
    cdr_id,
    cdr_date,
    in_ani,
    out_ani,
    bill_ani,
    in_dnis,
    out_dnis,
    bill_dnis,
    in_orig_dnis,
    out_orig_dnis,
    elapsed_time,
    src_name,
    dst_name,
    dp_name,
    disconnect_code,
    disconnect_code_string,
    disconnect_code_success,
    last_cdr
"""


def _clean_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def compute_duration_and_minutes(elapsed_ms: int | None) -> tuple[int, int]:
    """Convert RTU `elapsed_time` (milliseconds) into whole seconds and billed minutes.

    Rules:
    - Unanswered / NULL / <= 0 ms -> (0, 0).
    - `duration_sec = ceil(elapsed_ms / 1000)`.
    - Protective interval of 3 seconds (`duration_sec <= 3`, i.e. `elapsed_ms <= 3000`) -> `0` minutes.
    - Above 3 seconds -> rounded up to whole minutes (`ceil(duration_sec / 60)`).
    """
    if elapsed_ms is None or elapsed_ms <= 0:
        return 0, 0
    duration_sec = (int(elapsed_ms) + 999) // 1000
    if duration_sec <= 3:
        return duration_sec, 0
    bill_minutes = (duration_sec + 59) // 60
    return duration_sec, bill_minutes


def compute_call_status(dialpeer: str | None, duration_sec: int) -> str:
    """Resolve `call_status` from RTU `dialpeer` and talk duration in whole seconds.

    Priority rules:
    1. `dialpeer == 'Service_Parking'` -> `'Паркинг'` (takes precedence even when `duration_sec > 0`).
    2. `duration_sec > 0` -> `'Успешный'` (includes 1-3s answered calls within the protective interval).
    3. Otherwise -> `'Неуспешный'`.
    """
    if _clean_str(dialpeer) == SERVICE_PARKING_DIALPEER:
        return CALL_STATUS_PARKING
    if int(duration_sec) > 0:
        return CALL_STATUS_SUCCESS
    return CALL_STATUS_FAILED


def compute_call_tariff_fields(
    category: str,
    a_number: str | None,
    b_number: str | None,
    bill_minutes: int,
    tariff_index: TariffPrefixIndex,
) -> tuple[str | None, str | None, Decimal | None]:
    """Compute `(call_type, direction, cost)` from `block_variables.tariffs`.

    Rules:
    - Matching is performed strictly as-is by longest ABC prefix whose `digits` constraint allows
      the full number length (no `8 -> 7` rewrite).
    - Local city override: when the primary matched rule's `direction` starts with `'г. '` and
      the opposite party resolves to the exact same city direction (`a_rule.direction == b_rule.direction`,
      including multi-ABC cities like `73832` <-> `73833` for `г. Новосибирск` or `7495` <-> `7499`
      for `г. Москва`), `call_type = 'Местный'`.
    - `category == 'Исходящий'`:
      - Primary lookup is `b_number`.
      - Local city override returns `('Местный', b_rule.direction, Decimal('0.00'))`.
      - Otherwise returns `(b_rule.tariff_type, b_rule.direction, bill_minutes * b_rule.price)` quantized
        to `0.01` (`0.00` when `bill_minutes == 0`, or `None` when `b_rule.price is None`).
    - `category in ('Входящий', 'Фантомный')`:
      - Primary lookup is `a_number`.
      - Populates ONLY `call_type` (`direction` and `cost` remain `None`).
      - Local city override applies symmetrically (`a_rule.direction.startswith('г. ')` and
        `b_rule is not None and a_rule.direction == b_rule.direction` -> `'Местный'`);
        otherwise returns `(a_rule.tariff_type, None, None)` (including `'Бесплатный вызов'` for 7800/7804).
    """
    if category == CALL_CATEGORY_OUTGOING:
        b_rule = match_tariff_by_number(b_number, tariff_index)
        if b_rule is None:
            return None, None, None

        a_rule = match_tariff_by_number(a_number, tariff_index)
        if (
            b_rule.direction.startswith(LOCAL_DIRECTION_PREFIX)
            and a_rule is not None
            and a_rule.direction == b_rule.direction
        ):
            return CALL_TYPE_LOCAL, b_rule.direction, Decimal("0.00")

        call_type = b_rule.tariff_type
        if b_rule.price is None:
            return call_type, b_rule.direction, None
        cost = (Decimal(max(0, int(bill_minutes))) * b_rule.price).quantize(
            _COST_QUANT,
            rounding=ROUND_HALF_UP,
        )
        return call_type, b_rule.direction, cost

    if category in (CALL_CATEGORY_INCOMING, CALL_CATEGORY_PHANTOM):
        a_rule = match_tariff_by_number(a_number, tariff_index)
        if a_rule is None:
            return None, None, None

        b_rule = match_tariff_by_number(b_number, tariff_index)
        if (
            a_rule.direction.startswith(LOCAL_DIRECTION_PREFIX)
            and b_rule is not None
            and a_rule.direction == b_rule.direction
        ):
            return CALL_TYPE_LOCAL, None, None

        return a_rule.tariff_type, None, None

    return None, None, None


def build_cdr_detail_record(
    raw_row: Mapping[str, Any],
    description_by_number: Mapping[str, str],
    tariff_index: TariffPrefixIndex = (),
    *,
    marking_fields: tuple[str | None, str | None, str | None, str | None] = (
        None,
        None,
        None,
        None,
    ),
) -> tuple[datetime, tuple[Any, ...]]:
    """Transform one `block_rtu_cdr.raw_cdrs` row into a `block_rtu_cdr.cdr_details` tuple."""
    cdr_date: datetime = raw_row["cdr_date"]
    call_date = cdr_date.date()
    call_time = cdr_date.strftime("%H:%M:%S")

    a_number = (
        _clean_str(raw_row.get("bill_ani"))
        or _clean_str(raw_row.get("out_ani"))
        or _clean_str(raw_row.get("in_ani"))
    )
    b_number = (
        _clean_str(raw_row.get("bill_dnis"))
        or _clean_str(raw_row.get("out_dnis"))
        or _clean_str(raw_row.get("in_dnis"))
    )
    redirect_number = _clean_str(raw_row.get("out_orig_dnis")) or _clean_str(
        raw_row.get("in_orig_dnis")
    )

    a_party = lookup_party_description(a_number, description_by_number)
    b_party = lookup_party_description(b_number, description_by_number)
    category = classify_call_category(a_party, b_party)

    duration_sec, bill_minutes = compute_duration_and_minutes(raw_row.get("elapsed_time"))
    call_type, direction, cost = compute_call_tariff_fields(
        category,
        a_number,
        b_number,
        bill_minutes,
        tariff_index,
    )

    src_device = _clean_str(raw_row.get("src_name"))
    dst_device = _clean_str(raw_row.get("dst_name"))
    dialpeer = _clean_str(raw_row.get("dp_name"))
    call_status = compute_call_status(dialpeer, duration_sec)

    disconnect_code = _clean_str(raw_row.get("disconnect_code_string"))
    if disconnect_code is None and raw_row.get("disconnect_code") is not None:
        disconnect_code = str(raw_row["disconnect_code"])

    record = (
        int(raw_row["file_id"]),
        str(raw_row["cdr_id"]),
        cdr_date,
        call_date,
        call_time,
        category,
        call_type,
        call_status,
        a_number,
        a_party,
        b_number,
        b_party,
        redirect_number,
        direction,
        duration_sec,
        bill_minutes,
        cost,
        src_device,
        dst_device,
        dialpeer,
        disconnect_code,
        None,  # calltrace_in (future)
        None,  # calltrace_out (future)
        raw_row.get("last_cdr"),
        raw_row.get("disconnect_code_success"),
        marking_fields[0],
        marking_fields[1],
        marking_fields[2],
        marking_fields[3],
    )
    return cdr_date, record


async def ensure_rtu_cdr_details_partitions(
    conn: asyncpg.Connection,
    months: set[tuple[int, int]] | Sequence[tuple[int, int]],
) -> None:
    """Create monthly `cdr_details` partitions in short statements before any bulk COPY transaction."""
    for year, month in sorted(set(months)):
        await conn.execute(
            "SELECT block_rtu_cdr.ensure_cdr_details_partition($1::timestamp)",
            datetime(year, month, 1, 0, 0, 0),
        )


async def _write_detail_records_in_tx(
    conn: asyncpg.Connection,
    raw_rows: Sequence[Mapping[str, Any]],
    description_by_number: Mapping[str, str],
    tariff_index: TariffPrefixIndex = (),
    *,
    marking_ctx: MarkingEnrichmentContext | None = None,
    upsert: bool = False,
    ensure_partitions: bool = True,
    refresh_stats: bool = True,
) -> tuple[int, set[tuple[int, int]]]:
    """COPY into a temp stage and insert/upsert into `cdr_details`."""
    if not raw_rows:
        return 0, set()

    months: set[tuple[int, int]] = set()
    records: list[tuple[Any, ...]] = []
    eligible_indices: list[int] = []
    unique_n10_set: set[str] = set()

    for raw_row in raw_rows:
        cdr_date, rec = build_cdr_detail_record(raw_row, description_by_number, tariff_index)
        months.add((cdr_date.year, cdr_date.month))
        idx = len(records)
        records.append(rec)
        if is_marking_eligible(rec[5], rec[6], rec[7]):
            eligible_indices.append(idx)
            n10 = extract_ru_n10(rec[10])
            if n10 is not None:
                unique_n10_set.add(n10)

    preserve_existing_marking = False
    if eligible_indices:
        eff_ctx = marking_ctx if marking_ctx is not None else await fetch_marking_enrichment_context(conn)
        if eff_ctx.mintsifry_has_rows:
            mintsifry_lookup = await build_mintsifry_lookup_for_n10s(
                conn,
                sorted(unique_n10_set),
                eff_ctx,
            )
            for idx in eligible_indices:
                rec = records[idx]
                b_op, oprs_net, m_val, mav_val = resolve_call_marking_fields(
                    category=rec[5],
                    call_type=rec[6],
                    call_status=rec[7],
                    a_number=rec[8],
                    b_number=rec[10],
                    mintsifry_has_rows=eff_ctx.mintsifry_has_rows,
                    mintsifry_lookup=mintsifry_lookup,
                    network_by_inn=eff_ctx.network_by_inn,
                    marking_by_phone=eff_ctx.marking_by_phone,
                )
                records[idx] = (*rec[:-4], b_op, oprs_net, m_val, mav_val)
        else:
            preserve_existing_marking = True

    if ensure_partitions:
        await ensure_rtu_cdr_details_partitions(conn, months)

    await conn.execute(
        f"""
        CREATE TEMP TABLE _rtu_cdr_details_stage ON COMMIT DROP AS
        SELECT {_COPY_COLUMNS_SQL}
        FROM block_rtu_cdr.cdr_details
        WHERE FALSE
        """
    )

    for start in range(0, len(records), _COPY_BATCH_SIZE):
        batch = records[start : start + _COPY_BATCH_SIZE]
        await conn.copy_records_to_table(
            "_rtu_cdr_details_stage",
            records=batch,
            columns=CDR_DETAILS_COPY_COLUMNS,
        )

    if upsert:
        upsert_sql = (
            _UPSERT_DETAILS_FROM_STAGE_PRESERVE_MARKING_SQL
            if preserve_existing_marking
            else _UPSERT_DETAILS_FROM_STAGE_SQL
        )
        affected = int(await conn.fetchval(upsert_sql) or 0)
        if refresh_stats:
            await refresh_monthly_stats_for_months(conn, view_key=VIEW_KEY_DETAILS, months=months)
            await refresh_monthly_stats_for_months(conn, view_key=VIEW_KEY_MARKING, months=months)
    else:
        ins_rows = await conn.fetch(_INSERT_DETAILS_FROM_STAGE_DO_NOTHING_SQL)
        deltas = {str(r["month_key"]): int(r["cnt"]) for r in ins_rows if int(r["cnt"] or 0) > 0}
        marking_deltas = {
            str(r["month_key"]): int(r["marking_cnt"])
            for r in ins_rows
            if int(r["marking_cnt"] or 0) > 0
        }
        affected = sum(deltas.values())
        if refresh_stats and deltas:
            await increment_monthly_stats(conn, view_key=VIEW_KEY_DETAILS, deltas=deltas)
        if refresh_stats and marking_deltas:
            await increment_monthly_stats(conn, view_key=VIEW_KEY_MARKING, deltas=marking_deltas)
    return affected, months


async def sync_cdr_details_for_file_in_tx(
    conn: asyncpg.Connection,
    *,
    file_id: int,
    description_by_number: Mapping[str, str],
    tariff_index: TariffPrefixIndex = (),
    marking_ctx: MarkingEnrichmentContext | None = None,
    min_cdr_date: datetime | None = None,
    max_cdr_date: datetime | None = None,
    ensure_partitions: bool = True,
) -> int:
    """Incrementally populate `cdr_details` for all `raw_cdrs` rows belonging to `file_id`."""
    if min_cdr_date is not None and max_cdr_date is not None:
        raw_rows = await conn.fetch(
            f"""
            SELECT {_RAW_SOURCE_COLUMNS_SQL}
            FROM block_rtu_cdr.raw_cdrs
            WHERE file_id = $1
              AND cdr_date >= $2
              AND cdr_date <= $3
            ORDER BY cdr_date ASC, id ASC
            """,
            file_id,
            min_cdr_date,
            max_cdr_date,
        )
    else:
        raw_rows = await conn.fetch(
            f"""
            SELECT {_RAW_SOURCE_COLUMNS_SQL}
            FROM block_rtu_cdr.raw_cdrs
            WHERE file_id = $1
            ORDER BY cdr_date ASC, id ASC
            """,
            file_id,
        )
    if not raw_rows:
        return 0
    inserted, _months = await _write_detail_records_in_tx(
        conn,
        raw_rows,
        description_by_number,
        tariff_index,
        marking_ctx=marking_ctx,
        upsert=False,
        ensure_partitions=ensure_partitions,
    )
    return inserted


@asynccontextmanager
async def cdr_details_write_lock(pool: asyncpg.Pool) -> AsyncIterator[None]:
    """Serialize bulk writes/recalculations to `block_rtu_cdr.cdr_details` across blocks."""
    async with pool.acquire() as lock_conn:
        await lock_conn.execute(
            "SELECT pg_advisory_lock($1, hashtext($2))",
            MIGRATION_ADVISORY_LOCK_NS,
            CDR_DETAILS_WRITE_LOCK_KEY,
        )
        try:
            yield
        finally:
            if not lock_conn.is_closed():
                await lock_conn.execute(
                    "SELECT pg_advisory_unlock($1, hashtext($2))",
                    MIGRATION_ADVISORY_LOCK_NS,
                    CDR_DETAILS_WRITE_LOCK_KEY,
                )


async def _notify_single_rtu_cdr_block_in_conn(
    conn: asyncpg.Connection,
    *,
    block_id: str,
    view_key: str,
    now: datetime,
    preserve_running: bool = False,
) -> int:
    total_rows = int(
        await conn.fetchval(
            """
            SELECT COALESCE(SUM(row_count), 0)::bigint
            FROM block_rtu_cdr.monthly_stats
            WHERE view_key = $1
            """,
            view_key,
        )
        or 0
    )
    if preserve_running:
        row = await conn.fetchrow(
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
                last_synced_at = $2,
                last_error = CASE
                    WHEN core.block_state.sync_status = 'running' THEN core.block_state.last_error
                    ELSE NULL
                END,
                row_count_estimate = $3,
                updated_at = $2
            RETURNING data_version, sync_status
            """,
            block_id,
            now,
            total_rows,
        )
        version = int(row["data_version"])
        eff_status = str(row["sync_status"])
    else:
        version = int(
            await conn.fetchval(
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
                block_id,
                now,
                total_rows,
            )
        )
        eff_status = "ok"
    payload = json.dumps(
        {
            "block_id": block_id,
            "version": version,
            "sync_status": eff_status,
            "last_error": None,
            "ts": now.isoformat(),
        }
    )
    await conn.execute("SELECT pg_notify($1, $2)", BLOCK_UPDATED_CHANNEL, payload)
    return total_rows


async def notify_rtu_cdr_marking_updated(
    pool: asyncpg.Pool,
    *,
    preserve_running: bool = False,
) -> int:
    """Update `core.block_state` for `rtu_cdr_marking` and broadcast PG NOTIFY for live SSE."""
    now = datetime.now(timezone.utc)
    async with pool.acquire() as conn:
        return await _notify_single_rtu_cdr_block_in_conn(
            conn,
            block_id=RTU_CDR_MARKING_BLOCK_ID,
            view_key=VIEW_KEY_MARKING,
            now=now,
            preserve_running=preserve_running,
        )


async def notify_rtu_cdr_details_updated(
    pool: asyncpg.Pool,
    *,
    preserve_running: bool = False,
) -> int:
    """Update `core.block_state` for `rtu_cdr_details` (and `rtu_cdr_marking`) and broadcast SSE."""
    now = datetime.now(timezone.utc)
    async with pool.acquire() as conn:
        total_rows = await _notify_single_rtu_cdr_block_in_conn(
            conn,
            block_id=RTU_CDR_DETAILS_BLOCK_ID,
            view_key=VIEW_KEY_DETAILS,
            now=now,
            preserve_running=preserve_running,
        )
        await _notify_single_rtu_cdr_block_in_conn(
            conn,
            block_id=RTU_CDR_MARKING_BLOCK_ID,
            view_key=VIEW_KEY_MARKING,
            now=now,
            preserve_running=preserve_running,
        )
    return total_rows


async def backfill_missing_cdr_details(
    pool: asyncpg.Pool,
    *,
    skip_marking_stats_if_backfill_pending: bool = False,
) -> int:
    """Backfill any `raw_cdrs` rows not yet present in `cdr_details` and sync `monthly_stats`."""
    async with pool.acquire() as conn:
        has_details = await conn.fetchval(
            "SELECT to_regclass('block_rtu_cdr.cdr_details') IS NOT NULL"
        )
        if not has_details:
            return 0
        raw_count = int(await conn.fetchval("SELECT COUNT(*) FROM block_rtu_cdr.raw_cdrs") or 0)
        det_count = int(await conn.fetchval("SELECT COUNT(*) FROM block_rtu_cdr.cdr_details") or 0)

    if raw_count == 0:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await rebuild_monthly_stats(conn, view_key=VIEW_KEY_RAW)
                await rebuild_monthly_stats(conn, view_key=VIEW_KEY_DETAILS)
                await rebuild_monthly_stats(conn, view_key=VIEW_KEY_MARKING)
                await rebuild_monthly_stats(conn, view_key=VIEW_KEY_FILES)
        return 0

    if det_count >= raw_count:
        async with pool.acquire() as conn:
            has_det_stats = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM block_rtu_cdr.monthly_stats WHERE view_key = $1)",
                VIEW_KEY_DETAILS,
            )
            need_marking_stats = not await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM block_rtu_cdr.monthly_stats WHERE view_key = $1)",
                VIEW_KEY_MARKING,
            )
            if need_marking_stats and skip_marking_stats_if_backfill_pending:
                marking_backfilled = await conn.fetchval(
                    "SELECT 1 FROM core.schema_migrations WHERE scope = $1 AND version = $2",
                    _TARIFFS_BACKFILL_SCOPE,
                    _MARKING_BACKFILL_VERSION,
                )
                if marking_backfilled is None:
                    need_marking_stats = False
            if not has_det_stats or need_marking_stats:
                async with conn.transaction():
                    if not has_det_stats:
                        await rebuild_monthly_stats(conn, view_key=VIEW_KEY_DETAILS)
                    if need_marking_stats:
                        await rebuild_monthly_stats(conn, view_key=VIEW_KEY_MARKING)
        return det_count

    description_by_number = await fetch_equipment_description_by_number(pool)
    tariff_index = await fetch_tariff_lookup_index(pool)
    marking_ctx = await fetch_marking_enrichment_context(pool)
    total_inserted = 0

    while True:
        async with pool.acquire() as conn:
            missing_rows = await conn.fetch(
                f"""
                SELECT
                    r.id,
                    r.file_id,
                    r.cdr_id,
                    r.cdr_date,
                    r.in_ani,
                    r.out_ani,
                    r.bill_ani,
                    r.in_dnis,
                    r.out_dnis,
                    r.bill_dnis,
                    r.in_orig_dnis,
                    r.out_orig_dnis,
                    r.elapsed_time,
                    r.src_name,
                    r.dst_name,
                    r.dp_name,
                    r.disconnect_code,
                    r.disconnect_code_string,
                    r.disconnect_code_success,
                    r.last_cdr
                FROM block_rtu_cdr.raw_cdrs r
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM block_rtu_cdr.cdr_details d
                    WHERE d.cdr_date = r.cdr_date AND d.cdr_id = r.cdr_id
                )
                ORDER BY r.cdr_date ASC, r.id ASC
                LIMIT $1
                """,
                _BACKFILL_CHUNK_SIZE,
            )
            if not missing_rows:
                break
            chunk_months = {(r["cdr_date"].year, r["cdr_date"].month) for r in missing_rows}
            await ensure_rtu_cdr_details_partitions(conn, chunk_months)
            async with conn.transaction():
                inserted, _months = await _write_detail_records_in_tx(
                    conn,
                    missing_rows,
                    description_by_number,
                    tariff_index,
                    marking_ctx=marking_ctx,
                    upsert=False,
                    ensure_partitions=False,
                    refresh_stats=False,
                )
                total_inserted += inserted
            if len(missing_rows) < _BACKFILL_CHUNK_SIZE:
                break

    async with pool.acquire() as conn:
        async with conn.transaction():
            await rebuild_monthly_stats(conn, view_key=VIEW_KEY_RAW)
            await rebuild_monthly_stats(conn, view_key=VIEW_KEY_DETAILS)
            await rebuild_monthly_stats(conn, view_key=VIEW_KEY_MARKING)
            await rebuild_monthly_stats(conn, view_key=VIEW_KEY_FILES)
        if total_inserted > 0:
            await conn.execute("ANALYZE block_rtu_cdr.cdr_details")
        final_count = int(
            await conn.fetchval(
                """
                SELECT COALESCE(SUM(row_count), 0)::bigint
                FROM block_rtu_cdr.monthly_stats
                WHERE view_key = $1
                """,
                VIEW_KEY_DETAILS,
            )
            or 0
        )

    if total_inserted > 0:
        logger.info("Backfilled %d RTU CDR detail row(s) (total=%d)", total_inserted, final_count)
    return final_count


async def recalculate_cdr_details(
    pool: asyncpg.Pool,
    *,
    month_key: str | None = None,
) -> dict[str, int]:
    """Recompute `cdr_details` from `raw_cdrs`, current equipment descriptions, and tariffs in 50k chunks."""
    async with cdr_details_write_lock(pool):
        description_by_number = await fetch_equipment_description_by_number(pool)
        tariff_index = await fetch_tariff_lookup_index(pool)
        marking_ctx = await fetch_marking_enrichment_context(pool)

        async with pool.acquire() as conn:
            if month_key:
                year, month, _ = parse_month_key(month_key)
                target_months = [(year, month)]
            else:
                month_rows = await conn.fetch(
                    """
                    SELECT DISTINCT
                        EXTRACT(YEAR FROM cdr_date)::int AS y,
                        EXTRACT(MONTH FROM cdr_date)::int AS m
                    FROM block_rtu_cdr.raw_cdrs
                    ORDER BY 1 ASC, 2 ASC
                    """
                )
                target_months = [(int(r["y"]), int(r["m"])) for r in month_rows]

        updated_total = 0
        for year, month in target_months:
            start, end = month_bounds_naive_utc(year, month)
            async with pool.acquire() as conn:
                await ensure_rtu_cdr_details_partitions(conn, [(year, month)])

            cursor_ts: datetime | None = None
            cursor_id: int | None = None
            while True:
                async with pool.acquire() as conn:
                    if cursor_ts is None:
                        raw_rows = await conn.fetch(
                            f"""
                            SELECT {_RAW_SOURCE_COLUMNS_SQL}
                            FROM block_rtu_cdr.raw_cdrs
                            WHERE cdr_date >= $1 AND cdr_date < $2
                            ORDER BY cdr_date ASC, id ASC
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
                            FROM block_rtu_cdr.raw_cdrs
                            WHERE cdr_date >= $1 AND cdr_date < $2
                              AND (cdr_date, id) > ($3, $4)
                            ORDER BY cdr_date ASC, id ASC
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
                        affected, _months = await _write_detail_records_in_tx(
                            conn,
                            raw_rows,
                            description_by_number,
                            tariff_index,
                            marking_ctx=marking_ctx,
                            upsert=True,
                            ensure_partitions=False,
                            refresh_stats=False,
                        )
                        updated_total += affected

                    last = raw_rows[-1]
                    cursor_ts = last["cdr_date"]
                    cursor_id = int(last["id"])
                    if len(raw_rows) < _BACKFILL_CHUNK_SIZE:
                        break

            if month_key is not None:
                async with pool.acquire() as conn:
                    async with conn.transaction():
                        await refresh_monthly_stats_for_months(
                            conn,
                            view_key=VIEW_KEY_DETAILS,
                            months=[(year, month)],
                        )
                        await refresh_monthly_stats_for_months(
                            conn,
                            view_key=VIEW_KEY_MARKING,
                            months=[(year, month)],
                        )

        async with pool.acquire() as conn:
            if month_key is None:
                async with conn.transaction():
                    await rebuild_monthly_stats(conn, view_key=VIEW_KEY_RAW)
                    await rebuild_monthly_stats(conn, view_key=VIEW_KEY_DETAILS)
                    await rebuild_monthly_stats(conn, view_key=VIEW_KEY_MARKING)
                    await rebuild_monthly_stats(conn, view_key=VIEW_KEY_FILES)
            if updated_total > 0:
                await conn.execute("ANALYZE block_rtu_cdr.cdr_details")
            total_rows = int(
                await conn.fetchval(
                    """
                    SELECT COALESCE(SUM(row_count), 0)::bigint
                    FROM block_rtu_cdr.monthly_stats
                    WHERE view_key = $1
                    """,
                    VIEW_KEY_DETAILS,
                )
                or 0
            )

    logger.info(
        "Recalculated RTU CDR details (month=%s): updated=%d, total=%d",
        month_key or "all",
        updated_total,
        total_rows,
    )
    return {"updated": updated_total, "total": total_rows}


async def recalculate_current_month_cdr_details_and_notify(
    pool: asyncpg.Pool,
) -> dict[str, int] | None:
    """Recalculate only the current UTC month of `cdr_details` (preserving closed months) and push SSE."""
    async with pool.acquire() as conn:
        has_details = await conn.fetchval(
            "SELECT to_regclass('block_rtu_cdr.cdr_details') IS NOT NULL"
        )
        if not has_details:
            return None

    stats = await recalculate_cdr_details(pool, month_key=current_utc_month_key())
    await notify_rtu_cdr_details_updated(pool)
    return stats


async def _ensure_tariffs_direction_cost_backfill_once(pool: asyncpg.Pool) -> None:
    """One-time idempotent recalculation of existing `cdr_details` rows once `tariffs` are present."""
    lock_key = f"{_TARIFFS_BACKFILL_SCOPE}:{_TARIFFS_BACKFILL_VERSION}"
    async with pool.acquire() as conn:
        await conn.execute(
            "SELECT pg_advisory_lock($1, hashtext($2))",
            MIGRATION_ADVISORY_LOCK_NS,
            lock_key,
        )
        try:
            already = await conn.fetchval(
                "SELECT 1 FROM core.schema_migrations WHERE scope = $1 AND version = $2",
                _TARIFFS_BACKFILL_SCOPE,
                _TARIFFS_BACKFILL_VERSION,
            )
            if already is not None:
                return

            has_tariffs = await conn.fetchval(
                "SELECT to_regclass('block_variables.tariffs') IS NOT NULL"
            )
            if not has_tariffs:
                return
            tariffs_count = int(
                await conn.fetchval("SELECT COUNT(*) FROM block_variables.tariffs") or 0
            )
            if tariffs_count == 0:
                return

            det_count = int(
                await conn.fetchval("SELECT COUNT(*) FROM block_rtu_cdr.cdr_details") or 0
            )
            if det_count > 0:
                await recalculate_cdr_details(pool, month_key=None)

            await conn.execute(
                """
                INSERT INTO core.schema_migrations (scope, version)
                VALUES ($1, $2)
                ON CONFLICT DO NOTHING
                """,
                _TARIFFS_BACKFILL_SCOPE,
                _TARIFFS_BACKFILL_VERSION,
            )
        finally:
            if not conn.is_closed():
                await conn.execute(
                    "SELECT pg_advisory_unlock($1, hashtext($2))",
                    MIGRATION_ADVISORY_LOCK_NS,
                    lock_key,
                )


async def recalculate_cdr_marking(
    pool: asyncpg.Pool,
    *,
    month_key: str | None = None,
) -> dict[str, int]:
    """Recompute only `(b_operator, oprs_network, marking_value, mav_value)` on the marking slice."""
    async with cdr_details_write_lock(pool):
        marking_ctx = await fetch_marking_enrichment_context(pool)

        if not marking_ctx.mintsifry_has_rows:
            logger.warning(
                "Skipping RTU CDR marking recalculation (month=%s): Mintsifry numbering_resource is empty",
                month_key or "all",
            )
            async with pool.acquire() as conn:
                if month_key is None:
                    has_stats = await conn.fetchval(
                        "SELECT EXISTS(SELECT 1 FROM block_rtu_cdr.monthly_stats WHERE view_key = $1)",
                        VIEW_KEY_MARKING,
                    )
                    if not has_stats:
                        async with conn.transaction():
                            await rebuild_monthly_stats(conn, view_key=VIEW_KEY_MARKING)
                total_rows = int(
                    await conn.fetchval(
                        """
                        SELECT COALESCE(SUM(row_count), 0)::bigint
                        FROM block_rtu_cdr.monthly_stats
                        WHERE view_key = $1
                        """,
                        VIEW_KEY_MARKING,
                    )
                    or 0
                )
            return {"updated": 0, "total": total_rows}

        async with pool.acquire() as conn:
            if month_key:
                year, month, _ = parse_month_key(month_key)
                target_months = [(year, month)]
            else:
                stats_rows = await conn.fetch(
                    """
                    SELECT month_key
                    FROM block_rtu_cdr.monthly_stats
                    WHERE view_key = $1 AND row_count > 0
                    ORDER BY month_key ASC
                    """,
                    VIEW_KEY_DETAILS,
                )
                if stats_rows:
                    target_months = []
                    for r in stats_rows:
                        y, m, _ = parse_month_key(r["month_key"])
                        target_months.append((y, m))
                else:
                    month_rows = await conn.fetch(
                        """
                        SELECT DISTINCT
                            EXTRACT(YEAR FROM cdr_date)::int AS y,
                            EXTRACT(MONTH FROM cdr_date)::int AS m
                        FROM block_rtu_cdr.cdr_marking_view
                        ORDER BY 1 ASC, 2 ASC
                        """
                    )
                    target_months = [(int(r["y"]), int(r["m"])) for r in month_rows]

        updated_total = 0
        for year, month in target_months:
            start, end = month_bounds_naive_utc(year, month)
            cursor_ts: datetime | None = None
            cursor_id: int | None = None

            while True:
                async with pool.acquire() as conn:
                    # Keyset pagination aligned with `idx_rtu_cdr_details_marking_date_id (cdr_date DESC NULLS LAST, id ASC)`
                    if cursor_ts is None:
                        rows = await conn.fetch(
                            """
                            SELECT
                                cdr_date, id, category, call_type, call_status,
                                a_number, b_number,
                                b_operator, oprs_network, marking_value, mav_value
                            FROM block_rtu_cdr.cdr_marking_view
                            WHERE cdr_date >= $1 AND cdr_date < $2
                            ORDER BY cdr_date DESC NULLS LAST, id ASC
                            LIMIT $3
                            """,
                            start,
                            end,
                            _BACKFILL_CHUNK_SIZE,
                        )
                    else:
                        rows = await conn.fetch(
                            """
                            SELECT
                                cdr_date, id, category, call_type, call_status,
                                a_number, b_number,
                                b_operator, oprs_network, marking_value, mav_value
                            FROM block_rtu_cdr.cdr_marking_view
                            WHERE cdr_date >= $1 AND cdr_date < $2
                              AND cdr_date <= $3
                              AND (cdr_date < $3 OR id > $4)
                            ORDER BY cdr_date DESC NULLS LAST, id ASC
                            LIMIT $5
                            """,
                            start,
                            end,
                            cursor_ts,
                            cursor_id,
                            _BACKFILL_CHUNK_SIZE,
                        )

                    if not rows:
                        break

                    unique_n10 = sorted(
                        {
                            n10
                            for r in rows
                            if (n10 := extract_ru_n10(r["b_number"])) is not None
                        }
                    )
                    mintsifry_lookup = await build_mintsifry_lookup_for_n10s(
                        conn,
                        unique_n10,
                        marking_ctx,
                    )

                    upd_dates: list[datetime] = []
                    upd_ids: list[int] = []
                    upd_b_op: list[str | None] = []
                    upd_net: list[str | None] = []
                    upd_mark: list[str | None] = []
                    upd_mav: list[str | None] = []

                    for r in rows:
                        b_op, oprs_net, m_val, mav_val = resolve_call_marking_fields(
                            category=r["category"],
                            call_type=r["call_type"],
                            call_status=r["call_status"],
                            a_number=r["a_number"],
                            b_number=r["b_number"],
                            mintsifry_has_rows=marking_ctx.mintsifry_has_rows,
                            mintsifry_lookup=mintsifry_lookup,
                            network_by_inn=marking_ctx.network_by_inn,
                            marking_by_phone=marking_ctx.marking_by_phone,
                        )
                        if (
                            b_op != r["b_operator"]
                            or oprs_net != r["oprs_network"]
                            or m_val != r["marking_value"]
                            or mav_val != r["mav_value"]
                        ):
                            upd_dates.append(r["cdr_date"])
                            upd_ids.append(int(r["id"]))
                            upd_b_op.append(b_op)
                            upd_net.append(oprs_net)
                            upd_mark.append(m_val)
                            upd_mav.append(mav_val)

                    if upd_ids:
                        async with conn.transaction():
                            tag: str = await conn.execute(
                                """
                                UPDATE block_rtu_cdr.cdr_details AS d
                                SET b_operator = u.b_operator,
                                    oprs_network = u.oprs_network,
                                    marking_value = u.marking_value,
                                    mav_value = u.mav_value
                                FROM unnest(
                                    $1::timestamp[],
                                    $2::bigint[],
                                    $3::text[],
                                    $4::text[],
                                    $5::text[],
                                    $6::text[]
                                ) AS u(cdr_date, id, b_operator, oprs_network, marking_value, mav_value)
                                WHERE d.cdr_date = u.cdr_date
                                  AND d.id = u.id
                                  AND d.cdr_date >= $7
                                  AND d.cdr_date < $8
                                """,
                                upd_dates,
                                upd_ids,
                                upd_b_op,
                                upd_net,
                                upd_mark,
                                upd_mav,
                                start,
                                end,
                            )
                            try:
                                updated_total += int(tag.split()[-1])
                            except (ValueError, IndexError):
                                updated_total += len(upd_ids)

                    last = rows[-1]
                    cursor_ts = last["cdr_date"]
                    cursor_id = int(last["id"])
                    if len(rows) < _BACKFILL_CHUNK_SIZE:
                        break

            if month_key is not None:
                mk = f"{year:04d}-{month:02d}"
                async with pool.acquire() as conn:
                    has_month_stat = await conn.fetchval(
                        "SELECT EXISTS(SELECT 1 FROM block_rtu_cdr.monthly_stats WHERE view_key = $1 AND month_key = $2)",
                        VIEW_KEY_MARKING,
                        mk,
                    )
                    if not has_month_stat:
                        async with conn.transaction():
                            await refresh_monthly_stats_for_months(
                                conn,
                                view_key=VIEW_KEY_MARKING,
                                months=[(year, month)],
                            )

        async with pool.acquire() as conn:
            if month_key is None:
                async with conn.transaction():
                    await rebuild_monthly_stats(conn, view_key=VIEW_KEY_MARKING)
            if updated_total > 0:
                await conn.execute("ANALYZE block_rtu_cdr.cdr_details")
            total_rows = int(
                await conn.fetchval(
                    """
                    SELECT COALESCE(SUM(row_count), 0)::bigint
                    FROM block_rtu_cdr.monthly_stats
                    WHERE view_key = $1
                    """,
                    VIEW_KEY_MARKING,
                )
                or 0
            )

    logger.info(
        "Recalculated RTU CDR marking fields (month=%s): updated=%d, total=%d",
        month_key or "all",
        updated_total,
        total_rows,
    )
    return {"updated": updated_total, "total": total_rows}


async def enqueue_rtu_cdr_marking_current_month_recalc(
    pool: asyncpg.Pool,
    *,
    reason: str = "update",
) -> int | None:
    """Enqueue a pending-deduplicated worker command to refresh current-month RTU CDR marking columns."""
    try:
        async with pool.acquire() as conn:
            has_view = await conn.fetchval(
                "SELECT to_regclass('block_rtu_cdr.cdr_marking_view') IS NOT NULL"
            )
            has_commands = await conn.fetchval(
                "SELECT to_regclass('core.sync_commands') IS NOT NULL"
            )
        if not has_view or not has_commands:
            return None

        curr_month = current_utc_month_key()
        cmd_id, deduplicated = await enqueue_worker_command_with_pool(
            pool,
            RTU_CDR_MARKING_BLOCK_ID,
            "recalculate",
            {MONTH_CONTROL_ID: curr_month, "marking_only": True},
            deduplicate=True,
            deduplicate_running=False,
        )
        logger.info(
            "Queued worker recalculation of %s for %s after %s (cmd_id=%d, deduplicated=%s)",
            RTU_CDR_MARKING_BLOCK_ID,
            curr_month,
            reason,
            cmd_id,
            deduplicated,
        )
        return cmd_id
    except Exception:  # noqa: BLE001
        logger.warning(
            "Failed to enqueue worker recalculation of %s after %s",
            RTU_CDR_MARKING_BLOCK_ID,
            reason,
            exc_info=True,
        )
        return None


async def _ensure_marking_fields_backfill_once(pool: asyncpg.Pool) -> None:
    """One-time idempotent backfill of `(b_operator, oprs_network, marking_value, mav_value)` & monthly_stats."""
    lock_key = f"{_TARIFFS_BACKFILL_SCOPE}:{_MARKING_BACKFILL_VERSION}"
    ran_backfill = False
    async with pool.acquire() as conn:
        await conn.execute(
            "SELECT pg_advisory_lock($1, hashtext($2))",
            MIGRATION_ADVISORY_LOCK_NS,
            lock_key,
        )
        try:
            already = await conn.fetchval(
                "SELECT 1 FROM core.schema_migrations WHERE scope = $1 AND version = $2",
                _TARIFFS_BACKFILL_SCOPE,
                _MARKING_BACKFILL_VERSION,
            )
            if already is not None:
                return

            has_view = await conn.fetchval(
                "SELECT to_regclass('block_rtu_cdr.cdr_marking_view') IS NOT NULL"
            )
            if not has_view:
                return

            has_nr = await conn.fetchval(
                "SELECT to_regclass('block_directories.numbering_resource') IS NOT NULL"
            )
            if not has_nr:
                return
            nr_populated = bool(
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
            if not nr_populated:
                return

            await recalculate_cdr_marking(pool, month_key=None)
            ran_backfill = True

            await conn.execute(
                """
                INSERT INTO core.schema_migrations (scope, version)
                VALUES ($1, $2)
                ON CONFLICT DO NOTHING
                """,
                _TARIFFS_BACKFILL_SCOPE,
                _MARKING_BACKFILL_VERSION,
            )
        finally:
            if not conn.is_closed():
                await conn.execute(
                    "SELECT pg_advisory_unlock($1, hashtext($2))",
                    MIGRATION_ADVISORY_LOCK_NS,
                    lock_key,
                )

    if ran_backfill:
        await notify_rtu_cdr_marking_updated(pool)


async def startup_backfill_rtu_cdr_details(pool: asyncpg.Pool) -> int | None:
    count = await backfill_missing_cdr_details(
        pool,
        skip_marking_stats_if_backfill_pending=True,
    )
    await _ensure_tariffs_direction_cost_backfill_once(pool)
    await _ensure_marking_fields_backfill_once(pool)
    return count


async def startup_sync_rtu_cdr_marking(pool: asyncpg.Pool) -> int | None:
    """Ensure `rtu_cdr_marking` monthly_stats and `core.block_state` (`data_version >= 1`) are initialized."""
    async with pool.acquire() as conn:
        has_view = await conn.fetchval(
            "SELECT to_regclass('block_rtu_cdr.cdr_marking_view') IS NOT NULL"
        )
        if not has_view:
            return None
        has_marking_stats = await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM block_rtu_cdr.monthly_stats WHERE view_key = $1)",
            VIEW_KEY_MARKING,
        )
        if not has_marking_stats:
            has_details = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM block_rtu_cdr.cdr_marking_view LIMIT 1)"
            )
            if has_details:
                async with conn.transaction():
                    await rebuild_monthly_stats(conn, view_key=VIEW_KEY_MARKING)

        total_rows = int(
            await conn.fetchval(
                """
                SELECT COALESCE(SUM(row_count), 0)::bigint
                FROM block_rtu_cdr.monthly_stats
                WHERE view_key = $1
                """,
                VIEW_KEY_MARKING,
            )
            or 0
        )
        await conn.execute(
            """
            UPDATE core.block_state
            SET data_version = GREATEST(data_version, 1),
                row_count_estimate = $2,
                sync_status = CASE WHEN sync_status = 'idle' THEN 'ok' ELSE sync_status END,
                last_synced_at = COALESCE(last_synced_at, NOW()),
                updated_at = NOW()
            WHERE block_id = $1
            """,
            RTU_CDR_MARKING_BLOCK_ID,
            total_rows,
        )
    return total_rows


async def handle_recalculate_details_action(
    payload: dict[str, Any],
    ctx: CollectorContext,
) -> dict[str, Any]:
    raw_month = payload.get(MONTH_CONTROL_ID) if isinstance(payload, dict) else None
    skip_calltrace = bool(payload.get("skip_calltrace")) if isinstance(payload, dict) else False
    month_key = str(raw_month).strip() if raw_month else None
    stats = await recalculate_cdr_details(ctx.pool, month_key=month_key)

    if not skip_calltrace:
        from blocks.rtu_cdr.calltrace_service import (
            enrich_missing_calltraces_safe,
            reset_calltrace_attempts,
        )

        await reset_calltrace_attempts(ctx.pool, month_key=month_key)
        ct_stats = await enrich_missing_calltraces_safe(ctx.pool, month_key=month_key, notify=False)
        if ct_stats is not None:
            stats["calltrace_updated_rows"] = ct_stats.get("updated_rows", 0)

    await ctx.notify_updated(
        sync_status="ok",
        row_count_estimate=stats["total"],
        last_error=None,
    )
    await notify_rtu_cdr_marking_updated(ctx.pool, preserve_running=True)
    return stats


async def handle_recalculate_marking_action(
    payload: dict[str, Any],
    ctx: CollectorContext,
) -> dict[str, Any]:
    raw_month = payload.get(MONTH_CONTROL_ID) if isinstance(payload, dict) else None
    marking_only = bool(payload.get("marking_only")) if isinstance(payload, dict) else False
    skip_calltrace = bool(payload.get("skip_calltrace")) if isinstance(payload, dict) else False
    month_key = str(raw_month).strip() if raw_month else None

    if marking_only:
        stats = await recalculate_cdr_marking(ctx.pool, month_key=month_key)
        await ctx.notify_updated(
            sync_status="ok",
            row_count_estimate=stats["total"],
            last_error=None,
        )
        return stats

    stats = await recalculate_cdr_details(ctx.pool, month_key=month_key)
    calltrace_updated_rows: int | None = None
    if not skip_calltrace:
        from blocks.rtu_cdr.calltrace_service import (
            enrich_missing_calltraces_safe,
            reset_calltrace_attempts,
        )

        await reset_calltrace_attempts(ctx.pool, month_key=month_key)
        ct_stats = await enrich_missing_calltraces_safe(ctx.pool, month_key=month_key, notify=False)
        if ct_stats is not None:
            calltrace_updated_rows = ct_stats.get("updated_rows", 0)

    now = datetime.now(timezone.utc)
    async with ctx.pool.acquire() as conn:
        await _notify_single_rtu_cdr_block_in_conn(
            conn,
            block_id=RTU_CDR_DETAILS_BLOCK_ID,
            view_key=VIEW_KEY_DETAILS,
            now=now,
            preserve_running=True,
        )
        marking_total = int(
            await conn.fetchval(
                """
                SELECT COALESCE(SUM(row_count), 0)::bigint
                FROM block_rtu_cdr.monthly_stats
                WHERE view_key = $1
                """,
                VIEW_KEY_MARKING,
            )
            or 0
        )
        if month_key:
            _, _, normalized_month = parse_month_key(month_key)
            marking_updated = int(
                await conn.fetchval(
                    """
                    SELECT COALESCE(row_count, 0)::bigint
                    FROM block_rtu_cdr.monthly_stats
                    WHERE view_key = $1 AND month_key = $2
                    """,
                    VIEW_KEY_MARKING,
                    normalized_month,
                )
                or 0
            )
        else:
            marking_updated = marking_total

    await ctx.notify_updated(
        sync_status="ok",
        row_count_estimate=marking_total,
        last_error=None,
    )
    result: dict[str, Any] = {
        "updated": marking_updated,
        "details_updated": stats["updated"],
        "total": marking_total,
    }
    if calltrace_updated_rows is not None:
        result["calltrace_updated_rows"] = calltrace_updated_rows
    return result
