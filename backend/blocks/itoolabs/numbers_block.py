from __future__ import annotations

from pathlib import Path
from typing import Any

import asyncpg

from app.core.block_contract import (
    ActionSpec,
    AddParamFn,
    BlockDefinition,
    CollectorSpec,
    ColumnSpec,
    RowHighlightSpec,
    ToolbarControlSpec,
)
from blocks.itoolabs.client import ITOOLABS_GROUP_ID
from blocks.itoolabs.numbers_collector import (
    ITOOLABS_NUMBERS_BLOCK_ID,
    MISSING_IN_RTU_LABEL,
    NUMBER_STATUS_BLOCKED,
    NUMBER_STATUS_DISABLED,
    NUMBER_STATUS_FREE,
    NUMBER_STATUS_FULL_BLOCK,
    collect_itoolabs_numbers,
    startup_refresh_itoolabs_numbers_missing_in_rtu,
)


def build_itoolabs_numbers_where(
    custom_filters: dict[str, Any],
    add_param: AddParamFn,
) -> list[str]:
    """Translate the toolbar checkbox 'Нет в РТУ' into a SQL filter predicate."""
    raw = custom_filters.get("missing_in_rtu_only")
    if raw is None:
        return []
    if str(raw).strip().lower() in ("1", "true", "yes", "on"):
        p = add_param(MISSING_IN_RTU_LABEL)
        return [f'"missing_in_rtu" = {p}']
    return []


async def load_itoolabs_numbers_badges(
    pool: asyncpg.Pool,
    block: BlockDefinition,
) -> dict[str, int]:
    """Return live count badge for VPBX numbers missing in RTU equipment."""
    async with pool.acquire() as conn:
        missing_count = await conn.fetchval(
            f'SELECT COUNT(*) FROM {block.qualified_table} WHERE "missing_in_rtu" = $1',
            MISSING_IN_RTU_LABEL,
        )
    return {"missing_in_rtu_only": int(missing_count or 0)}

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
    ColumnSpec(
        key="missing_in_rtu",
        label="Нет в РТУ",
        type="enum",
        width=115,
        min_width=95,
        align="left",
    ),
)

assert len(ITOOLABS_NUMBERS_COLUMNS) == 10

ITOOLABS_NUMBERS_BLOCK = BlockDefinition(
    id=ITOOLABS_NUMBERS_BLOCK_ID,
    title="Номера ВАТС",
    group_id=ITOOLABS_GROUP_ID,
    group="iTooLabs",
    group_order=28,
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
    toolbar_controls=(
        ToolbarControlSpec(
            id="missing_in_rtu_only",
            kind="checkbox_toggle",
            label="Нет в РТУ",
            tone="danger",
        ),
    ),
    toolbar_badges_loader=load_itoolabs_numbers_badges,
    extra_where_builder=build_itoolabs_numbers_where,
    row_highlights=(
        RowHighlightSpec(column="missing_in_rtu", equals=MISSING_IN_RTU_LABEL, tone="critical"),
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
    startup_hook=startup_refresh_itoolabs_numbers_missing_in_rtu,
)
