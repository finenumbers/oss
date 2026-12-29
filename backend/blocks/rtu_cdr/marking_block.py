from __future__ import annotations

from pathlib import Path

from app.core.block_contract import (
    ActionSpec,
    BlockDefinition,
    ColumnSpec,
    RowHighlightSpec,
)
from blocks.rtu_cdr.calltrace_service import resolve_rtu_cdr_details_columns
from blocks.rtu_cdr.details_service import (
    RTU_CDR_MARKING_BLOCK_ID,
    handle_recalculate_marking_action,
    startup_sync_rtu_cdr_marking,
)
from blocks.rtu_cdr.ftp_config import RTU_CDR_GROUP_ID
from blocks.rtu_cdr.marking_enrichment import MISSING_MINTSIFRY_LABEL
from blocks.rtu_cdr.month_scope import (
    RTU_CDR_MONTH_CONTROL,
    VIEW_KEY_MARKING,
    make_month_options_loader,
    make_naive_utc_month_scope_builder,
    make_rtu_scoped_total_count_loader,
)

RTU_CDR_MARKING_COLUMNS: tuple[ColumnSpec, ...] = (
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
        key="redirect_number",
        label="Переадресация",
        type="text",
        width=130,
        min_width=105,
        format="mono",
    ),
    ColumnSpec(
        key="oprs_network",
        label="Сеть",
        type="enum",
        width=120,
        min_width=95,
    ),
    ColumnSpec(
        key="b_operator",
        label="Оператор связи",
        type="text",
        width=230,
        min_width=150,
    ),
    ColumnSpec(
        key="marking_value",
        label="Маркировка",
        type="text",
        width=170,
        min_width=120,
    ),
    ColumnSpec(
        key="mav_value",
        label="МАВ",
        type="text",
        width=140,
        min_width=105,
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

RTU_CDR_MARKING_HIGHLIGHTS: tuple[RowHighlightSpec, ...] = (
    RowHighlightSpec(
        column="b_operator",
        equals=MISSING_MINTSIFRY_LABEL,
        tone="critical",
    ),
    RowHighlightSpec(column="oprs_network", equals="Билайн", tone="warning", case_insensitive=True),
    RowHighlightSpec(column="oprs_network", equals="МТС", tone="danger", case_insensitive=True),
    RowHighlightSpec(column="oprs_network", equals="Мегафон", tone="success", case_insensitive=True),
    RowHighlightSpec(column="oprs_network", equals="Т2", tone="neutral", case_insensitive=True),
    RowHighlightSpec(column="oprs_network", equals="T2", tone="neutral", case_insensitive=True),
)

RTU_CDR_MARKING_BLOCK = BlockDefinition(
    id=RTU_CDR_MARKING_BLOCK_ID,
    title="Маркировка",
    group_id=RTU_CDR_GROUP_ID,
    group="Трафик РТУ",
    group_order=22,
    icon="tag",
    order=15,
    description=(
        "Исходящие мобильные звонки Satel RTU (статус Успешный / Неуспешный) за выбранный UTC-месяц "
        "с определением оператора связи по Б-номеру (реестр МинЦифры), сети ОПРС по ИНН, "
        "а также Маркировки и МАВ по А-номеру и сети."
    ),
    schema_name="block_rtu_cdr",
    table_name="cdr_marking_view",
    pk_column="id",
    default_sort_column="call_time",
    default_sort_dir="desc",
    sort_column_overrides={"call_time": "cdr_date"},
    page_size=100,
    columns=RTU_CDR_MARKING_COLUMNS,
    toolbar_controls=(RTU_CDR_MONTH_CONTROL,),
    scope_where_builder=make_naive_utc_month_scope_builder("cdr_date"),
    scoped_total_count_loader=make_rtu_scoped_total_count_loader(VIEW_KEY_MARKING),
    toolbar_options_loader=make_month_options_loader(VIEW_KEY_MARKING),
    row_highlights=RTU_CDR_MARKING_HIGHLIGHTS,
    actions=(
        ActionSpec(
            id="recalculate",
            label="Пересчитать",
            description=(
                "Пересчитать звонки за выбранный месяц по актуальным данным РТУ, Тарификации, "
                "реестра МинЦифры, Сетей ОПРС, Маркировки и дообогатить ссылки VoIPmonitor Calltrace"
            ),
            confirm=(
                "Пересчитать выбранный месяц по актуальным данным РТУ, Тарификации, МинЦифры, "
                "Сетей ОПРС и Маркировки? Для закрытого прошлого месяца исторический снимок будет "
                "перезаписан, а незаполненные ссылки Calltrace будут проверены повторно."
            ),
            run_in_worker=True,
        ),
    ),
    action_handlers={
        "recalculate": handle_recalculate_marking_action,
    },
    startup_hook=startup_sync_rtu_cdr_marking,
    dynamic_columns_resolver=resolve_rtu_cdr_details_columns,
    migrations_dir=Path(__file__).resolve().parent / "migrations",
    migrations_scope="block:block_rtu_cdr",
    global_search_enabled=True,
    global_search_columns=("a_number", "b_number", "redirect_number", "a_party"),
    global_search_placeholder="Поиск: А/Б-номер, переадресация, Сторона А...",
    export_xlsx_enabled=True,
    use_cached_total_count=False,
)
