from __future__ import annotations

from pathlib import Path

from app.core.block_contract import (
    ActionSpec,
    BlockDefinition,
    CollectorSpec,
    ColumnSpec,
)
from blocks.numbering.config import (
    NUMBERING_FREE_BLOCK_ID,
    NUMBERING_GROUP_ID,
    NUMBERING_GROUP_ORDER,
    NUMBERING_GROUP_TITLE,
    NUMBERING_MIGRATIONS_SCOPE,
    NUMBERING_SCHEMA,
)
from blocks.numbering.sync_service import (
    REGISTERED_PROVIDERS,
    collect_numbering_free,
    make_provider_sync_action_id,
    make_sync_provider_action_handler,
)

NUMBERING_NUMBERS_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        key="source",
        label="Источник",
        type="enum",
        width=125,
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
        key="purchase_price",
        label="Покупка",
        type="number",
        width=105,
        min_width=85,
        align="right",
        format="decimal_2",
    ),
    ColumnSpec(
        key="monthly_fee",
        label="Абонплата",
        type="number",
        width=110,
        min_width=85,
        align="right",
        format="decimal_2",
    ),
    ColumnSpec(
        key="mask",
        label="Маска",
        type="text",
        width=105,
        min_width=90,
        align="left",
        format="mono",
    ),
    ColumnSpec(
        key="mask_type",
        label="Тип",
        type="enum",
        width=170,
        min_width=120,
    ),
    ColumnSpec(
        key="sale_price",
        label="Продажа",
        type="text",
        width=115,
        min_width=90,
        align="right",
    ),
    ColumnSpec(
        key="premium_price",
        label="Премиум",
        type="integer",
        width=100,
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
)

assert len(NUMBERING_NUMBERS_COLUMNS) == 13

NUMBERING_FREE_BLOCK = BlockDefinition(
    id=NUMBERING_FREE_BLOCK_ID,
    title="Свободные",
    group_id=NUMBERING_GROUP_ID,
    group=NUMBERING_GROUP_TITLE,
    group_order=NUMBERING_GROUP_ORDER,
    icon="phone",
    order=10,
    description=(
        "Свободные для покупки номера внешних операторов связи с ценами из API и обогащением "
        "из Тарификации, Масок и типов и реестра Нумерации Минцифры."
    ),
    schema_name=NUMBERING_SCHEMA,
    table_name="free_numbers",
    pk_column="sort_key",
    default_sort_column="abc",
    default_sort_dir="asc",
    page_size=100,
    columns=NUMBERING_NUMBERS_COLUMNS,
    actions=(
        ActionSpec(
            id="sync_now",
            label="Обновить сейчас",
            description="Загрузить актуальный список свободных номеров со всех включённых источников",
        ),
        *(
            ActionSpec(
                id=make_provider_sync_action_id(provider.id),
                label=f"Загрузить {provider.label}",
                description=f"Загрузить свободные номера только из источника {provider.label}",
                run_in_worker=True,
            )
            for provider in REGISTERED_PROVIDERS
        ),
    ),
    action_handlers={
        make_provider_sync_action_id(provider.id): make_sync_provider_action_handler(
            provider.id,
            scope="free",
        )
        for provider in REGISTERED_PROVIDERS
    },
    collector=CollectorSpec(
        handler=collect_numbering_free,
        interval_seconds=21_600.0,
        run_on_start=False,
    ),
    migrations_dir=Path(__file__).resolve().parent / "migrations",
    migrations_scope=NUMBERING_MIGRATIONS_SCOPE,
    global_search_enabled=True,
    global_search_columns=("abc", "local_number", "mask"),
    global_search_extra_columns=("full_number",),
    global_search_placeholder="Поиск: номер, ABC, маска...",
    export_xlsx_enabled=True,
)
