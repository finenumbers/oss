from __future__ import annotations

from pathlib import Path

from app.core.block_contract import (
    ActionSpec,
    BlockDefinition,
    CollectorSpec,
)
from blocks.numbering.config import (
    NUMBERING_GROUP_ID,
    NUMBERING_GROUP_ORDER,
    NUMBERING_GROUP_TITLE,
    NUMBERING_MIGRATIONS_SCOPE,
    NUMBERING_PURCHASED_BLOCK_ID,
    NUMBERING_SCHEMA,
)
from blocks.numbering.free_block import NUMBERING_NUMBERS_COLUMNS
from blocks.numbering.sync_service import (
    REGISTERED_PROVIDERS,
    collect_numbering_purchased,
    make_provider_sync_action_id,
    make_sync_provider_action_handler,
)

NUMBERING_PURCHASED_BLOCK = BlockDefinition(
    id=NUMBERING_PURCHASED_BLOCK_ID,
    title="Купленные",
    group_id=NUMBERING_GROUP_ID,
    group=NUMBERING_GROUP_TITLE,
    group_order=NUMBERING_GROUP_ORDER,
    icon="coins",
    order=20,
    description=(
        "Купленные и отруленные номера внешних операторов связи с ценами из API и обогащением "
        "из Тарификации, Масок и типов и реестра Нумерации Минцифры."
    ),
    schema_name=NUMBERING_SCHEMA,
    table_name="purchased_numbers",
    pk_column="sort_key",
    default_sort_column="abc",
    default_sort_dir="asc",
    page_size=100,
    columns=NUMBERING_NUMBERS_COLUMNS,
    actions=(
        ActionSpec(
            id="sync_now",
            label="Обновить сейчас",
            description="Загрузить актуальный список купленных номеров со всех включённых источников",
        ),
        *(
            ActionSpec(
                id=make_provider_sync_action_id(provider.id),
                label=f"Загрузить {provider.label}",
                description=f"Загрузить купленные номера только из источника {provider.label}",
                run_in_worker=True,
            )
            for provider in REGISTERED_PROVIDERS
        ),
    ),
    action_handlers={
        make_provider_sync_action_id(provider.id): make_sync_provider_action_handler(
            provider.id,
            scope="purchased",
        )
        for provider in REGISTERED_PROVIDERS
    },
    collector=CollectorSpec(
        handler=collect_numbering_purchased,
        interval_seconds=3_600.0,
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
