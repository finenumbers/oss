from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import asyncpg

from app.core.block_contract import (
    BlockDefinition,
    BlockViewSpec,
    ColumnSpec,
    RowHighlightSpec,
    ToolbarControlSpec,
)
from blocks.rtu_cdr.month_scope import (
    MONTH_CONTROL_ID,
    current_utc_month_key,
    format_ru_month_label,
    month_bounds_naive_utc,
    parse_month_key,
)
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
    placeholder="Все узлы SMG",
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


def _build_events_scope_where(custom_filters: dict[str, Any], add_param: Any) -> list[str]:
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
    if raw_node and raw_node != "__all__":
        p_node = add_param(raw_node)
        clauses.append(f'"node_key" = {p_node}')

    return clauses


async def _load_events_toolbar_options(
    pool: asyncpg.Pool,
    _block: BlockDefinition,
    _custom_filters: dict[str, Any] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    async with pool.acquire() as conn:
        has_sources = await conn.fetchval("SELECT to_regclass('block_smg_cdr.sources') IS NOT NULL")
        has_archives = await conn.fetchval(
            "SELECT to_regclass('block_smg_syslog.archive_blocks') IS NOT NULL"
        )

        node_options: list[dict[str, Any]] = [
            {"value": "__all__", "label": "Все узлы SMG", "default": True}
        ]
        if has_sources:
            src_rows = await conn.fetch(
                """
                SELECT source_marker, node_name, timezone
                FROM block_smg_cdr.sources
                ORDER BY sort_order ASC, node_name ASC
                """
            )
            for r in src_rows:
                mk = str(r["source_marker"])
                node_options.append(
                    {"value": mk, "label": f"{r['node_name']} ({r['timezone']})"}
                )

        month_counts: dict[str, int] = {}
        if has_archives:
            m_rows = await conn.fetch(
                """
                SELECT
                    to_char(slot_local_start, 'YYYY-MM') AS month_key,
                    COALESCE(SUM(line_count), 0)::bigint AS cnt
                FROM block_smg_syslog.archive_blocks_view
                GROUP BY 1
                ORDER BY 1 DESC
                LIMIT 24
                """
            )
            for r in m_rows:
                if r["month_key"]:
                    month_counts[str(r["month_key"])] = int(r["cnt"] or 0)

    cur_month = current_utc_month_key()
    month_keys = list(month_counts.keys())
    if cur_month not in month_counts:
        month_keys.insert(0, cur_month)
        month_counts[cur_month] = 0
    month_options = [
        {
            "value": mk,
            "label": format_ru_month_label(mk, month_counts.get(mk, 0)),
            "count": month_counts.get(mk, 0),
            **({"default": True} if idx == 0 else {}),
        }
        for idx, mk in enumerate(month_keys)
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
