from __future__ import annotations

from app.core.block_contract import GroupSettingsSpec

VARIABLES_SETTINGS = GroupSettingsSpec(
    group_id="variables",
    group_title="Переменные",
    group_order=40,
    description=(
        "Пользовательские таблицы параметров и тарифов: «Маркировка» (номера и клиенты "
        "синхронизируются с оконечным оборудованием РТУ), «Маски и типы», «Тарификация» "
        "и «Сети ОПРС» (с автозаполнением оператора связи по ИНН через DaData API). "
        "Изменения вносятся через экспорт и импорт файлов XLSX."
    ),
)
