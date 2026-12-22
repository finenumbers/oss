from __future__ import annotations

from pathlib import Path

from app.core.block_contract import BlockDefinition, ColumnSpec
from blocks.variables.tariffs_service import import_tariffs_xlsx, seed_tariffs_if_needed

VARIABLES_TARIFFS_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        key="direction",
        label="Направление",
        type="text",
        width=240,
        min_width=160,
    ),
    ColumnSpec(
        key="region",
        label="Регион",
        type="text",
        width=260,
        min_width=150,
    ),
    ColumnSpec(
        key="abc",
        label="ABC",
        type="text",
        width=105,
        min_width=85,
        format="mono_bold",
    ),
    ColumnSpec(
        key="digits",
        label="Разрядность",
        type="text",
        width=110,
        min_width=90,
        align="center",
        format="mono",
    ),
    ColumnSpec(
        key="numbering",
        label="Нумерация",
        type="integer",
        width=105,
        min_width=85,
        align="center",
    ),
    ColumnSpec(
        key="tariff_type",
        label="Тип",
        type="enum",
        width=155,
        min_width=125,
    ),
    ColumnSpec(
        key="price",
        label="Цена",
        type="number",
        width=95,
        min_width=80,
        align="right",
    ),
)

VARIABLES_TARIFFS_BLOCK = BlockDefinition(
    id="variables_tariffs",
    title="Тарификация",
    group_id="variables",
    group="Переменные",
    group_order=40,
    icon="coins",
    order=30,
    description=(
        "Справочник тарифов на исходящую связь и форматов номеров по префиксам ABC. "
        "Редактирование через экспорт и импорт XLSX."
    ),
    schema_name="block_variables",
    table_name="tariffs",
    pk_column="id",
    default_sort_column=None,
    default_sort_dir="asc",
    page_size=100,
    columns=VARIABLES_TARIFFS_COLUMNS,
    migrations_dir=Path(__file__).resolve().parent / "migrations",
    migrations_scope="block:block_variables",
    global_search_enabled=True,
    global_search_columns=("abc",),
    global_search_placeholder="Поиск: ABC-код...",
    export_xlsx_enabled=True,
    import_xlsx_enabled=True,
    import_xlsx_modes=(
        ("replace", "Полностью заменить таблицу содержимым файла"),
        ("append", "Добавить строки из файла к существующим"),
    ),
    import_xlsx_hint=(
        "Обязательные столбцы: Направление, ABC, Тип. "
        "Опциональные: Регион, Разрядность, Нумерация, Цена."
    ),
    import_xlsx_handler=import_tariffs_xlsx,
    startup_hook=seed_tariffs_if_needed,
)
