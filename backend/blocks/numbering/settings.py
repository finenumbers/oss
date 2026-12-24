from __future__ import annotations

from app.core.block_contract import ConnectionTestSpec, GroupSettingsSpec, SettingFieldSpec
from blocks.numbering.config import (
    NUMBERING_GROUP_ID,
    NUMBERING_GROUP_ORDER,
    NUMBERING_GROUP_TITLE,
)
from blocks.numbering.providers.runexis import (
    RUNEXIS_DEFAULT_URL,
    check_runexis_connection,
)

_RUNEXIS_SECTION = "Авторизация в Runexis (DID API)"

NUMBERING_SETTINGS = GroupSettingsSpec(
    group_id=NUMBERING_GROUP_ID,
    group_title=NUMBERING_GROUP_TITLE,
    description=(
        "Параметры подключения и авторизации к API внешних операторов связи "
        "для загрузки свободной и купленной нумерации."
    ),
    group_order=NUMBERING_GROUP_ORDER,
    fields=(
        SettingFieldSpec(
            key="runexis_enabled",
            label="Включить загрузку нумерации из Runexis",
            type="boolean",
            default=True,
            description="Отключите, если нужно временно пропустить Runexis при синхронизации.",
            section=_RUNEXIS_SECTION,
            section_url="https://didapi.runexis.ru/docs/index.html",
            section_description=(
                "Учётные данные партнёра для JWT-авторизации в Runexis DID API "
                "(POST /api/v1/login). Загрузка витрины свободных и купленных номеров "
                "выполняется без покупки и без изменения привязок."
            ),
            layout="checkbox_inline",
        ),
        SettingFieldSpec(
            key="runexis_api_url",
            label="URL API Runexis",
            type="url",
            default=RUNEXIS_DEFAULT_URL,
            placeholder=RUNEXIS_DEFAULT_URL,
            description=(
                "Базовый адрес Runexis DID API (по умолчанию https://didapi.runexis.ru). "
                "Префикс /api/v1 добавляется автоматически."
            ),
            section=_RUNEXIS_SECTION,
        ),
        SettingFieldSpec(
            key="runexis_email",
            label="Email",
            type="text",
            placeholder="user@example.com",
            description="Email учётной записи для входа в Runexis DID API (POST /api/v1/login).",
            section=_RUNEXIS_SECTION,
        ),
        SettingFieldSpec(
            key="runexis_password",
            label="Пароль",
            type="password",
            secret=True,
            placeholder="Введите пароль",
            description="Пароль учётной записи Runexis DID API (хранится в зашифрованном виде).",
            section=_RUNEXIS_SECTION,
        ),
        SettingFieldSpec(
            key="runexis_project_id",
            label="ID проекта (project_id)",
            type="text",
            placeholder="Опционально — UUID проекта (определяется автоматически)",
            description=(
                "Если у аккаунта несколько проектов, можно указать UUID нужного проекта для "
                "расчёта цен витрины. Оставьте пустым для автоматического определения через GET /api/v1/tariffs."
            ),
            section=_RUNEXIS_SECTION,
        ),
        SettingFieldSpec(
            key="runexis_verify_ssl",
            label="Проверять SSL-сертификат (TLS)",
            type="boolean",
            default=True,
            description="Рекомендуется держать включённым для работы с https://didapi.runexis.ru.",
            section=_RUNEXIS_SECTION,
            layout="checkbox_inline",
        ),
    ),
    connection_tests=(
        ConnectionTestSpec(
            id="runexis_did_api",
            section=_RUNEXIS_SECTION,
            handler=check_runexis_connection,
            label="Проверить связь",
            description=(
                "Проверяет авторизацию в Runexis DID API, список проектов/тарифов и доступность "
                "методов загрузки свободных и купленных номеров."
            ),
        ),
    ),
)
