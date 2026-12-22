from __future__ import annotations

from app.core.block_contract import ConnectionTestSpec, GroupSettingsSpec, SettingFieldSpec
from blocks.directories.connection_checks import (
    check_dadata_api_connection,
    check_geoip_noc_connection,
)

_GEOIP_SECTION = "Авторизация в ГРЧЦ (geoip.noc.gov.ru)"
_DADATA_SECTION = "Авторизация в DaData API (dadata.ru)"

DIRECTORIES_SETTINGS = GroupSettingsSpec(
    group_id="directories",
    group_title="Справочники",
    description="Настройки авторизации и источников данных для раздела «Справочники».",
    group_order=30,
    fields=(
        SettingFieldSpec(
            key="geoip_noc_login",
            label="Логин",
            type="text",
            placeholder="Введите логин",
            section=_GEOIP_SECTION,
            section_url="https://geoip.noc.gov.ru/personal",
            section_description="Учетные данные для доступа в личный кабинет geoip.noc.gov.ru.",
        ),
        SettingFieldSpec(
            key="geoip_noc_password",
            label="Пароль",
            type="password",
            secret=True,
            placeholder="Введите пароль",
            section=_GEOIP_SECTION,
            section_url="https://geoip.noc.gov.ru/personal",
            section_description="Учетные данные для доступа в личный кабинет geoip.noc.gov.ru.",
        ),
        SettingFieldSpec(
            key="dadata_api_key",
            label="API-ключ (Token)",
            type="password",
            secret=True,
            placeholder="Введите API-ключ",
            description="Передается в заголовке Authorization: Token. Достаточен для методов бесплатного тарифа (подсказки, поиск организаций по ИНН/ОГРН, адресов, банков, геолокация по IP).",
            section=_DADATA_SECTION,
            section_url="https://dadata.ru/profile/#info",
            section_description="Ключи доступа из личного кабинета DaData (тариф «Бесплатный»: до 10 000 запросов в сутки, HTTP Keep-Alive).",
        ),
        SettingFieldSpec(
            key="dadata_secret_key",
            label="Секретный ключ (X-Secret)",
            type="password",
            secret=True,
            placeholder="Введите секретный ключ (опционально)",
            description="Опционально для бесплатного тарифа: используется для служебных методов (/api/v2/stat/daily, /api/v2/profile/balance) и API стандартизации.",
            section=_DADATA_SECTION,
            section_url="https://dadata.ru/profile/#info",
            section_description="Ключи доступа из личного кабинета DaData (тариф «Бесплатный»: до 10 000 запросов в сутки, HTTP Keep-Alive).",
        ),
    ),
    connection_tests=(
        ConnectionTestSpec(
            id="geoip_noc",
            section=_GEOIP_SECTION,
            handler=check_geoip_noc_connection,
            label="Проверить связь",
            description="Проверяет вход в geoip.noc.gov.ru и доступность списка файлов без скачивания архивов.",
        ),
        ConnectionTestSpec(
            id="dadata_api",
            section=_DADATA_SECTION,
            handler=check_dadata_api_connection,
            label="Проверить связь",
            description="Проверяет доступность DaData API и валидность ключей (без расхода лимита и баланса).",
        ),
    ),
)
