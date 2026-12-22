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
from blocks.rtu.equipment_collector import collect_rtu_equipment
from blocks.rtu.equipment_export import export_rtu_equipment_xlsx

_GATEWAYS_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(key="name", label="Название", type="text", width=220, min_width=150),
    ColumnSpec(key="description", label="Описание", type="text", width=240, min_width=140),
    ColumnSpec(key="src_enable", label="Инициирующее устройство", type="boolean", width=110, min_width=90),
    ColumnSpec(key="dst_enable", label="Терминирующее устройство", type="boolean", width=115, min_width=90),
    ColumnSpec(key="protocol", label="Протокол сигнализации", type="enum", width=130, min_width=100),
    ColumnSpec(key="src_address_list", label="ИНИЦ. список адресов", type="text", width=170, min_width=120, format="mono"),
    ColumnSpec(key="src_port", label="ИНИЦ. порт", type="integer", width=90, min_width=75),
    ColumnSpec(key="src_zone", label="ИНИЦ. зона", type="enum", width=95, min_width=80),
    ColumnSpec(key="src_capacity", label="ИНИЦ. емкость", type="integer", width=105, min_width=85),
    ColumnSpec(key="incoming_groups", label="Входящие группы", type="enum", width=180, min_width=120),
    ColumnSpec(key="dst_address_list", label="ТЕРМ. список адресов", type="text", width=170, min_width=120, format="mono"),
    ColumnSpec(key="dst_port", label="ТЕРМ. порт", type="integer", width=90, min_width=75),
    ColumnSpec(key="dst_zone", label="ТЕРМ. зона", type="enum", width=95, min_width=80),
    ColumnSpec(key="dst_capacity", label="ТЕРМ. емкость", type="integer", width=105, min_width=85),
)

_REG_TRUNKS_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(key="name", label="Название", type="text", width=210, min_width=150),
    ColumnSpec(key="description", label="Описание", type="text", width=200, min_width=130),
    ColumnSpec(
        key="endpoint_number",
        label="Номер оконечного оборудования",
        type="text",
        width=145,
        min_width=115,
        format="mono_bold",
    ),
    ColumnSpec(key="src_enable", label="Инициирующее устройство", type="boolean", width=110, min_width=90),
    ColumnSpec(key="dst_enable", label="Терминирующее устройство", type="boolean", width=115, min_width=90),
    ColumnSpec(key="reg_zone", label="Зона", type="enum", width=90, min_width=75),
    ColumnSpec(key="incoming_groups", label="Входящие группы", type="enum", width=190, min_width=130),
    ColumnSpec(key="dst_capacity", label="ТЕРМ. емкость", type="integer", width=105, min_width=85),
    ColumnSpec(key="reg_login", label="Регистрационное имя", type="text", width=140, min_width=110, format="mono"),
    ColumnSpec(key="reg_password", label="Регистрационный пароль", type="text", width=155, min_width=115, format="mono"),
    ColumnSpec(
        key="reg_address_list",
        label="Список разрешенных адресов для регистрации",
        type="text",
        width=250,
        min_width=160,
        format="mono",
    ),
)

_NOREG_TRUNKS_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(key="name", label="Название", type="text", width=210, min_width=150),
    ColumnSpec(key="description", label="Описание", type="text", width=200, min_width=130),
    ColumnSpec(
        key="endpoint_number",
        label="Номер оконечного оборудования",
        type="text",
        width=145,
        min_width=115,
        format="mono_bold",
    ),
    ColumnSpec(key="src_enable", label="Инициирующее устройство", type="boolean", width=110, min_width=90),
    ColumnSpec(key="dst_enable", label="Терминирующее устройство", type="boolean", width=115, min_width=90),
    ColumnSpec(key="src_address_list", label="ИНИЦ. список адресов", type="text", width=175, min_width=120, format="mono"),
    ColumnSpec(key="src_port", label="ИНИЦ. порт", type="integer", width=90, min_width=75),
    ColumnSpec(key="src_zone", label="ИНИЦ. зона", type="enum", width=95, min_width=80),
    ColumnSpec(key="src_capacity", label="ИНИЦ. емкость", type="integer", width=105, min_width=85),
    ColumnSpec(key="incoming_groups", label="Входящие группы", type="enum", width=190, min_width=130),
    ColumnSpec(key="dst_address_list", label="ТЕРМ. список адресов", type="text", width=175, min_width=120, format="mono"),
    ColumnSpec(key="dst_port", label="ТЕРМ. порт", type="integer", width=90, min_width=75),
    ColumnSpec(key="dst_zone", label="ТЕРМ. зона", type="enum", width=95, min_width=80),
    ColumnSpec(key="dst_capacity", label="ТЕРМ. емкость", type="integer", width=105, min_width=85),
)

