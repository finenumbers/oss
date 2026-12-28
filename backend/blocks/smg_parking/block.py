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
        key="packet_time_utc",
        label="Время (UTC)",
        type="datetime",
        width=155,
        min_width=140,
        format="mono",
        tz_aware=True,
    ),
    ColumnSpec(
        key="smg_node_name",
        label="Узел связи",
        type="enum",
        width=140,
        min_width=105,
    ),
    ColumnSpec(
        key="packet_type",
        label="Пакет",
        type="enum",
        width=135,
        min_width=115,
        align="center",
        format="mono",
        cell_action="open_smg_parking_packet",
    ),
    ColumnSpec(
        key="calling_station_id",
        label="А-номер",
        type="text",
        width=130,
        min_width=105,
        format="mono_bold",
    ),
    ColumnSpec(
        key="called_station_id",
        label="Б-номер",
        type="text",
        width=130,
        min_width=105,
        format="mono_bold",
    ),
    ColumnSpec(
        key="src_number_out",
        label="А-номер (исх.)",
        type="text",
        width=130,
        min_width=105,
        format="mono",
    ),
    ColumnSpec(
        key="dst_number_out",
        label="Б-номер (исх.)",
        type="text",
        width=130,
        min_width=105,
        format="mono",
    ),
    ColumnSpec(
        key="in_trunk",
        label="Вх. транк",
        type="enum",
        width=200,
        min_width=130,
    ),
    ColumnSpec(
        key="out_trunk",
        label="Исх. транк",
        type="enum",
        width=200,
        min_width=130,
    ),
    ColumnSpec(
        key="call_origin",
        label="Направление",
        type="enum",
        width=105,
        min_width=85,
    ),
    ColumnSpec(
        key="src_ip",
        label="IP шлюза",
        type="text",
        width=125,
        min_width=105,
        format="mono",
    ),
    ColumnSpec(
        key="h323_conf_id",
        label="Conf-ID",
        type="text",
        width=255,
        min_width=175,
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
        "RADIUS-пакеты АнтиФрод-сервера Parking (FreeRADIUS detail), читаемые строго в режиме чтения "
        "по SSH/SFTP (инкрементальная загрузка с новых пакетов раз в минуту, определение узла SMG)."
    ),
    schema_name="block_smg_parking",
    table_name="log_entries",
    pk_column="id",
    default_sort_column="packet_time_utc",
    default_sort_dir="desc",
    page_size=100,
    columns=SMG_PARKING_COLUMNS,
    actions=(
        ActionSpec(
            id="sync_now",
            label="Обновить сейчас",
            description="Прочитать новые RADIUS-пакеты лога сервера паркинга АнтиФрод по SSH (строго чтение)",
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
    global_search_columns=(
        "smg_node_name",
        "packet_type",
        "calling_station_id",
        "called_station_id",
        "src_number_out",
        "dst_number_out",
        "in_trunk",
        "out_trunk",
        "call_origin",
        "src_ip",
        "h323_conf_id",
    ),
    global_search_placeholder="Поиск: А/Б-номер, транк, узел, IP, Conf-ID...",
    export_xlsx_enabled=True,
    use_cached_total_count=False,
)
