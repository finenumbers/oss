from __future__ import annotations

from pathlib import Path

from app.core.block_contract import BlockDefinition, ColumnSpec, RowHighlightSpec
from blocks.variables.oprs_networks_service import import_oprs_networks_xlsx

VARIABLES_OPRS_NETWORKS_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        key="network",
        label="Сеть",
        type="text",
        width=220,
        min_width=140,
        import_xlsx_editable=True,
    ),
    ColumnSpec(
        key="inn",
        label="ИНН",
        type="text",
        width=130,
        min_width=115,
        format="mono",
        link_template="https://dadata.ru/find/party/{value}/",
        import_xlsx_editable=True,
    ),
    ColumnSpec(
        key="operator",
        label="Оператор связи",
        type="text",
        min_width=280,
        import_xlsx_editable=False,
    ),
)

VARIABLES_OPRS_NETWORKS_HIGHLIGHTS: tuple[RowHighlightSpec, ...] = (
    RowHighlightSpec(column="network", equals="Билайн", tone="warning", case_insensitive=True),
    RowHighlightSpec(column="network", equals="МТС", tone="danger", case_insensitive=True),
    RowHighlightSpec(column="network", equals="Мегафон", tone="success", case_insensitive=True),
    RowHighlightSpec(column="network", equals="Т2", tone="neutral", case_insensitive=True),
    RowHighlightSpec(column="network", equals="T2", tone="neutral", case_insensitive=True),
)

VARIABLES_OPRS_NETWORKS_BLOCK = BlockDefinition(
    id="variables_oprs_networks",
    title="Сети ОПРС",
    group_id="variables",
    group="Переменные",
    group_order=40,
    icon="network",
    order=40,
    description=(
        "Справочник соответствия сетей ОПРС и операторов связи по ИНН. "
        "При импорте XLSX сохраняются только «Сеть» и «ИНН», а «Оператор связи» "
        "заполняется автоматически через API DaData."
    ),
    schema_name="block_variables",
    table_name="oprs_networks",
    pk_column="id",
    default_sort_column="network",
    default_sort_dir="asc",
    page_size=100,
    columns=VARIABLES_OPRS_NETWORKS_COLUMNS,
    row_highlights=VARIABLES_OPRS_NETWORKS_HIGHLIGHTS,
    migrations_dir=Path(__file__).resolve().parent / "migrations",
    migrations_scope="block:block_variables",
    global_search_enabled=True,
    global_search_columns=("network", "inn", "operator"),
    global_search_placeholder="Поиск: сеть, ИНН, оператор...",
    export_xlsx_enabled=True,
    import_xlsx_enabled=True,
    import_xlsx_modes=(
        ("replace", "Полностью заменить таблицу содержимым файла"),
        ("append", "Добавить строки из файла к существующим"),
    ),
    import_xlsx_hint=(
        "Обязательные столбцы: Сеть, ИНН (в экспортируемом XLSX их заголовки выделены цветом). "
        "У одной сети может быть несколько строк с разными ИНН. "
        "Столбец «Оператор связи» при импорте игнорируется и заполняется автоматически по ИНН через API DaData "
        "(используется API-ключ из настроек блока «Справочники»)."
    ),
    import_xlsx_handler=import_oprs_networks_xlsx,
    use_cached_total_count=False,
)
