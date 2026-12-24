from __future__ import annotations

from pathlib import Path

from app.core.block_contract import (
    ActionSpec,
    BlockDefinition,
    BlockViewSpec,
    ColumnSpec,
    RowHighlightSpec,
)
from blocks.numbering.config import (
    NUMBERING_GROUP_ID,
    NUMBERING_GROUP_ORDER,
    NUMBERING_GROUP_TITLE,
    NUMBERING_MIGRATIONS_SCOPE,
    NUMBERING_SCHEMA,
    NUMBERING_SYNC_BLOCK_ID,
    STAGE_STATUS_DONE,
    STAGE_STATUS_ERROR,
    STAGE_STATUS_RUNNING,
    STAGE_STATUS_SKIPPED,
    VIEW_SYNC_HISTORY,
    VIEW_SYNC_STAGES,
)
from blocks.numbering.sync_service import (
    REGISTERED_PROVIDERS,
    handle_clear_disabled_providers_action,
    handle_recalculate_enrichment_action,
    handle_sync_all_action,
    handle_sync_free_action,
    handle_sync_purchased_action,
    make_provider_sync_action_id,
    make_sync_provider_action_handler,
    startup_seed_numbering_sync_stages,
)

NUMBERING_SYNC_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(
        key="source",
        label="Источник",
        type="enum",
        width=125,
        min_width=95,
    ),
    ColumnSpec(
        key="target",
        label="Раздел",
        type="enum",
        width=115,
        min_width=90,
    ),
    ColumnSpec(
        key="stage",
        label="Этап",
        type="text",
        width=265,
        min_width=180,
    ),
    ColumnSpec(
        key="status",
        label="Статус",
        type="enum",
        width=120,
        min_width=95,
        align="center",
    ),
    ColumnSpec(
        key="progress",
        label="Прогресс",
        type="text",
        width=145,
        min_width=95,
        align="center",
        format="mono",
    ),
    ColumnSpec(
        key="rows_loaded",
        label="Загружено",
        type="integer",
        width=105,
        min_width=85,
        align="right",
        format="thousands",
    ),
    ColumnSpec(
        key="started_at",
        label="Начало",
        type="datetime",
        width=155,
        min_width=130,
        tz_aware=True,
    ),
    ColumnSpec(
        key="finished_at",
        label="Завершение",
        type="datetime",
        width=155,
        min_width=130,
        tz_aware=True,
    ),
    ColumnSpec(
        key="duration_sec",
        label="Длительность (с)",
        type="number",
        width=125,
        min_width=95,
        align="right",
        format="decimal_2",
    ),
    ColumnSpec(
        key="details",
        label="Детали / Ошибка",
        type="text",
        width=420,
        min_width=220,
    ),
)

NUMBERING_SYNC_HIGHLIGHTS: tuple[RowHighlightSpec, ...] = (
    RowHighlightSpec(column="status", equals=STAGE_STATUS_RUNNING, tone="info"),
    RowHighlightSpec(column="status", equals=STAGE_STATUS_DONE, tone="success"),
    RowHighlightSpec(column="status", equals=STAGE_STATUS_ERROR, tone="danger"),
    RowHighlightSpec(column="status", equals=STAGE_STATUS_SKIPPED, tone="muted"),
)

