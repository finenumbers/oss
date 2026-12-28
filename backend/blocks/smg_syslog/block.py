from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import asyncpg

from app.core.block_contract import (
    BlockDefinition,
    BlockViewSpec,
    ColumnSpec,
    RowHighlightSpec,
    ToolbarControlSpec,
)
from app.core.query_engine import QueryValidationError
from blocks.rtu_cdr.month_scope import (
    MONTH_CONTROL_ID,
    current_utc_month_key,
    format_ru_month_label,
    month_bounds_naive_utc,
    parse_month_key,
)
from blocks.smg_cdr.scope import ALL_FILES_NODE_VALUE, UNASSIGNED_NODE_VALUE
from blocks.smg_syslog.config import SMG_CDR_GROUP_ID, SMG_SYSLOG_BLOCK_ID

NODE_CONTROL_ID = "node"

VIEW_KEY_ARCHIVES = "archives"
VIEW_KEY_EVENTS = "events"
SLOT_CONTROL_ID = "slot"

SMG_SYSLOG_MONTH_CONTROL = ToolbarControlSpec(
    id=MONTH_CONTROL_ID,
    kind="month_select",
    label="Месяц",
    placeholder="Выбор месяца (локальное время SMG)",
    is_scope=True,
)

SMG_SYSLOG_NODE_CONTROL = ToolbarControlSpec(
    id=NODE_CONTROL_ID,
    kind="select",
    label="Узел связи",
    placeholder="Добавьте узел связи в настройках",
    is_scope=True,
)

SMG_SYSLOG_ARCHIVE_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        key="node_name",
        label="Узел связи",
        type="enum",
        width=165,
        min_width=120,
    ),
    ColumnSpec(
        key="slot_local_start",
        label="10-мин блок",
        type="datetime",
        width=155,
        min_width=135,
        format="mono_bold",
    ),
    ColumnSpec(
        key="source_timezone",
        label="Часовой пояс",
        type="enum",
        width=145,
        min_width=110,
        format="mono",
    ),
    ColumnSpec(
        key="is_active",
        label="Активный",
        type="boolean",
        width=90,
        min_width=80,
    ),
    ColumnSpec(
        key="line_count",
        label="Строк",
        type="integer",
        width=100,
        min_width=80,
        align="right",
        format="thousands",
    ),
    ColumnSpec(
        key="raw_bytes",
        label="Исходный (байт)",
        type="integer",
        width=125,
        min_width=95,
        align="right",
        format="thousands",
    ),
    ColumnSpec(
        key="compressed_bytes",
        label="Архив (байт)",
        type="integer",
        width=120,
        min_width=95,
        align="right",
        format="thousands",
    ),
    ColumnSpec(
        key="rel_path",
        label="Файл архива",
        type="text",
        width=280,
        min_width=180,
        format="mono",
    ),
    ColumnSpec(
        key="last_received_at",
        label="Последняя запись",
        type="datetime",
        width=155,
        min_width=135,
        format="mono",
    ),
)

SMG_SYSLOG_EVENTS_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        key="event_time",
        label="Время SMG",
        type="datetime",
        width=165,
        min_width=145,
        format="mono",
    ),
    ColumnSpec(
        key="node_name",
        label="Узел связи",
        type="enum",
        width=145,
        min_width=110,
    ),
    ColumnSpec(
        key="stream_type",
        label="Поток",
        type="enum",
        width=115,
        min_width=95,
    ),
    ColumnSpec(
        key="severity_label",
        label="Уровень",
        type="enum",
        width=82,
        min_width=70,
        format="mono_bold",
    ),
    ColumnSpec(
        key="subsystem",
        label="Подсистема",
        type="enum",
        width=105,
        min_width=85,
        format="mono",
    ),
    ColumnSpec(
        key="call_ctx",
        label="Вызов",
        type="text",
        width=92,
        min_width=78,
        format="mono",
    ),
    ColumnSpec(
        key="app_tag",
        label="Источник",
        type="enum",
        width=105,
        min_width=85,
        format="mono",
    ),
    ColumnSpec(
        key="message",
        label="Сообщение",
        type="text",
        width=None,
        min_width=320,
        format="mono",
    ),
)

SMG_SYSLOG_EVENTS_HIGHLIGHTS: tuple[RowHighlightSpec, ...] = (
    RowHighlightSpec(column="severity_label", equals="EMERG", tone="critical"),
    RowHighlightSpec(column="severity_label", equals="ALERT", tone="critical"),
    RowHighlightSpec(column="severity_label", equals="CRIT", tone="critical"),
    RowHighlightSpec(column="severity_label", equals="ERR", tone="danger"),
    RowHighlightSpec(column="severity_label", equals="WARN", tone="warning"),
)


