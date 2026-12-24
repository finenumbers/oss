from __future__ import annotations

from dataclasses import dataclass

NUMBERING_GROUP_ID = "numbering"
NUMBERING_GROUP_TITLE = "Нумерация"
NUMBERING_GROUP_ORDER = 27

NUMBERING_SCHEMA = "block_numbering"
NUMBERING_MIGRATIONS_SCOPE = "block:block_numbering"

NUMBERING_FREE_BLOCK_ID = "numbering_free"
NUMBERING_PURCHASED_BLOCK_ID = "numbering_purchased"
NUMBERING_SYNC_BLOCK_ID = "numbering_sync"

VIEW_SYNC_STAGES = "stages"
VIEW_SYNC_HISTORY = "history"

STAGE_STATUS_IDLE = "Ожидание"
STAGE_STATUS_RUNNING = "Выполняется"
STAGE_STATUS_DONE = "Выполнено"
STAGE_STATUS_ERROR = "Ошибка"
STAGE_STATUS_SKIPPED = "Пропущено"

TARGET_GENERAL = "Общее"
TARGET_FREE = "Свободные"
TARGET_PURCHASED = "Купленные"


@dataclass(frozen=True, slots=True)
class SyncStageSpec:
    key: str
    order: int
    target: str
    label: str


SYNC_STAGES: tuple[SyncStageSpec, ...] = (
    SyncStageSpec(
        key="auth",
        order=1,
        target=TARGET_GENERAL,
        label="1. Авторизация и тарифы",
    ),
    SyncStageSpec(
        key="free_fetch",
        order=2,
        target=TARGET_FREE,
        label="2. Свободные: загрузка из API",
    ),
    SyncStageSpec(
        key="free_enrich",
        order=3,
        target=TARGET_FREE,
        label="3. Свободные: разбор и сохранение",
    ),
    SyncStageSpec(
        key="purchased_fetch",
        order=4,
        target=TARGET_PURCHASED,
        label="4. Купленные: загрузка из API",
    ),
    SyncStageSpec(
        key="purchased_enrich",
        order=5,
        target=TARGET_PURCHASED,
        label="5. Купленные: разбор и сохранение",
    ),
)

SYNC_STAGE_BY_KEY: dict[str, SyncStageSpec] = {s.key: s for s in SYNC_STAGES}


def make_stage_id(provider_id: str, stage_key: str) -> str:
    spec = SYNC_STAGE_BY_KEY[stage_key]
    return f"{provider_id}:{spec.order:02d}_{spec.key}"