NUMBERING_SYNC_BLOCK = BlockDefinition(
    id=NUMBERING_SYNC_BLOCK_ID,
    title="Синхронизация",
    group_id=NUMBERING_GROUP_ID,
    group=NUMBERING_GROUP_TITLE,
    group_order=NUMBERING_GROUP_ORDER,
    icon="sliders",
    order=30,
    description=(
        "Визуализация и управление этапами синхронизации источников нумерации "
        "(авторизация, загрузка свободных и купленных номеров, разбор и сохранение)."
    ),
    schema_name=NUMBERING_SCHEMA,
    table_name="sync_stages",
    pk_column="stage_id",
    default_sort_column="source",
    default_sort_dir="asc",
    page_size=100,
    columns=NUMBERING_SYNC_COLUMNS,
    row_highlights=NUMBERING_SYNC_HIGHLIGHTS,
    views=(
        BlockViewSpec(
            id=VIEW_SYNC_STAGES,
            label="Этапы синхронизации",
            table_name="sync_stages",
            columns=NUMBERING_SYNC_COLUMNS,
            pk_column="stage_id",
            default_sort_column="source",
            default_sort_dir="asc",
            default=True,
            description="Актуальное состояние каждого этапа синхронизации по источникам нумерации.",
            row_highlights=NUMBERING_SYNC_HIGHLIGHTS,
            global_search_columns=("source", "stage", "details"),
            global_search_placeholder="Поиск: источник, этап, детали...",
        ),
        BlockViewSpec(
            id=VIEW_SYNC_HISTORY,
            label="История запусков",
            table_name="sync_history",
            columns=NUMBERING_SYNC_COLUMNS,
            pk_column="id",
            default_sort_column="started_at",
            default_sort_dir="desc",
            description="Журнал последних запусков этапов синхронизации (до 500 записей).",
            row_highlights=NUMBERING_SYNC_HIGHLIGHTS,
            global_search_columns=("source", "stage", "details"),
            global_search_placeholder="Поиск по истории: источник, этап, ошибка...",
        ),
    ),
    actions=(
        ActionSpec(
            id="sync_all",
            label="Синхронизировать всё",
            description="Выполнить все этапы синхронизации (авторизация, свободные и купленные) по всем включённым источникам",
            run_in_worker=True,
        ),
        ActionSpec(
            id="sync_free",
            label="Загрузить Свободные",
            description="Выполнить загрузку и разбор свободных номеров по всем включённым источникам",
            run_in_worker=True,
        ),
        ActionSpec(
            id="sync_purchased",
            label="Загрузить Купленные",
            description="Выполнить загрузку и разбор купленных номеров по всем включённым источникам",
            run_in_worker=True,
        ),
        *(
            ActionSpec(
                id=make_provider_sync_action_id(provider.id),
                label=f"Загрузить {provider.label}",
                description=f"Загрузить свободные и купленные номера только из источника {provider.label}",
                run_in_worker=True,
            )
            for provider in REGISTERED_PROVIDERS
        ),
        ActionSpec(
            id="recalculate",
            label="Пересчитать разбор",
            description="Пересчитать Город, Регион, ABC, Маску, Тип, Продажу, Премиум, Оператора и Географию из локальных справочников",
            run_in_worker=True,
        ),
        ActionSpec(
            id="clear_disabled_providers",
            label="Очистить отключённых",
            description="Удалить из разделов «Свободные» и «Купленные» номера источников, отключённых в настройках блока «Нумерация»",
            confirm="Удалить все загруженные номера (свободные и купленные) отключённых источников нумерации?",
            run_in_worker=True,
        ),
    ),
    action_handlers={
        "sync_all": handle_sync_all_action,
        "sync_free": handle_sync_free_action,
        "sync_purchased": handle_sync_purchased_action,
        **{
            make_provider_sync_action_id(provider.id): make_sync_provider_action_handler(
                provider.id,
                scope="all",
            )
            for provider in REGISTERED_PROVIDERS
        },
        "recalculate": handle_recalculate_enrichment_action,
        "clear_disabled_providers": handle_clear_disabled_providers_action,
    },
    startup_hook=startup_seed_numbering_sync_stages,
    migrations_dir=Path(__file__).resolve().parent / "migrations",
    migrations_scope=NUMBERING_MIGRATIONS_SCOPE,
    global_search_enabled=True,
    global_search_columns=("source", "stage", "details"),
    global_search_placeholder="Поиск: источник, этап, детали...",
    export_xlsx_enabled=True,
)