def _current_local_month_key(tz_name: str | None) -> str:
    if tz_name:
        try:
            return datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m")
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            pass
    return current_utc_month_key()


def _format_count(count: int) -> str:
    return f"{max(0, int(count)):,}".replace(",", " ")


async def _resolve_events_partition_utc_bounds(
    conn: asyncpg.Connection,
) -> tuple[datetime, datetime] | None:
    """Return `[min_utc, max_utc_exclusive)` covered by currently existing `events_YYYY_MM_DD` partitions."""
    has_events = await conn.fetchval("SELECT to_regclass('block_smg_syslog.events') IS NOT NULL")
    if not has_events:
        return None
    rows = await conn.fetch(
        """
        SELECT c.relname
        FROM pg_inherits i
        JOIN pg_class c ON c.oid = i.inhrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE i.inhparent = 'block_smg_syslog.events'::regclass
          AND n.nspname = 'block_smg_syslog'
          AND c.relname ~ '^events_\\d{4}_\\d{2}_\\d{2}$'
        """
    )
    dates: list[datetime] = []
    for r in rows:
        name = str(r["relname"])
        try:
            dt = datetime.strptime(name[len("events_") :], "%Y_%m_%d").replace(tzinfo=timezone.utc)
            dates.append(dt)
        except ValueError:
            continue
    if not dates:
        return None
    return min(dates), max(dates) + timedelta(days=1)


def _build_events_scope_where(custom_filters: dict[str, Any], add_param: Any) -> list[str]:
    """Scope `events_view` strictly to ONE individual SMG node and ONE month (or 10-min slot).

    Never returns a combined multi-SMG event array because each SMG gateway uses its own local time:
    - `__all__` / `__unassigned__` -> `FALSE` (0 rows).
    - Explicit `node` -> `"node_key" = $N`.
    - Omitted `node` -> defaults strictly to the first configured SMG node in `block_smg_cdr.sources`.
    """
    clauses: list[str] = []

    raw_slot = str(custom_filters.get(SLOT_CONTROL_ID) or "").strip()
    slot_dt: datetime | None = None
    if raw_slot:
        try:
            slot_dt = datetime.fromisoformat(raw_slot).replace(tzinfo=None)
        except ValueError:
            slot_dt = None

    if slot_dt is not None:
        p_slot = add_param(slot_dt)
        p_recv_start = add_param((slot_dt - timedelta(days=1)).replace(tzinfo=timezone.utc))
        p_recv_end = add_param((slot_dt + timedelta(days=1, minutes=10)).replace(tzinfo=timezone.utc))
        clauses.append(f'"received_at" >= {p_recv_start}')
        clauses.append(f'"received_at" < {p_recv_end}')
        clauses.append(f'"slot_local_start" = {p_slot}')
    else:
        year, month, _key = parse_month_key(custom_filters.get(MONTH_CONTROL_ID))
        start, end = month_bounds_naive_utc(year, month)
        p_recv_start = add_param((start - timedelta(days=1)).replace(tzinfo=timezone.utc))
        p_recv_end = add_param((end + timedelta(days=1)).replace(tzinfo=timezone.utc))
        p_start = add_param(start)
        p_end = add_param(end)
        clauses.append(f'"received_at" >= {p_recv_start}')
        clauses.append(f'"received_at" < {p_recv_end}')
        clauses.append(f'"event_time" >= {p_start}')
        clauses.append(f'"event_time" < {p_end}')

    raw_node = str(custom_filters.get(NODE_CONTROL_ID) or "").strip()
    if raw_node in (ALL_FILES_NODE_VALUE, UNASSIGNED_NODE_VALUE):
        clauses.append("FALSE")
    elif raw_node:
        p_node = add_param(raw_node)
        clauses.append(f'"node_key" = {p_node}')
    else:
        clauses.append(
            '"node_key" = ('
            "SELECT source_marker FROM block_smg_cdr.sources "
            "ORDER BY sort_order ASC, node_name ASC LIMIT 1"
            ")"
        )

    return clauses


