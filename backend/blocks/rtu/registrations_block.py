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
from blocks.rtu.registrations_collector import (
    STATE_UNREGISTERED,
    collect_rtu_registrations,
)


def build_rtu_registrations_where(
    custom_filters: dict[str, Any],
    add_param: AddParamFn,
) -> list[str]:
    """Translate the toolbar checkbox 'Без регистрации' into a SQL filter predicate."""
    raw = custom_filters.get("unregistered_only")
    if raw is None:
        return []
    if str(raw).strip().lower() in ("1", "true", "yes", "on"):
        p = add_param(STATE_UNREGISTERED)
        return [f'"state" = {p}']
    return []


async def load_rtu_registrations_badges(
    pool: asyncpg.Pool,
    block: BlockDefinition,
) -> dict[str, int]:
    """Return live count badge for unregistered equipment in the toolbar."""
    async with pool.acquire() as conn:
        unregistered_count = await conn.fetchval(
            f'SELECT COUNT(*) FROM {block.qualified_table} WHERE "state" = $1',
            STATE_UNREGISTERED,
        )
    return {"unregistered_only": int(unregistered_count or 0)}


RTU_REGISTRATIONS_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        key="phone_number",
        label="Номер",
        type="text",
        width=130,
        min_width=105,
        format="mono_bold",
    ),
    ColumnSpec(
        key="capacity",
        label="Канальность",
        type="integer",
        width=105,
        min_width=90,
    ),
    ColumnSpec(
        key="description",
        label="Описание",
        type="text",
        width=220,
        min_width=140,
    ),
    ColumnSpec(
        key="state",
        label="Состояние",
        type="enum",
        width=145,
        min_width=115,
    ),
    ColumnSpec(
        key="ip_address",
        label="IP-адрес",
        type="text",
        width=175,
        min_width=140,
        format="mono",
    ),
    ColumnSpec(
        key="user_agent",
        label="Агент пользователя",
        type="text",
        width=250,
        min_width=160,
    ),
    ColumnSpec(
        key="country",
        label="Страна",
        type="text",
        width=175,
        min_width=130,
    ),
    ColumnSpec(
        key="city",
        label="Город",
        type="text",
        width=155,
        min_width=120,
    ),
    ColumnSpec(
        key="telecom_operator",
        label="Оператор связи",
        type="text",
        width=240,
        min_width=160,
    ),
)

RTU_REGISTRATIONS_BLOCK = BlockDefinition(
    id="rtu_registrations",
    title="Регистрации",
    group_id="rtu",
    group="Софтсвитч РТУ",
    group_order=20,
    icon="signal",
    order=20,
    description=(
        "Статус регистрации всех транков с регистрацией Satel RTU MTT 2.2 (только чтение, "
        "1 строка на оборудование, Зарегистрирован / Не зарегистрирован) с геолокацией ГРЧЦ"
    ),
    schema_name="block_rtu",
    table_name="registrations",
    pk_column="row_key",
    default_sort_column="phone_number",
    default_sort_dir="asc",
    page_size=100,
    columns=RTU_REGISTRATIONS_COLUMNS,
    toolbar_controls=(
        ToolbarControlSpec(
            id="unregistered_only",
            kind="checkbox_toggle",
            label="Без регистрации",
            tone="danger",
        ),
    ),
    toolbar_badges_loader=load_rtu_registrations_badges,
    extra_where_builder=build_rtu_registrations_where,
    row_highlights=(
        RowHighlightSpec(
            column="enabled",
            equals="false",
            tone="muted",
        ),
        RowHighlightSpec(
            column="state",
            equals=STATE_UNREGISTERED,
            tone="danger",
        ),
    ),
    actions=(
        ActionSpec(
            id="sync_now",
            label="Обновить сейчас",
            description="Загрузить актуальные регистрации из РТУ МТТ 2.2 (строго read-only)",
        ),
    ),
    collector=CollectorSpec(
        handler=collect_rtu_registrations,
        interval_seconds=60.0,
        run_on_start=True,
        align_to_minute=True,
    ),
    migrations_dir=Path(__file__).resolve().parent / "migrations",
    migrations_scope="block:block_rtu",
    global_search_enabled=True,
    global_search_columns=("phone_number", "ip_address"),
    global_search_placeholder="Поиск: номер, IP-адрес...",
    export_xlsx_enabled=True,
)
