from __future__ import annotations

from pathlib import Path

from app.core.block_contract import (
    ActionSpec,
    BlockDefinition,
    CollectorSpec,
    ColumnSpec,
)
from blocks.smg_parking.collector import collect_smg_parking_logs
from blocks.smg_parking.config import SMG_CDR_GROUP_ID, SMG_PARKING_BLOCK_ID

SMG_PARKING_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        key="loaded_at",
        label="Загружено (UTC)",
        type="datetime",
        width=155,
        min_width=140,
        format="mono",
        tz_aware=True,
    ),
    ColumnSpec(
        key="line_no",
        label="Строка",
        type="integer",
        width=85,
        min_width=70,
        align="right",
        format="thousands",
    ),
    ColumnSpec(
        key="byte_offset",
        label="Смещение",
        type="integer",
        width=105,
        min_width=85,
        align="right",
        format="thousands",
    ),
    ColumnSpec(
        key="source_file",
        label="Файл",
        type="enum",
        width=210,
        min_width=130,
        format="mono",
    ),
    ColumnSpec(
        key="raw_line",
        label="Запись лога",
        type="text",
        width=None,
        min_width=460,
        format="mono",
    ),
)

SMG_PARKING_BLOCK = BlockDefinition(
    id=SMG_PARKING_BLOCK_ID,
    title="Паркинг",
    group_id=SMG_CDR_GROUP_ID,
    group="Трафик SMG",
    group_order=23,
    icon="file-text",
    order=25,
    description=(
        "Логи АнтиФрод-сервера Parking, читаемые строго в режиме чтения по SSH/SFTP "
        "(инкрементальная загрузка с текущего времени UTC раз в минуту)."
    ),
    schema_name="block_smg_parking",
    table_name="log_entries",
    pk_column="id",
    default_sort_column="loaded_at",
    default_sort_dir="desc",
    sort_column_overrides={"loaded_at": "id"},
    page_size=100,
    columns=SMG_PARKING_COLUMNS,
    actions=(
        ActionSpec(
            id="sync_now",
            label="Обновить сейчас",
            description="Прочитать новые строки лога сервера паркинга АнтиФрод по SSH (строго чтение)",
        ),
    ),
    collector=CollectorSpec(
        handler=collect_smg_parking_logs,
        interval_seconds=60.0,
        run_on_start=True,
        align_to_minute=True,
    ),
    migrations_dir=Path(__file__).resolve().parent / "migrations",
    migrations_scope="block:block_smg_parking",
    global_search_enabled=True,
    global_search_columns=("raw_line", "source_file"),
    global_search_placeholder="Поиск по строкам лога паркинга...",
    export_xlsx_enabled=True,
    use_cached_total_count=False,
)
