from __future__ import annotations

from pathlib import Path
from typing import Any

import asyncpg

from app.core.block_contract import (
    ActionSpec,
    AddParamFn,
    BlockDefinition,
    ColumnSpec,
    RowHighlightSpec,
    ToolbarControlSpec,
)
from blocks.management.rtu_numbers_service import (
    MISSING_MINTSIFRY_LABEL,
    handle_refresh_rtu_numbers_action,
    startup_rebuild_rtu_numbers,
)

STATUS_INACTIVE_LABEL = "Неактивно"


def build_management_rtu_numbers_where(
    custom_filters: dict[str, Any],
    add_param: AddParamFn,
) -> list[str]:
    """Translate the toolbar checkbox 'Неактивные' into a SQL filter predicate."""
    raw = custom_filters.get("inactive_only")
    if raw is None:
        return []
    if str(raw).strip().lower() in ("1", "true", "yes", "on"):
        p = add_param(STATUS_INACTIVE_LABEL)
        return [f'"status" = {p}']
    return []


async def load_management_rtu_numbers_badges(
    pool: asyncpg.Pool,
    block: BlockDefinition,
) -> dict[str, int]:
    """Return live count badge for inactive RTU numbers in the toolbar."""
    async with pool.acquire() as conn:
        inactive_count = await conn.fetchval(
            f'SELECT COUNT(*) FROM {block.qualified_table} WHERE "status" = $1',
            STATUS_INACTIVE_LABEL,
        )
    return {"inactive_only": int(inactive_count or 0)}

MANAGEMENT_RTU_NUMBERS_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        key="city",
        label="Город",
        type="text",
        width=180,
        min_width=130,
    ),
    ColumnSpec(
        key="region",
        label="Регион",
        type="text",
        width=210,
        min_width=140,
    ),
    ColumnSpec(
        key="abc",
        label="ABC",
        type="text",
        width=105,
        min_width=90,
        align="left",
        format="mono_bold",
    ),
    ColumnSpec(
        key="local_number",
        label="Номер",
        type="text",
        width=105,
        min_width=90,
        align="right",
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
        key="channels",
        label="Канальность",
        type="integer",
        width=105,
        min_width=85,
        align="right",
    ),
    ColumnSpec(
        key="mask",
        label="Маска",
        type="text",
        width=105,
        min_width=90,
        align="left",
        format="mono",
    ),
    ColumnSpec(
        key="mask_type",
        label="Тип",
        type="enum",
        width=170,
        min_width=120,
    ),
    ColumnSpec(
        key="sale_price",
        label="Продажа",
        type="text",
        width=115,
        min_width=90,
        align="right",
    ),
    ColumnSpec(
        key="premium_price",
        label="Премиум",
        type="integer",
        width=100,
        min_width=85,
        align="right",
    ),
    ColumnSpec(
        key="operator",
        label="Оператор связи",
        type="text",
        width=230,
        min_width=160,
    ),
    ColumnSpec(
        key="geography",
        label="География",
        type="text",
        width=230,
        min_width=160,
    ),
    ColumnSpec(
        key="equipment_name",
        label="Название",
        type="text",
        width=220,
        min_width=150,
    ),
    ColumnSpec(
        key="status",
        label="Статус",
        type="enum",
        width=105,
        min_width=90,
        align="center",
        cell_action="toggle_rtu_status",
    ),
)

MANAGEMENT_RTU_NUMBERS_BLOCK = BlockDefinition(
    id="management_rtu_numbers",
    title="Номера РТУ",
    group_id="management",
    group="Управление",
    group_order=10,
    icon="sliders",
    order=10,
    description=(
        "Сводная таблица оконечных номеров РТУ с обогащением из Тарификации, "
        "Масок и типов и реестра Нумерации Минцифры."
    ),
    schema_name="block_management",
    table_name="rtu_numbers",
    pk_column="sort_key",
    default_sort_column="abc",
    default_sort_dir="asc",
    page_size=100,
    columns=MANAGEMENT_RTU_NUMBERS_COLUMNS,
    toolbar_controls=(
        ToolbarControlSpec(
            id="inactive_only",
            kind="checkbox_toggle",
            label="Неактивные",
            tone="default",
        ),
    ),
    toolbar_badges_loader=load_management_rtu_numbers_badges,
    extra_where_builder=build_management_rtu_numbers_where,
    row_highlights=(
        RowHighlightSpec(
            column="operator",
            equals=MISSING_MINTSIFRY_LABEL,
            tone="critical",
        ),
        RowHighlightSpec(
            column="geography",
            equals=MISSING_MINTSIFRY_LABEL,
            tone="critical",
        ),
        RowHighlightSpec(
            column="status",
            equals=STATUS_INACTIVE_LABEL,
            tone="dark",
        ),
    ),
    extra_row_columns=("equipment_id", "full_number"),
    actions=(
        ActionSpec(
            id="refresh",
            label="Обновить",
            description="Пересчитать сводную таблицу номеров из РТУ, Тарификации, Масок и Нумерации",
        ),
    ),
    action_handlers={
        "refresh": handle_refresh_rtu_numbers_action,
    },
    migrations_dir=Path(__file__).resolve().parent / "migrations",
    migrations_scope="block:block_management",
    global_search_enabled=True,
    global_search_columns=("abc", "local_number", "mask"),
    global_search_extra_columns=("full_number",),
    global_search_placeholder="Поиск: номер, ABC, маска...",
    export_xlsx_enabled=True,
    import_xlsx_enabled=False,
    startup_hook=startup_rebuild_rtu_numbers,
)