async def _load_events_scoped_total_count(
    conn: asyncpg.Connection,
    _block: BlockDefinition,
    custom_filters: dict[str, Any],
) -> int | None:
    """Fast O(1) count of indexed Syslog events for `(node, month)` or `(node, slot)` via `archive_blocks`."""
    raw_node = str(custom_filters.get(NODE_CONTROL_ID) or "").strip()
    if raw_node in (ALL_FILES_NODE_VALUE, UNASSIGNED_NODE_VALUE):
        return 0

    has_sources = await conn.fetchval("SELECT to_regclass('block_smg_cdr.sources') IS NOT NULL")
    has_archives = await conn.fetchval(
        "SELECT to_regclass('block_smg_syslog.archive_blocks') IS NOT NULL"
    )
    if not has_sources or not has_archives:
        return None

    if raw_node:
        resolved_node = await conn.fetchval(
            "SELECT source_marker FROM block_smg_cdr.sources WHERE source_marker = $1",
            raw_node,
        )
    else:
        resolved_node = await conn.fetchval(
            """
            SELECT source_marker
            FROM block_smg_cdr.sources
            ORDER BY sort_order ASC, node_name ASC
            LIMIT 1
            """
        )
    if not resolved_node:
        return 0

    part_bounds = await _resolve_events_partition_utc_bounds(conn)
    if part_bounds is None:
        return 0
    min_part_utc, max_part_utc = part_bounds

    raw_slot = str(custom_filters.get(SLOT_CONTROL_ID) or "").strip()
    slot_dt: datetime | None = None
    if raw_slot:
        try:
            slot_dt = datetime.fromisoformat(raw_slot).replace(tzinfo=None)
        except ValueError:
            slot_dt = None

    if slot_dt is not None:
        val = await conn.fetchval(
            """
            SELECT COALESCE(SUM(line_count), 0)::bigint
            FROM block_smg_syslog.archive_blocks
            WHERE node_key = $1
              AND slot_local_start = $2
              AND slot_utc_start >= $3
              AND slot_utc_start < $4
            """,
            str(resolved_node),
            slot_dt,
            min_part_utc,
            max_part_utc,
        )
        return int(val or 0)

    year, month, _key = parse_month_key(custom_filters.get(MONTH_CONTROL_ID))
    start, end = month_bounds_naive_utc(year, month)
    val = await conn.fetchval(
        """
        SELECT COALESCE(SUM(line_count), 0)::bigint
        FROM block_smg_syslog.archive_blocks
        WHERE node_key = $1
          AND slot_local_start >= $2
          AND slot_local_start < $3
          AND slot_utc_start >= $4
          AND slot_utc_start < $5
        """,
        str(resolved_node),
        start,
        end,
        min_part_utc,
        max_part_utc,
    )
    return int(val or 0)


