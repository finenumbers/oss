from __future__ import annotations

from pathlib import Path

from app.core.block_contract import (
    ActionSpec,
    BlockDefinition,
    BlockViewSpec,
    CollectorSpec,
    ColumnSpec,
    RowHighlightSpec,
)
from blocks.rtu.calls_collector import CALL_CATEGORY_PHANTOM
from blocks.rtu_cdr.ftp_config import RTU_CDR_GROUP_ID
from blocks.rtu_cdr.ingest import collect_pending_rtu_cdr_files, startup_sync_rtu_cdr
from blocks.rtu_cdr.month_scope import (
    RTU_CDR_MONTH_CONTROL,
    VIEW_KEY_FILES,
    VIEW_KEY_RAW,
    make_aware_utc_month_scope_builder,
    make_month_options_loader,
    make_naive_utc_month_scope_builder,
    make_rtu_scoped_total_count_loader,
)
from blocks.rtu_cdr.schema import RTU_CDR_CANONICAL_COLUMNS

_RAW_TRAILING_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        key="source_file",
        label="Файл",
        type="text",
        width=200,
        min_width=130,
        format="mono",
    ),
    ColumnSpec(
        key="loaded_at",
        label="Загружено",
        type="datetime",
        width=155,
        min_width=140,
        format="mono",
    ),
)

RTU_CDR_RAW_COLUMNS: tuple[ColumnSpec, ...] = RTU_CDR_CANONICAL_COLUMNS + _RAW_TRAILING_COLUMNS

RTU_CDR_RAW_HIGHLIGHTS: tuple[RowHighlightSpec, ...] = (
    RowHighlightSpec(column="category", equals=CALL_CATEGORY_PHANTOM, tone="success"),
    RowHighlightSpec(column="last_cdr", equals="false", tone="muted"),
    RowHighlightSpec(column="disconnect_code_success", equals="false", tone="warning"),
)

RTU_CDR_FILES_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        key="received_at",
        label="Получен",
        type="datetime",
        width=155,
        min_width=140,
        format="mono",
    ),
    ColumnSpec(
        key="filename",
        label="Файл",
        type="text",
        width=260,
        min_width=160,
        format="mono_bold",
    ),
    ColumnSpec(
        key="status",
        label="Статус",
        type="enum",
        width=110,
        min_width=95,
    ),
    ColumnSpec(
        key="rows_total",
        label="Строк в файле",
        type="integer",
        width=115,
        min_width=90,
        align="right",
    ),
    ColumnSpec(
        key="rows_inserted",
        label="Загружено строк",
        type="integer",
        width=125,
        min_width=95,
        align="right",
    ),
    ColumnSpec(
        key="headers_count",
        label="Столбцов",
        type="integer",
        width=90,
        min_width=80,
        align="right",
    ),
    ColumnSpec(
        key="size_bytes",
        label="Размер (байт)",
        type="integer",
        width=115,
        min_width=95,
        align="right",
    ),
    ColumnSpec(
        key="detected_encoding",
        label="Кодировка",
        type="enum",
        width=95,
        min_width=80,
    ),
    ColumnSpec(
        key="detected_delimiter",
        label="Разделитель",
        type="enum",
        width=100,
        min_width=85,
        format="mono",
    ),
    ColumnSpec(
        key="remote_ip",
        label="IP отправителя",
        type="text",
        width=135,
        min_width=110,
        format="mono",
    ),
    ColumnSpec(
        key="headers_preview",
        label="Обнаруженные заголовки",
        type="text",
        width=360,
        min_width=180,
    ),
    ColumnSpec(
        key="error_message",
        label="Комментарий / Ошибка",
        type="text",
        width=260,
        min_width=140,
    ),
    ColumnSpec(
        key="processed_at",
        label="Обработан",
        type="datetime",
        width=155,
        min_width=140,
        format="mono",
    ),
)

