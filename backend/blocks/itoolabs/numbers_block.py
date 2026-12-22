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
from blocks.itoolabs.numbers_collector import (
    NUMBER_STATUS_BLOCKED,
    NUMBER_STATUS_DISABLED,
    NUMBER_STATUS_FREE,
    NUMBER_STATUS_FULL_BLOCK,
    collect_itoolabs_numbers,
)

ITOOLABS_NUMBERS_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        key="telnum",
        label="Номер",
        type="text",
        width=135,
        min_width=110,
        format="mono_bold",
    ),
    ColumnSpec(
        key="domain",
        label="Домен ВАТС",
        type="text",
        width=210,
        min_width=145,
        format="mono",
    ),
    ColumnSpec(
        key="client",
        label="Клиент",
        type="text",
        width=200,
        min_width=135,
    ),
    ColumnSpec(
        key="status",
        label="Статус",
        type="enum",
        width=135,
        min_width=105,
        align="center",
    ),
    ColumnSpec(
        key="gateways",
        label="Шлюзы",
        type="text",
        width=160,
        min_width=110,
    ),
    ColumnSpec(
        key="location",
        label="Регион",
        type="enum",
        width=155,
        min_width=110,
    ),
    ColumnSpec(
        key="main_phone",
        label="Основной",
        type="boolean",
        width=90,
        min_width=80,
    ),
    ColumnSpec(
        key="is_fmc",
        label="FMC",
        type="boolean",
        width=75,
        min_width=65,
    ),
    ColumnSpec(
        key="is_local",
        label="Другой оператор",
        type="boolean",
        width=125,
        min_width=100,
    ),
)

assert len(ITOOLABS_NUMBERS_COLUMNS) == 9

ITOOLABS_NUMBERS_BLOCK = BlockDefinition(
    id="itoolabs_numbers",
    title="Номера ВАТС",
    group_id=ITOOLABS_GROUP_ID,
    group="iTooLabs",
    group_order=25,
    icon="phone",
    order=20,
    description=(
        "Телефонные номера ВАТС iTooLabs (глобальный пул и привязка к клиентским доменам, "
        "строго read-only)."
    ),
    schema_name="block_itoolabs",
    table_name="numbers",
    pk_column="row_key",
    default_sort_column="telnum",
    default_sort_dir="asc",
    page_size=100,
    columns=ITOOLABS_NUMBERS_COLUMNS,
    row_highlights=(
        RowHighlightSpec(column="status", equals=NUMBER_STATUS_FREE, tone="muted"),
        RowHighlightSpec(column="status", equals=NUMBER_STATUS_DISABLED, tone="muted"),
        RowHighlightSpec(column="status", equals=NUMBER_STATUS_BLOCKED, tone="danger"),
        RowHighlightSpec(column="status", equals=NUMBER_STATUS_FULL_BLOCK, tone="danger"),
    ),
    actions=(
        ActionSpec(
            id="sync_now",
            label="Обновить сейчас",
            description="Загрузить актуальный список номеров ВАТС из iTooLabs API (строго read-only)",
        ),
    ),
    collector=CollectorSpec(
        handler=collect_itoolabs_numbers,
        interval_seconds=3600.0,
        run_on_start=False,
        align_to_minute=True,
    ),
    migrations_dir=Path(__file__).resolve().parent / "migrations",
    migrations_scope="block:block_itoolabs",
    global_search_enabled=True,
    global_search_columns=("telnum", "domain"),
    global_search_placeholder="Поиск: номер, домен ВАТС...",
    export_xlsx_enabled=True,
)
