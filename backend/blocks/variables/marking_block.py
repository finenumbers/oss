from __future__ import annotations

from pathlib import Path

from app.core.block_contract import (
    ActionSpec,
    BlockDefinition,
    ColumnSpec,
    RowHighlightSpec,
)
from blocks.variables.marking_service import (
    handle_sync_marking_action,
    import_marking_xlsx,
    startup_sync_marking,
)

VARIABLES_MARKING_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        key="client",
        label="Клиент",
        type="text",
        width=210,
        min_width=140,
    ),
    ColumnSpec(
        key="supplier",
        label="Поставщик",
        type="text",
        width=155,
        min_width=110,
        export_xlsx=False,
    ),
    ColumnSpec(
        key="phone_number",
        label="Номер",
        type="text",
        width=135,
        min_width=110,
        format="mono_bold",
    ),
    ColumnSpec(
        key="marking_mts",
        label="Маркировка МТС",
        type="text",
        width=155,
        min_width=115,
        import_xlsx_editable=True,
    ),
    ColumnSpec(
        key="marking_megafon",
        label="Маркировка Мегафон",
        type="text",
        width=165,
        min_width=120,
        import_xlsx_editable=True,
    ),
    ColumnSpec(
        key="marking_beeline",
        label="Маркировка Билайн",
        type="text",
        width=160,
        min_width=120,
        import_xlsx_editable=True,
    ),
    ColumnSpec(
        key="marking_t2",
        label="Маркировка Т2",
        type="text",
        width=145,
        min_width=110,
        import_xlsx_editable=True,
    ),
    ColumnSpec(
        key="mav_mts",
        label="МАВ МТС",
        type="text",
        width=130,
        min_width=100,
        import_xlsx_editable=True,
    ),
    ColumnSpec(
        key="mav_megafon",
        label="МАВ Мегафон",
        type="text",
        width=140,
        min_width=105,
        import_xlsx_editable=True,
    ),
    ColumnSpec(
        key="mav_beeline",
        label="МАВ Билайн",
        type="text",
        width=135,
        min_width=105,
        import_xlsx_editable=True,
    ),
    ColumnSpec(
        key="mav_t2",
        label="МАВ Т2",
        type="text",
        width=120,
        min_width=95,
        import_xlsx_editable=True,
    ),
)

VARIABLES_MARKING_BLOCK = BlockDefinition(
    id="variables_marking",
    title="Маркировка",
    group_id="variables",
    group="Переменные",
    group_order=40,
    icon="tag",
    order=10,
    description=(
        "Маркировка и МАВ по номерам оконечного оборудования РТУ (включая отключённое). "
        "Номера и клиенты синхронизируются из РТУ, Поставщик — из «Управление → Описание»; "
        "остальные поля загружаются через импорт XLSX."
    ),
    schema_name="block_variables",
    table_name="marking",
    pk_column="phone_number",
    default_sort_column="phone_number",
    default_sort_dir="asc",
    page_size=100,
    columns=VARIABLES_MARKING_COLUMNS,
    row_highlights=(
        RowHighlightSpec(
            column="missing_mintsifry",
            equals="true",
            tone="critical",
        ),
        RowHighlightSpec(
            column="enabled",
            equals="false",
            tone="dark",
        ),
    ),
    actions=(
        ActionSpec(
            id="sync_from_rtu",
            label="Синхронизировать с РТУ",
            description="Актуализировать список номеров и клиентов из оконечного оборудования РТУ (ручные поля сохраняются)",
        ),
    ),
    action_handlers={
        "sync_from_rtu": handle_sync_marking_action,
    },
    migrations_dir=Path(__file__).resolve().parent / "migrations",
    migrations_scope="block:block_variables",
    global_search_enabled=True,
    global_search_columns=("phone_number",),
    global_search_placeholder="Поиск: номер...",
    export_xlsx_enabled=True,
    import_xlsx_enabled=True,
    import_xlsx_modes=(
        ("merge", "Обновить данные существующих номеров РТУ по столбцу «Номер»"),
    ),
    import_xlsx_hint=(
        "При импорте обновляются только столбцы Маркировка (МТС/Мегафон/Билайн/Т2) и МАВ (МТС/Мегафон/Билайн/Т2) "
        "(в экспортируемом XLSX их заголовки выделены цветом) для номеров, присутствующих в РТУ. "
        "Столбцы «Номер» и «Клиент» синхронизируются с РТУ, «Поставщик» загружается из раздела «Управление → Описание»."
    ),
    import_xlsx_handler=import_marking_xlsx,
    startup_hook=startup_sync_marking,
)
