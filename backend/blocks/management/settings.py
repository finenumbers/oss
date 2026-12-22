from __future__ import annotations

from app.core.block_contract import GroupSettingsSpec

MANAGEMENT_SETTINGS = GroupSettingsSpec(
    group_id="management",
    group_title="Управление",
    group_order=10,
    description=(
        "Сводные и аналитические представления поверх данных софтсвитча РТУ, "
        "справочников и пользовательских переменных."
    ),
)
