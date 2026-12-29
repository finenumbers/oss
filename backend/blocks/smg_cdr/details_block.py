from __future__ import annotations

from pathlib import Path

import asyncpg

from app.core.block_contract import (
    ActionSpec,
    BlockDefinition,
    ColumnSpec,
    RowHighlightSpec,
)
from blocks.smg_cdr.config import SMG_CDR_DETAILS_BLOCK_ID, SMG_CDR_GROUP_ID
from blocks.smg_cdr.details_service import (
    handle_recalculate_smg_details_action,
    handle_refresh_smg_antifraud_action,
    startup_backfill_smg_cdr_details,
)
from blocks.smg_cdr.scope import (
    SMG_CDR_MONTH_CONTROL,
    SMG_CDR_NODE_CONTROL,
    VIEW_KEY_DETAILS,
    make_smg_raw_scope_builder,
    make_smg_scoped_total_count_loader,
    make_smg_toolbar_options_loader,
)
from blocks.smg_syslog.config import load_active_antifraud_delay_roles

AF_DELAY_COLUMN_ROLE_MAP: dict[str, str] = {
    "af_delay_dev": "dev",
    "af_delay_prod": "prod",
    "af_delay_parking": "parking",
}


async def resolve_smg_cdr_details_columns(
    pool: asyncpg.Pool,
    block: BlockDefinition,
    _view_id: str | None,
) -> tuple[ColumnSpec, ...] | None:
    """Show only AntiFraud delay columns (`Dev AF`, `Prod AF`, `Parking`) assigned to at least one RADIUS server."""
    active_roles = await load_active_antifraud_delay_roles(pool)
    return tuple(
        col
        for col in block.columns
        if col.key not in AF_DELAY_COLUMN_ROLE_MAP
        or AF_DELAY_COLUMN_ROLE_MAP[col.key] in active_roles
    )

SMG_CDR_DETAILS_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        key="call_date",
        label="Дата",
        type="date",
        width=95,
        min_width=85,
        format="mono",
    ),
    ColumnSpec(
        key="call_hms",
        label="Время",
        type="text",
        width=82,
        min_width=75,
        format="mono",
    ),
    ColumnSpec(
        key="category",
        label="Категория",
        type="enum",
        width=110,
        min_width=90,
    ),
    ColumnSpec(
        key="call_status",
        label="Статус",
        type="enum",
        width=110,
        min_width=85,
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
        label="Сторона А",
        type="text",
        width=195,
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
        width=195,
        min_width=130,
    ),
    ColumnSpec(
        key="redirect_number",
        label="Переадресация",
        type="text",
        width=130,
        min_width=105,
        format="mono",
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
        key="wait_sec",
        label="Ожидание (с)",
        type="integer",
        width=105,
        min_width=85,
        align="right",
    ),
    ColumnSpec(
        key="in_trunk",
        label="Вх. транк",
        type="enum",
        width=205,
        min_width=135,
    ),
    ColumnSpec(
        key="out_trunk",
        label="Исх. транк",
        type="enum",
        width=205,
        min_width=135,
    ),
    ColumnSpec(
        key="release_code",
        label="Код завершения",
        type="text",
        width=215,
        min_width=140,
    ),
    ColumnSpec(
        key="release_side",
        label="Инициатор отбоя",
        type="enum",
        width=135,
        min_width=105,
    ),
    ColumnSpec(
        key="antifraud_status",
        label="Антифрод",
        type="enum",
        width=118,
        min_width=95,
        align="center",
        cell_action="open_smg_antifraud",
    ),
    ColumnSpec(
        key="antifraud_attempt_status",
        label="Статус АнтиФрод",
        type="enum",
        width=132,
        min_width=105,
    ),
    ColumnSpec(
        key="af_delay_dev",
        label="Dev AF",
        type="text",
        width=76,
        min_width=64,
        align="right",
        format="mono",
    ),
    ColumnSpec(
        key="af_delay_prod",
        label="Prod AF",
        type="text",
        width=76,
        min_width=64,
        align="right",
        format="mono",
    ),
    ColumnSpec(
        key="af_delay_parking",
        label="Parking",
        type="text",
        width=76,
        min_width=64,
        align="right",
        format="mono",
    ),
)

assert len(SMG_CDR_DETAILS_COLUMNS) == 20

SMG_CDR_DETAILS_HIGHLIGHTS: tuple[RowHighlightSpec, ...] = (
    RowHighlightSpec(column="release_success", equals="false", tone="warning"),
)

SMG_CDR_DETAILS_BLOCK = BlockDefinition(
    id=SMG_CDR_DETAILS_BLOCK_ID,
    title="Детализация",
    group_id=SMG_CDR_GROUP_ID,
    group="Трафик SMG",
    group_order=23,
    icon="table",
    order=10,
    description=(
        "Детализация звонков цифровых транковых шлюзов Eltex SMG-1016M (ECSS-10) "
        "индивидуально по выбранному узлу связи и месяцу строго в неизменённом локальном времени шлюза "
        "(определение сторон по Описанию РТУ, категория относительно транка *_RTU, статус, "
        "ожидание ответа, транки, причина и инициатор отбоя)."
    ),
    schema_name="block_smg_cdr",
    table_name="cdr_details",
    pk_column="id",
    default_sort_column="call_hms",
    default_sort_dir="desc",
    sort_column_overrides={"call_hms": "call_time"},
    page_size=100,
    columns=SMG_CDR_DETAILS_COLUMNS,
    toolbar_controls=(SMG_CDR_MONTH_CONTROL, SMG_CDR_NODE_CONTROL),
    scope_where_builder=make_smg_raw_scope_builder(
        time_column="call_time",
        marker_column="source_marker",
        view_key=VIEW_KEY_DETAILS,
    ),
    scoped_total_count_loader=make_smg_scoped_total_count_loader(VIEW_KEY_DETAILS),
    toolbar_options_loader=make_smg_toolbar_options_loader(VIEW_KEY_DETAILS),
    row_highlights=SMG_CDR_DETAILS_HIGHLIGHTS,
    actions=(
        ActionSpec(
            id="recalculate",
            label="Пересчитать",
            description=(
                "Пересчитать детализацию звонков SMG из сырых CDR и актуальных описаний оборудования РТУ "
                "для выбранного месяца и узла связи"
            ),
            run_in_worker=True,
        ),
    ),
    action_handlers={
        "recalculate": handle_recalculate_smg_details_action,
    },
    internal_action_handlers={
        "refresh_antifraud": handle_refresh_smg_antifraud_action,
    },
    startup_hook=startup_backfill_smg_cdr_details,
    dynamic_columns_resolver=resolve_smg_cdr_details_columns,
    migrations_dir=Path(__file__).resolve().parent / "migrations",
    migrations_scope="block:block_smg_cdr",
    global_search_enabled=True,
    global_search_columns=("a_number", "b_number", "redirect_number"),
    global_search_placeholder="Поиск: А/Б-номер, переадресация...",
    export_xlsx_enabled=True,
    use_cached_total_count=False,
)