_INCOMING_GROUPS_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(key="id", label="ID", type="integer", width=80, min_width=65),
    ColumnSpec(key="name", label="Название", type="text", width=260, min_width=160),
    ColumnSpec(key="description", label="Описание", type="text", width=260, min_width=150),
)

_DISABLED_EQUIPMENT_HIGHLIGHTS: tuple[RowHighlightSpec, ...] = (
    RowHighlightSpec(
        column="enabled",
        equals="false",
        tone="muted",
    ),
)

RTU_EQUIPMENT_VIEWS: tuple[BlockViewSpec, ...] = (
    BlockViewSpec(
        id="gateways",
        label="Шлюзы",
        table_name="v_equipment_gateways",
        columns=_GATEWAYS_COLUMNS,
        pk_column="id",
        default_sort_column="name",
        default_sort_dir="asc",
        default=False,
        description="Шлюзы софтсвитча РТУ МТТ 2.2",
        row_highlights=_DISABLED_EQUIPMENT_HIGHLIGHTS,
        global_search_columns=("src_address_list", "dst_address_list"),
        global_search_placeholder="Поиск: IP-адрес...",
    ),
    BlockViewSpec(
        id="reg_trunks",
        label="Транки с регистрацией",
        table_name="v_equipment_reg_trunks",
        columns=_REG_TRUNKS_COLUMNS,
        pk_column="id",
        default_sort_column="name",
        default_sort_dir="asc",
        default=True,
        description="Оконечное оборудование с регистрацией",
        row_highlights=_DISABLED_EQUIPMENT_HIGHLIGHTS,
        global_search_columns=("endpoint_number", "reg_login", "reg_address_list"),
        global_search_placeholder="Поиск: номер, логин, IP...",
    ),
    BlockViewSpec(
        id="noreg_trunks",
        label="Транки без регистрации",
        table_name="v_equipment_noreg_trunks",
        columns=_NOREG_TRUNKS_COLUMNS,
        pk_column="id",
        default_sort_column="name",
        default_sort_dir="asc",
        default=False,
        description="Оконечное оборудование без регистрации (по IP-адресам)",
        row_highlights=_DISABLED_EQUIPMENT_HIGHLIGHTS,
        global_search_columns=("endpoint_number", "src_address_list", "dst_address_list"),
        global_search_placeholder="Поиск: номер, IP-адрес...",
    ),
    BlockViewSpec(
        id="incoming_groups",
        label="Входящие группы",
        table_name="incoming_groups",
        columns=_INCOMING_GROUPS_COLUMNS,
        pk_column="id",
        default_sort_column="id",
        default_sort_dir="asc",
        default=False,
        description="Справочник входящих групп оборудования РТУ МТТ 2.2",
        row_highlights=(),
        global_search_columns=("id", "name"),
        global_search_placeholder="Поиск: ID, группа...",
    ),
)

RTU_EQUIPMENT_BLOCK = BlockDefinition(
    id="rtu_equipment",
    title="Оборудование",
    group_id="rtu",
    group="Софтсвитч РТУ",
    group_order=20,
    icon="server",
    order=10,
    description="Шлюзы, оконечное оборудование (с регистрацией и без регистрации) и входящие группы Satel RTU MTT 2.2 (только чтение)",
    schema_name="block_rtu",
    table_name="v_equipment_reg_trunks",
    pk_column="id",
    default_sort_column="name",
    default_sort_dir="asc",
    page_size=100,
    columns=_REG_TRUNKS_COLUMNS,
    row_highlights=_DISABLED_EQUIPMENT_HIGHLIGHTS,
    views=RTU_EQUIPMENT_VIEWS,
    actions=(
        ActionSpec(
            id="sync_now",
            label="Обновить сейчас",
            description="Загрузить актуальные данные оборудования и входящих групп из РТУ МТТ 2.2 (строго read-only)",
        ),
    ),
    collector=CollectorSpec(
        handler=collect_rtu_equipment,
        interval_seconds=3600.0,
        run_on_start=True,
        align_to_minute=True,
    ),
    migrations_dir=Path(__file__).resolve().parent / "migrations",
    migrations_scope="block:block_rtu",
    global_search_enabled=True,
    export_xlsx_enabled=True,
    custom_xlsx_exporter=export_rtu_equipment_xlsx,
)
