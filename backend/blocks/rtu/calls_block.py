from __future__ import annotations

from pathlib import Path

from app.core.block_contract import (
    ActionSpec,
    BlockDefinition,
    CollectorSpec,
    ColumnSpec,
    RowHighlightSpec,
)
from blocks.rtu.calls_collector import (
    CALL_CATEGORY_PHANTOM,
    CALL_STATE_TRYING,
    collect_rtu_active_calls,
)

RTU_CALLS_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        key="category",
        label="Категория",
        type="enum",
        width=110,
        min_width=90,
    ),
    ColumnSpec(
        key="call_state",
        label="Состояние вызова",
        type="enum",
        width=165,
        min_width=130,
    ),
    ColumnSpec(
        key="setup_time",
        label="Время начала",
        type="datetime",
        width=145,
        min_width=135,
        format="mono",
    ),
    ColumnSpec(
        key="connect_time",
        label="Время соединения",
        type="datetime",
        width=145,
        min_width=135,
        format="mono",
    ),
    ColumnSpec(
        key="a_number",
        label="А-номер",
        type="text",
        width=130,
        min_width=105,
        format="mono_bold",
    ),
    ColumnSpec(
        key="a_party",
        label="Сторона A",
        type="text",
        width=200,
        min_width=130,
    ),
    ColumnSpec(
        key="b_number",
        label="Б-номер",
        type="text",
        width=130,
        min_width=105,
        format="mono_bold",
    ),
    ColumnSpec(
        key="b_party",
        label="Сторона Б",
        type="text",
        width=200,
        min_width=130,
    ),
    ColumnSpec(
        key="direction",
        label="Направление",
        type="enum",
        width=120,
        min_width=95,
    ),
    ColumnSpec(
        key="duration_sec",
        label="Секунды",
        type="integer",
        width=85,
        min_width=75,
        align="right",
    ),
    ColumnSpec(
        key="incoming_device",
        label="Инициирующее устройство",
        type="text",
        width=200,
        min_width=140,
    ),
    ColumnSpec(
        key="outgoing_device",
        label="Терминирующее устройство",
        type="text",
        width=210,
        min_width=140,
    ),
    ColumnSpec(
        key="dialpeer",
        label="Объект набора",
        type="text",
        width=180,
        min_width=130,
    ),
    ColumnSpec(
        key="initiator_addr",
        label="Инициатор",
        type="text",
        width=165,
        min_width=135,
        format="mono",
    ),
    ColumnSpec(
        key="terminator_addr",
        label="Терминатор",
        type="text",
        width=165,
        min_width=135,
        format="mono",
    ),
)

RTU_CALLS_BLOCK = BlockDefinition(
    id="rtu_calls",
    title="Активные",
    group_id="rtu",
    group="Софтсвитч РТУ",
    group_order=20,
    icon="phone",
    order=30,
    description=(
        "Активные транзитные вызовы Satel RTU MTT 2.2 (только чтение, склейка ПУпр + ПКомм, "
        "автообновление каждые 3 сек при открытом разделе)"
    ),
    schema_name="block_rtu",
    table_name="active_calls",
    pk_column="conf_id",
    default_sort_column="setup_time",
    default_sort_dir="desc",
    page_size=100,
    columns=RTU_CALLS_COLUMNS,
    row_highlights=(
        RowHighlightSpec(
            column="category",
            equals=CALL_CATEGORY_PHANTOM,
            tone="success",
        ),
        RowHighlightSpec(
            column="call_state",
            equals=CALL_STATE_TRYING,
            tone="info",
        ),
    ),
    actions=(
        ActionSpec(
            id="sync_now",
            label="Обновить сейчас",
            description="Загрузить актуальные активные вызовы из РТУ МТТ 2.2 (строго read-only)",
        ),
    ),
    collector=CollectorSpec(
        handler=collect_rtu_active_calls,
        interval_seconds=None,
        run_on_start=False,
        on_demand_interval_seconds=3.0,
    ),
    migrations_dir=Path(__file__).resolve().parent / "migrations",
    migrations_scope="block:block_rtu",
    global_search_enabled=True,
    global_search_columns=("a_number", "b_number", "initiator_addr", "terminator_addr"),
    global_search_placeholder="Поиск: А/Б-номер, IP-адрес...",
    export_xlsx_enabled=True,
)
