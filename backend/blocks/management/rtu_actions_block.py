from __future__ import annotations

from pathlib import Path

from app.core.block_contract import (
    BlockDefinition,
    ColumnSpec,
    RowHighlightSpec,
)
from blocks.management.rtu_toggle_service import (
    MANAGEMENT_RTU_ACTIONS_BLOCK_ID,
    RESULT_ERROR_LABEL,
    startup_sync_rtu_actions_state,
)

MANAGEMENT_RTU_ACTIONS_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        key="created_at",
        label="Дата и время",
        type="datetime",
        width=150,
        min_width=130,
        tz_aware=True,
    ),
    ColumnSpec(
        key="actor",
        label="Пользователь",
        type="enum",
        width=125,
        min_width=95,
    ),
    ColumnSpec(
        key="action",
        label="Действие",
        type="enum",
        width=110,
        min_width=95,
        align="center",
    ),
    ColumnSpec(
        key="full_number",
        label="Номер",
        type="text",
        width=130,
        min_width=110,
        format="mono_bold",
    ),
    ColumnSpec(
        key="client",
        label="Клиент",
        type="text",
        width=200,
        min_width=135,
    ),
    ColumnSpec(
        key="equipment_name",
        label="Оборудование",
        type="text",
        width=210,
        min_width=145,
    ),
    ColumnSpec(
        key="equipment_id",
        label="ID РТУ",
        type="integer",
        width=85,
        min_width=70,
        align="right",
    ),
    ColumnSpec(
        key="status_before",
        label="Было",
        type="enum",
        width=100,
        min_width=85,
        align="center",
    ),
    ColumnSpec(
        key="status_after",
        label="Стало",
        type="enum",
        width=100,
        min_width=85,
        align="center",
    ),
    ColumnSpec(
        key="result",
        label="Результат",
        type="enum",
        width=110,
        min_width=95,
        align="center",
    ),
    ColumnSpec(
        key="details",
        label="Детали",
        type="text",
        width=320,
        min_width=180,
    ),
)

MANAGEMENT_RTU_ACTIONS_BLOCK = BlockDefinition(
    id=MANAGEMENT_RTU_ACTIONS_BLOCK_ID,
    title="Действия",
    group_id="management",
    group="Управление",
    group_order=10,
    icon="history",
    order=20,
    description=(
        "Журнал включений и выключений оконечного оборудования в РТУ МТТ 2.2 "
        "с результатами контрольной проверки."
    ),
    schema_name="block_management",
    table_name="rtu_actions",
    pk_column="id",
    default_sort_column="created_at",
    default_sort_dir="desc",
    page_size=100,
    columns=MANAGEMENT_RTU_ACTIONS_COLUMNS,
    row_highlights=(
        RowHighlightSpec(
            column="result",
            equals=RESULT_ERROR_LABEL,
            tone="danger",
        ),
    ),
    migrations_dir=Path(__file__).resolve().parent / "migrations",
    migrations_scope="block:block_management",
    global_search_enabled=True,
    global_search_columns=("full_number", "client", "equipment_name", "actor", "details"),
    global_search_placeholder="Поиск: номер, клиент, оборудование, пользователь...",
    export_xlsx_enabled=True,
    import_xlsx_enabled=False,
    startup_hook=startup_sync_rtu_actions_state,
)
