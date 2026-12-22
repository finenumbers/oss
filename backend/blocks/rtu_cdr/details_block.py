from __future__ import annotations

from pathlib import Path

from app.core.block_contract import (
    ActionSpec,
    BlockDefinition,
    CollectorSpec,
    ColumnSpec,
    RowHighlightSpec,
)
from blocks.rtu.calls_collector import CALL_CATEGORY_PHANTOM
from blocks.rtu_cdr.calltrace_service import (
    collect_rtu_cdr_calltraces,
    resolve_rtu_cdr_details_columns,
)
from blocks.rtu_cdr.details_service import (
    RTU_CDR_DETAILS_BLOCK_ID,
    handle_recalculate_details_action,
    startup_backfill_rtu_cdr_details,
)
from blocks.rtu_cdr.ftp_config import RTU_CDR_GROUP_ID
from blocks.rtu_cdr.month_scope import (
    RTU_CDR_MONTH_CONTROL,
    VIEW_KEY_DETAILS,
    make_month_options_loader,
    make_naive_utc_month_scope_builder,
    make_rtu_scoped_total_count_loader,
)

RTU_CDR_DETAILS_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        key="call_date",
        label="Дата",
        type="date",
        width=95,
        min_width=85,
        format="mono",
    ),
    ColumnSpec(
        key="call_time",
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
        key="call_type",
        label="Тип",
        type="enum",
        width=110,
        min_width=85,
    ),
    ColumnSpec(
        key="call_status",
        label="Статус",
        type="enum",
        width=115,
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
        key="direction",
        label="Направление",
        type="enum",
        width=130,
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
        key="bill_minutes",
        label="Минуты",
        type="integer",
        width=80,
        min_width=70,
        align="right",
    ),
    ColumnSpec(
        key="cost",
        label="Стоимость",
        type="number",
        width=95,
        min_width=80,
        align="right",
        format="decimal_2",
    ),
    ColumnSpec(
        key="src_device",
        label="Инициирующее устройство",
        type="text",
        width=205,
        min_width=140,
    ),
    ColumnSpec(
        key="dst_device",
        label="Терминирующее устройство",
        type="text",
        width=210,
        min_width=140,
    ),
    ColumnSpec(
        key="dialpeer",
        label="Объект набора",
        type="text",
        width=190,
        min_width=130,
    ),
    ColumnSpec(
        key="disconnect_code",
        label="Код завершения",
        type="text",
        width=225,
        min_width=140,
    ),
    ColumnSpec(
        key="calltrace_in",
        label="Calltrace In",
        type="text",
        width=115,
        min_width=95,
        format="mono",
    ),
    ColumnSpec(
        key="calltrace_out",
        label="Calltrace Out",
        type="text",
        width=115,
        min_width=95,
        format="mono",
    ),
)

RTU_CDR_DETAILS_HIGHLIGHTS: tuple[RowHighlightSpec, ...] = (
    RowHighlightSpec(column="category", equals=CALL_CATEGORY_PHANTOM, tone="success"),
    RowHighlightSpec(column="last_cdr", equals="false", tone="muted"),
    RowHighlightSpec(column="disconnect_code_success", equals="false", tone="warning"),
)

RTU_CDR_DETAILS_BLOCK = BlockDefinition(
    id=RTU_CDR_DETAILS_BLOCK_ID,
    title="Детализация",
    group_id=RTU_CDR_GROUP_ID,
    group="Трафик РТУ",
    group_order=22,
    icon="table",
    order=10,
    description=(
        "Детализация звонков Satel RTU MTT 2.2 за выбранный UTC-месяц "
        "(определение сторон по Описанию РТУ, категория, тип и статус, "
        "направление и стоимость для исходящих, биллинговые минуты с защитным интервалом 3 сек, "
        "ссылки на карточки VoIPmonitor Calltrace In / Out)."
    ),
    schema_name="block_rtu_cdr",
    table_name="cdr_details",
    pk_column="id",
    default_sort_column="call_time",
    default_sort_dir="desc",
    sort_column_overrides={"call_time": "cdr_date"},
    page_size=100,
    columns=RTU_CDR_DETAILS_COLUMNS,
    toolbar_controls=(RTU_CDR_MONTH_CONTROL,),
    scope_where_builder=make_naive_utc_month_scope_builder("cdr_date"),
    scoped_total_count_loader=make_rtu_scoped_total_count_loader(VIEW_KEY_DETAILS),
    toolbar_options_loader=make_month_options_loader(VIEW_KEY_DETAILS),
    row_highlights=RTU_CDR_DETAILS_HIGHLIGHTS,
    actions=(
        ActionSpec(
            id="recalculate",
            label="Пересчитать",
            description=(
                "Пересчитать детализацию из сырых CDR, актуальных описаний оборудования РТУ, "
                "Тарификации и дообогатить незаполненные ссылки VoIPmonitor Calltrace"
            ),
            run_in_worker=True,
        ),
    ),
    action_handlers={
        "recalculate": handle_recalculate_details_action,
    },
    collector=CollectorSpec(
        handler=collect_rtu_cdr_calltraces,
        interval_seconds=120.0,
        run_on_start=True,
    ),
    startup_hook=startup_backfill_rtu_cdr_details,
    dynamic_columns_resolver=resolve_rtu_cdr_details_columns,
    migrations_dir=Path(__file__).resolve().parent / "migrations",
    migrations_scope="block:block_rtu_cdr",
    global_search_enabled=True,
    global_search_columns=("a_number", "b_number", "redirect_number"),
    global_search_placeholder="Поиск: А/Б-номер, переадресация...",
    export_xlsx_enabled=True,
    use_cached_total_count=False,
)
