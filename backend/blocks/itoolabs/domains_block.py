from __future__ import annotations

from pathlib import Path

from app.core.block_contract import (
    ActionSpec,
    BlockDefinition,
    CollectorSpec,
    ColumnSpec,
    RowHighlightSpec,
)
from blocks.itoolabs.client import ITOOLABS_GROUP_ID
from blocks.itoolabs.domains_collector import (
    STATUS_DISABLED,
    STATUS_FROZEN,
    collect_itoolabs_domains,
)

ITOOLABS_DOMAINS_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        key="name",
        label="Домен",
        type="text",
        width=220,
        min_width=150,
        format="mono_bold",
    ),
    ColumnSpec(
        key="client",
        label="Клиент",
        type="text",
        width=210,
        min_width=140,
    ),
    ColumnSpec(
        key="status",
        label="Статус",
        type="enum",
        width=110,
        min_width=95,
        align="center",
    ),
    ColumnSpec(
        key="telnums_count",
        label="Номеров",
        type="integer",
        width=90,
        min_width=75,
        align="right",
    ),
    ColumnSpec(
        key="accounts_count",
        label="Абонентов",
        type="integer",
        width=95,
        min_width=80,
        align="right",
    ),
    ColumnSpec(
        key="accounts_limit",
        label="Лимит абонентов",
        type="integer",
        width=125,
        min_width=100,
        align="right",
    ),
    ColumnSpec(
        key="group_count",
        label="Отделов",
        type="integer",
        width=85,
        min_width=75,
        align="right",
    ),
    ColumnSpec(
        key="ext_digits",
        label="Длина внутр.",
        type="integer",
        width=105,
        min_width=85,
        align="right",
    ),
    ColumnSpec(
        key="route",
        label="Маршрут",
        type="enum",
        width=170,
        min_width=120,
    ),
    ColumnSpec(
        key="dialplan",
        label="Диал-план",
        type="enum",
        width=170,
        min_width=120,
    ),
    ColumnSpec(
        key="record_expiration_days",
        label="Записи (дн.)",
        type="integer",
        width=105,
        min_width=85,
        align="right",
    ),
    ColumnSpec(
        key="created_at",
        label="Создан",
        type="datetime",
        width=145,
        min_width=130,
        format="mono",
        tz_aware=True,
    ),
)

assert len(ITOOLABS_DOMAINS_COLUMNS) == 12

ITOOLABS_DOMAINS_BLOCK = BlockDefinition(
    id="itoolabs_domains",
    title="Домены ВАТС",
    group_id=ITOOLABS_GROUP_ID,
    group="iTooLabs",
    group_order=28,
    icon="globe",
    order=10,
    description=(
        "Клиентские домены ВАТС iTooLabs с параметрами и статистикой "
        "(системные домены исключены, строго read-only)."
    ),
    schema_name="block_itoolabs",
    table_name="domains",
    pk_column="name",
    default_sort_column="name",
    default_sort_dir="asc",
    page_size=100,
    columns=ITOOLABS_DOMAINS_COLUMNS,
    row_highlights=(
        RowHighlightSpec(column="status", equals=STATUS_FROZEN, tone="muted"),
        RowHighlightSpec(column="status", equals=STATUS_DISABLED, tone="muted"),
    ),
    actions=(
        ActionSpec(
            id="sync_now",
            label="Обновить сейчас",
            description="Загрузить актуальный список доменов ВАТС и их статистику из iTooLabs API (строго read-only)",
        ),
    ),
    collector=CollectorSpec(
        handler=collect_itoolabs_domains,
        interval_seconds=3600.0,
        run_on_start=False,
        align_to_minute=True,
    ),
    migrations_dir=Path(__file__).resolve().parent / "migrations",
    migrations_scope="block:block_itoolabs",
    global_search_enabled=True,
    global_search_columns=("name",),
    global_search_placeholder="Поиск: домен ВАТС...",
    export_xlsx_enabled=True,
)
