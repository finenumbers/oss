from __future__ import annotations

from pathlib import Path

from app.core.block_contract import BlockDefinition, ColumnSpec
from blocks.variables.masks_service import import_masks_xlsx, seed_masks_if_needed

VARIABLES_MASKS_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        key="digits",
        label="Разрядность",
        type="integer",
        width=105,
        min_width=90,
        align="center",
    ),
    ColumnSpec(
        key="category",
        label="Категория",
        type="enum",
        width=155,
        min_width=125,
    ),
    ColumnSpec(
        key="abc",
        label="ABC",
        type="text",
        width=100,
        min_width=80,
        format="mono",
    ),
    ColumnSpec(
        key="mask",
        label="Маска",
        type="text",
        width=115,
        min_width=95,
        format="mono_bold",
    ),
    ColumnSpec(
        key="mask_type",
        label="Тип",
        type="enum",
        width=190,
        min_width=130,
    ),
    ColumnSpec(
        key="purchase_price",
        label="Продажа",
        type="text",
        width=125,
        min_width=95,
        align="right",
    ),
    ColumnSpec(
        key="premium_price",
        label="Премиум",
        type="integer",
        width=105,
        min_width=85,
        align="right",
    ),
)

VARIABLES_MASKS_BLOCK = BlockDefinition(
    id="variables_masks",
    title="Маски и типы",
    group_id="variables",
    group="Переменные",
    group_order=40,
    icon="hash",
    order=20,
    description=(
        "Полная матрица цифрокомбинаций для 5-, 6- и 7-разрядных номеров (13 500 базовых комбинаций). "
        "Заполнение и редактирование через экспорт/импорт XLSX."
    ),
    schema_name="block_variables",
    table_name="masks",
    pk_column="id",
    default_sort_column="mask",
    default_sort_dir="asc",
    page_size=100,
    columns=VARIABLES_MASKS_COLUMNS,
    migrations_dir=Path(__file__).resolve().parent / "migrations",
    migrations_scope="block:block_variables",
    global_search_enabled=True,
    global_search_columns=("abc", "mask"),
    global_search_placeholder="Поиск: маска, ABC...",
    export_xlsx_enabled=True,
    import_xlsx_enabled=True,
    import_xlsx_modes=(
        ("upsert", "Обновить и добавить строки (безопасно для частичной выгрузки)"),
        ("replace", "Полностью заменить таблицу содержимым файла"),
    ),
    import_xlsx_hint=(
        "Обязательные столбцы: Разрядность, Категория, Маска. "
        "В режиме обновления строки сопоставляются по (Разрядность, Категория, ABC, Маска)."
    ),
    import_xlsx_handler=import_masks_xlsx,
    startup_hook=seed_masks_if_needed,
)