async def _load_events_toolbar_options(
    pool: asyncpg.Pool,
    _block: BlockDefinition,
    custom_filters: dict[str, Any] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Return dropdown options for `month` and `node` (`Узел связи`) — strictly individual SMG nodes."""
    cflt = custom_filters or {}
    raw_month_in = cflt.get(MONTH_CONTROL_ID)
    explicit_month: str | None = None
    if raw_month_in is not None and str(raw_month_in).strip():
        try:
            _, _, explicit_month = parse_month_key(raw_month_in)
        except QueryValidationError:
            explicit_month = None

    async with pool.acquire() as conn:
        has_sources = await conn.fetchval("SELECT to_regclass('block_smg_cdr.sources') IS NOT NULL")
        has_archives = await conn.fetchval(
            "SELECT to_regclass('block_smg_syslog.archive_blocks') IS NOT NULL"
        )

        src_rows = (
            await conn.fetch(
                """
                SELECT source_marker, node_name, timezone
                FROM block_smg_cdr.sources
                ORDER BY sort_order ASC, node_name ASC
                """
            )
            if has_sources
            else []
        )

        known_markers = {str(r["source_marker"]) for r in src_rows}
        tz_by_marker = {str(r["source_marker"]): str(r["timezone"] or "") for r in src_rows}

        counts: dict[tuple[str, str], int] = {}
        if has_archives and src_rows:
            part_bounds = await _resolve_events_partition_utc_bounds(conn)
            if part_bounds is not None:
                min_part_utc, max_part_utc = part_bounds
                m_rows = await conn.fetch(
                    """
                    SELECT
                        to_char(slot_local_start, 'YYYY-MM') AS month_key,
                        node_key,
                        COALESCE(SUM(line_count), 0)::bigint AS cnt
                    FROM block_smg_syslog.archive_blocks_view
                    WHERE slot_utc_start >= $1
                      AND slot_utc_start < $2
                    GROUP BY 1, 2
                    """,
                    min_part_utc,
                    max_part_utc,
                )
                for r in m_rows:
                    if r["month_key"] and r["node_key"]:
                        counts[(str(r["month_key"]), str(r["node_key"]))] = int(r["cnt"] or 0)

    req_node = str(cflt.get(NODE_CONTROL_ID) or "").strip()
    default_node = str(src_rows[0]["source_marker"]) if src_rows else ""
    active_node = req_node if req_node in known_markers else default_node
    local_curr_key = _current_local_month_key(tz_by_marker.get(active_node))

    month_counts: dict[str, int] = {}
    if active_node:
        for (mk, nk), cnt in counts.items():
            if nk == active_node and cnt > 0:
                month_counts[mk] = month_counts.get(mk, 0) + cnt
    if local_curr_key not in month_counts:
        month_counts[local_curr_key] = 0

    non_empty_months = [mk for mk, cnt in month_counts.items() if cnt > 0]
    if month_counts.get(local_curr_key, 0) > 0 or not non_empty_months:
        default_month = local_curr_key
    else:
        default_month = max(non_empty_months)

    active_month = explicit_month or default_month
    if active_month not in month_counts:
        month_counts[active_month] = 0

    node_options: list[dict[str, Any]] = []
    for r in src_rows:
        mk = str(r["source_marker"])
        name = str(r["node_name"])
        cnt_in_month = counts.get((active_month, mk), 0)
        node_options.append(
            {
                "value": mk,
                "label": f"{name} ({_format_count(cnt_in_month)})",
                "count": cnt_in_month,
                "default": mk == default_node,
            }
        )

    month_options = [
        {
            "value": mk,
            "label": format_ru_month_label(mk, month_counts[mk]),
            "count": month_counts[mk],
            "default": mk == default_month,
        }
        for mk in sorted(month_counts.keys(), reverse=True)
    ]

    return {
        MONTH_CONTROL_ID: month_options,
        NODE_CONTROL_ID: node_options,
    }


SMG_SYSLOG_BLOCK = BlockDefinition(
    id=SMG_SYSLOG_BLOCK_ID,
    title="Syslog",
    group_id=SMG_CDR_GROUP_ID,
    group="Трафик SMG",
    group_order=23,
    icon="terminal",
    order=30,
    description=(
        "Приём, бессрочное архивирование (10-минутные блоки .log / .log.gz в локальном времени каждого SMG) "
        "и индексированный анализ (по умолчанию 7 дней) Syslog-данных цифровых шлюзов Eltex SMG-1016M (UDP 5514)."
    ),
    schema_name="block_smg_syslog",
    table_name="archive_blocks_view",
    pk_column="id",
    default_sort_column="slot_local_start",
    default_sort_dir="desc",
    page_size=100,
    columns=SMG_SYSLOG_ARCHIVE_COLUMNS,
    toolbar_controls=(SMG_SYSLOG_MONTH_CONTROL, SMG_SYSLOG_NODE_CONTROL),
    toolbar_options_loader=_load_events_toolbar_options,
    views=(
        BlockViewSpec(
            id=VIEW_KEY_ARCHIVES,
            label="Архивы (10-мин блоки)",
            table_name="archive_blocks_view",
            columns=SMG_SYSLOG_ARCHIVE_COLUMNS,
            pk_column="id",
            default_sort_column="slot_local_start",
            default_sort_dir="desc",
            default=True,
            description=(
                "Бессрочное хранилище полных Syslog-данных по узлам SMG-1016M: "
                "Год → Месяц → День → Час → 10-минутные блоки (текущий блок незаархивирован)."
            ),
            global_search_columns=("node_name", "rel_path"),
            global_search_placeholder="Поиск: узел, файл...",
        ),
        BlockViewSpec(
            id=VIEW_KEY_EVENTS,
            label="События (индекс 7 дн.)",
            table_name="events_view",
            columns=SMG_SYSLOG_EVENTS_COLUMNS,
            pk_column="id",
            default_sort_column="event_time",
            default_sort_dir="desc",
            description=(
                "Индексированные события Syslog за последние 7 дней (срок настраивается) по всем 3 потокам SMG-1016M "
                "(Трассировки, Конфигурация, Доступ) с фильтрацией и поиском."
            ),
            row_highlights=SMG_SYSLOG_EVENTS_HIGHLIGHTS,
            scope_where_builder=_build_events_scope_where,
            scoped_total_count_loader=_load_events_scoped_total_count,
            toolbar_options_loader=_load_events_toolbar_options,
            global_search_columns=("message", "call_ctx", "app_tag", "subsystem"),
            global_search_placeholder="Поиск: текст, номер, [Cxxxxxx], RADIUS...",
        ),
    ),
    migrations_dir=Path(__file__).resolve().parent / "migrations",
    migrations_scope="block:block_smg_syslog",
    global_search_enabled=True,
    export_xlsx_enabled=True,
    use_cached_total_count=False,
)
