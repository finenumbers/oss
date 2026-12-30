from __future__ import annotations

from pathlib import Path

from app.core.block_contract import (
    ActionSpec,
    BlockDefinition,
    ColumnSpec,
    RowHighlightSpec,
)
from blocks.management.rtu_descriptions_service import (
    MANAGEMENT_DESCRIPTION_BLOCK_ID,
    handle_refresh_rtu_descriptions_action,
    import_rtu_descriptions_xlsx,
    startup_rebuild_rtu_descriptions,
)
from blocks.management.rtu_numbers_service import MISSING_MINTSIFRY_LABEL

MANAGEMENT_DESCRIPTION_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        key="category",
        label="Категория",
        type="text",
        width=155,
        min_width=110,
        import_xlsx_editable=True,
    ),
    ColumnSpec(
        key="supplier",
        label="Поставщик",
        type="text",
        width=165,
        min_width=115,
        import_xlsx_editable=True,
    ),
    ColumnSpec(
        key="source",
        label="Источник",
        type="enum",
        width=130,
        min_width=95,
    ),
    ColumnSpec(
        key="city",
        label="Город",
        type="text",
        width=180,
        min_width=130,
    ),
    ColumnSpec(
        key="region",
        label="Регион",
        type="text",
        width=210,
        min_width=140,
    ),
    ColumnSpec(
        key="abc",
        label="ABC",
        type="text",
        width=105,
        min_width=90,
        align="left",
        format="mono_bold",
    ),
    ColumnSpec(
        key="local_number",
        label="Номер",
        type="text",
        width=105,
        min_width=90,
        align="right",
        format="mono_bold",
    ),
    ColumnSpec(
        key="client",
        label="Клиент",
        type="text",
        width=200,
        min_width=135,
    ),
    ColumnSpec(
        key="channels",
        label="Канальность",
        type="integer",
        width=105,
        min_width=85,
        align="right",
    ),
    ColumnSpec(
        key="operator",
        label="Оператор связи",
        type="text",
        width=230,
        min_width=160,
    ),
    ColumnSpec(
        key="geography",
        label="География",
        type="text",
        width=230,
        min_width=160,
    ),
    ColumnSpec(
        key="equipment_name",
        label="Название",
        type="text",
        width=220,
        min_width=150,
    ),
    ColumnSpec(
        key="itoolabs",
        label="iTooLabs",
        type="enum",
        width=105,
        min_width=85,
        align="left",
    ),
)

assert len(MANAGEMENT_DESCRIPTION_COLUMNS) == 13

MANAGEMENT_DESCRIPTION_BLOCK = BlockDefinition(
    id=MANAGEMENT_DESCRIPTION_BLOCK_ID,
    title="Описание",
    group_id="management",
    group="Управление",
    group_order=10,
    icon="file-text",
    order=15,
    description=(
        "Описание оконечных номеров РТУ с ручными полями «Категория» и «Поставщик» "
        "(импорт/экспорт XLSX), источником из «Нумерация → Купленные» и признаком "
        "наличия номера в «iTooLabs → Номера ВАТС»."
    ),
    schema_name="block_management",
    table_name="rtu_descriptions",
    pk_column="sort_key",
    default_sort_column="abc",
    default_sort_dir="asc",
    page_size=100,
    columns=MANAGEMENT_DESCRIPTION_COLUMNS,
    row_highlights=(
        RowHighlightSpec(
            column="operator",
            equals=MISSING_MINTSIFRY_LABEL,
            tone="critical",
        ),
        RowHighlightSpec(
            column="geography",
            equals=MISSING_MINTSIFRY_LABEL,
            tone="critical",
        ),
        RowHighlightSpec(
            column="status",
            equals="Неактивно",
            tone="dark",
        ),
    ),
    actions=(
        ActionSpec(
            id="refresh",
            label="Обновить",
            description="Пересчитать таблицу описаний из Номеров РТУ, Купленных, Номеров ВАТС (iTooLabs) и ручных данных",
        ),
    ),
    action_handlers={
        "refresh": handle_refresh_rtu_descriptions_action,
    },
    migrations_dir=Path(__file__).resolve().parent / "migrations",
    migrations_scope="block:block_management",
    global_search_enabled=True,
    global_search_columns=("abc", "local_number", "category", "supplier", "client", "equipment_name"),
    global_search_extra_columns=("full_number",),
    global_search_placeholder="Поиск: номер, ABC, категория, поставщик, клиент...",
    export_xlsx_enabled=True,
    import_xlsx_enabled=True,
    import_xlsx_modes=(
        ("merge", "Обновить Категорию и Поставщика для существующих номеров РТУ"),
    ),
    import_xlsx_hint=(
        "При импорте обновляются только столбцы «Категория» и/или «Поставщик» "
        "(в экспортируемом XLSX их заголовки выделены цветом). Строки сопоставляются по полному номеру "
        "из «ABC» + «Номер» (или 11-значного «Номера»); остальные столбцы выгрузки справочные и при импорте "
        "игнорируются. «Поставщик» синхронизируется с разделом «Переменные → Маркировка». "
        "Пустая ячейка очищает значение; номера, отсутствующие в РТУ, пропускаются."
    ),
    import_xlsx_handler=import_rtu_descriptions_xlsx,
    startup_hook=startup_rebuild_rtu_descriptions,
)