RTU_CDR_RAW_BLOCK = BlockDefinition(
    id="rtu_cdr_raw",
    title="Сырые данные",
    group_id=RTU_CDR_GROUP_ID,
    group="Трафик РТУ",
    group_order=22,
    icon="database",
    order=20,
    description=(
        "Типизированные и помесячно партиционированные CDR-записи звонков Satel RTU MTT 2.2 "
        "(120 канонических полей РТУ, время строго в UTC без сдвига), принятые по FTP (порт 2233, PASV)."
    ),
    schema_name="block_rtu_cdr",
    table_name="raw_cdrs_view",
    pk_column="id",
    default_sort_column="cdr_date",
    default_sort_dir="desc",
    page_size=100,
    columns=RTU_CDR_RAW_COLUMNS,
    toolbar_controls=(RTU_CDR_MONTH_CONTROL,),
    scope_where_builder=make_naive_utc_month_scope_builder("cdr_date"),
    scoped_total_count_loader=make_rtu_scoped_total_count_loader(VIEW_KEY_RAW),
    toolbar_options_loader=make_month_options_loader(VIEW_KEY_RAW),
    row_highlights=RTU_CDR_RAW_HIGHLIGHTS,
    views=(
        BlockViewSpec(
            id="raw",
            label="Сырые данные (CDR)",
            table_name="raw_cdrs_view",
            columns=RTU_CDR_RAW_COLUMNS,
            pk_column="id",
            default_sort_column="cdr_date",
            default_sort_dir="desc",
            default=True,
            description="Все 120 канонических полей CDR РТУ 2.2 (время в UTC, помесячное партиционирование)",
            row_highlights=RTU_CDR_RAW_HIGHLIGHTS,
            scope_where_builder=make_naive_utc_month_scope_builder("cdr_date"),
            scoped_total_count_loader=make_rtu_scoped_total_count_loader(VIEW_KEY_RAW),
            toolbar_options_loader=make_month_options_loader(VIEW_KEY_RAW),
            global_search_columns=(
                "in_ani",
                "in_dnis",
                "out_ani",
                "out_dnis",
                "bill_ani",
                "bill_dnis",
                "in_orig_dnis",
                "out_orig_dnis",
                "ext_ani",
                "ext_dnis",
                "remote_src_sig_address",
                "remote_dst_sig_address",
                "remote_src_media_address",
                "remote_dst_media_address",
                "local_src_sig_address",
                "local_dst_sig_address",
                "src_gatekeeper_address",
                "ext_sig_address",
            ),
            global_search_placeholder="Поиск: номера, IP-адреса...",
        ),
        BlockViewSpec(
            id="files",
            label="Журнал FTP-файлов",
            table_name="ingested_files",
            columns=RTU_CDR_FILES_COLUMNS,
            pk_column="id",
            default_sort_column="received_at",
            default_sort_dir="desc",
            description="Журнал файлов, принятых по FTP (статус, число строк, обнаруженные заголовки)",
            row_highlights=(
                RowHighlightSpec(column="status", equals="error", tone="danger"),
                RowHighlightSpec(column="status", equals="duplicate", tone="warning"),
                RowHighlightSpec(column="status", equals="empty", tone="muted"),
                RowHighlightSpec(column="status", equals="probe", tone="muted"),
            ),
            scope_where_builder=make_aware_utc_month_scope_builder("received_at"),
            scoped_total_count_loader=make_rtu_scoped_total_count_loader(VIEW_KEY_FILES),
            toolbar_options_loader=make_month_options_loader(VIEW_KEY_FILES),
            global_search_columns=("filename", "remote_ip"),
            global_search_placeholder="Поиск: файл, IP-адрес...",
        ),
    ),
    actions=(
        ActionSpec(
            id="sync_now",
            label="Обработать очередь",
            description="Разобрать и загрузить в БД все ожидающие CDR-файлы, принятые по FTP",
        ),
    ),
    collector=CollectorSpec(
        handler=collect_pending_rtu_cdr_files,
        interval_seconds=300.0,
        run_on_start=True,
    ),
    startup_hook=startup_sync_rtu_cdr,
    migrations_dir=Path(__file__).resolve().parent / "migrations",
    migrations_scope="block:block_rtu_cdr",
    global_search_enabled=True,
    export_xlsx_enabled=True,
    use_cached_total_count=False,
)
