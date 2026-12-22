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
from blocks.smg_cdr.config import SMG_CDR_GROUP_ID, SMG_CDR_RAW_BLOCK_ID
from blocks.smg_cdr.ingest import collect_pending_smg_cdr_files, startup_sync_smg_cdr
from blocks.smg_cdr.schema import SMG_CDR_CANONICAL_COLUMNS
from blocks.smg_cdr.scope import (
    SMG_CDR_MONTH_CONTROL,
    SMG_CDR_NODE_CONTROL,
    VIEW_KEY_FILES,
    VIEW_KEY_RAW,
    make_smg_files_scope_builder,
    make_smg_raw_scope_builder,
    make_smg_scoped_total_count_loader,
    make_smg_toolbar_options_loader,
)

_RAW_LEADING_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        key="node_name",
        label="Узел связи",
        type="enum",
        width=165,
        min_width=120,
    ),
    ColumnSpec(
        key="source_address",
        label="Адрес SMG",
        type="text",
        width=135,
        min_width=105,
        format="mono",
    ),
    ColumnSpec(
        key="source_timezone",
        label="Часовой пояс",
        type="enum",
        width=145,
        min_width=110,
        format="mono",
    ),
)

_RAW_TRAILING_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        key="source_file",
        label="Файл",
        type="text",
        width=210,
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

SMG_CDR_RAW_COLUMNS: tuple[ColumnSpec, ...] = (
    _RAW_LEADING_COLUMNS + SMG_CDR_CANONICAL_COLUMNS + _RAW_TRAILING_COLUMNS
)

SMG_CDR_RAW_HIGHLIGHTS: tuple[RowHighlightSpec, ...] = (
    RowHighlightSpec(column="release_success", equals="false", tone="warning"),
)

SMG_CDR_FILES_COLUMNS: tuple[ColumnSpec, ...] = (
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
        width=250,
        min_width=160,
        format="mono_bold",
    ),
    ColumnSpec(
        key="node_name",
        label="Узел связи",
        type="enum",
        width=160,
        min_width=115,
    ),
    ColumnSpec(
        key="source_marker",
        label="Отличительный признак",
        type="text",
        width=170,
        min_width=120,
        format="mono",
    ),
    ColumnSpec(
        key="source_address",
        label="Адрес SMG",
        type="text",
        width=135,
        min_width=105,
        format="mono",
    ),
    ColumnSpec(
        key="source_timezone",
        label="Часовой пояс",
        type="enum",
        width=140,
        min_width=110,
        format="mono",
    ),
    ColumnSpec(
        key="status",
        label="Статус",
        type="enum",
        width=125,
        min_width=100,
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
        key="file_header_line",
        label="Служебная шапка",
        type="text",
        width=260,
        min_width=150,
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
        width=300,
        min_width=160,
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

SMG_CDR_RAW_BLOCK = BlockDefinition(
    id=SMG_CDR_RAW_BLOCK_ID,
    title="Сырые данные",
    group_id=SMG_CDR_GROUP_ID,
    group="Трафик SMG",
    group_order=23,
    icon="database",
    order=20,
    description=(
        "Типизированные и помесячно партиционированные CDR-записи звонков цифровых транковых шлюзов "
        "Eltex SMG-1016M (ECSS-10, 52 канонических поля), принятые по FTP (порт 2233, PASV). "
        "Отображаются индивидуально по выбранному узлу связи и месяцу строго в неизменённом локальном времени шлюза."
    ),
    schema_name="block_smg_cdr",
    table_name="raw_cdrs_view",
    pk_column="id",
    default_sort_column="setup_time",
    default_sort_dir="desc",
    sort_column_overrides={"setup_time": "call_time"},
    page_size=100,
    columns=SMG_CDR_RAW_COLUMNS,
    toolbar_controls=(SMG_CDR_MONTH_CONTROL, SMG_CDR_NODE_CONTROL),
    scope_where_builder=make_smg_raw_scope_builder(),
    scoped_total_count_loader=make_smg_scoped_total_count_loader(VIEW_KEY_RAW),
    toolbar_options_loader=make_smg_toolbar_options_loader(VIEW_KEY_RAW),
    row_highlights=SMG_CDR_RAW_HIGHLIGHTS,
    views=(
        BlockViewSpec(
            id=VIEW_KEY_RAW,
            label="Сырые данные (CDR)",
            table_name="raw_cdrs_view",
            columns=SMG_CDR_RAW_COLUMNS,
            pk_column="id",
            default_sort_column="setup_time",
            default_sort_dir="desc",
            default=True,
            description=(
                "Все 52 канонических поля CDR Eltex SMG-1016M по выбранному узлу связи и месяцу "
                "(время строго в неизменённом локальном поясе шлюза, помесячное партиционирование)"
            ),
            row_highlights=SMG_CDR_RAW_HIGHLIGHTS,
            scope_where_builder=make_smg_raw_scope_builder(),
            scoped_total_count_loader=make_smg_scoped_total_count_loader(VIEW_KEY_RAW),
            toolbar_options_loader=make_smg_toolbar_options_loader(VIEW_KEY_RAW),
            global_search_columns=(
                "incoming_cgpn",
                "outgoing_cgpn",
                "incoming_cdpn",
                "outgoing_cdpn",
                "incoming_redirecting_number",
                "outgoing_redirecting_number",
                "incoming_ip_address",
                "outgoing_ip_address",
                "source_address",
            ),
            global_search_placeholder="Поиск: номера, IP-адреса...",
        ),
        BlockViewSpec(
            id=VIEW_KEY_FILES,
            label="Журнал FTP-файлов",
            table_name="ingested_files_view",
            columns=SMG_CDR_FILES_COLUMNS,
            pk_column="id",
            default_sort_column="received_at",
            default_sort_dir="desc",
            description=(
                "Журнал файлов SMG-1016M, принятых по FTP "
                "(статус, узел связи, отличительный признак, заголовки, unknown_source)"
            ),
            row_highlights=(
                RowHighlightSpec(column="status", equals="error", tone="danger"),
                RowHighlightSpec(column="status", equals="unknown_source", tone="warning"),
                RowHighlightSpec(column="status", equals="duplicate", tone="warning"),
                RowHighlightSpec(column="status", equals="empty", tone="muted"),
            ),
            scope_where_builder=make_smg_files_scope_builder(),
            scoped_total_count_loader=make_smg_scoped_total_count_loader(VIEW_KEY_FILES),
            toolbar_options_loader=make_smg_toolbar_options_loader(VIEW_KEY_FILES),
            global_search_columns=("filename", "source_address", "remote_ip"),
            global_search_placeholder="Поиск: файл, IP-адрес...",
        ),
    ),
    actions=(
        ActionSpec(
            id="sync_now",
            label="Обработать очередь",
            description=(
                "Разобрать и загрузить в БД все ожидающие CDR-файлы SMG-1016M "
                "(включая ранее отложенные со статусом unknown_source)"
            ),
        ),
    ),
    collector=CollectorSpec(
        handler=collect_pending_smg_cdr_files,
        interval_seconds=300.0,
        run_on_start=True,
    ),
    startup_hook=startup_sync_smg_cdr,
    migrations_dir=Path(__file__).resolve().parent / "migrations",
    migrations_scope="block:block_smg_cdr",
    global_search_enabled=True,
    export_xlsx_enabled=True,
    use_cached_total_count=False,
)
