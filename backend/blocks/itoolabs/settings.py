from __future__ import annotations

from app.core.block_contract import ConnectionTestSpec, GroupSettingsSpec, SettingFieldSpec
from blocks.itoolabs.client import ITOOLABS_GROUP_ID, check_itoolabs_connection

_AUTH_SECTION = "Авторизация в API iTooLabs (OPERATOR's REST API)"

ITOOLABS_SETTINGS = GroupSettingsSpec(
    group_id=ITOOLABS_GROUP_ID,
    group_title="iTooLabs",
    description=(
        "Параметры подключения и авторизации системного оператора к OPERATOR's REST API "
        "платформы ВАТС iTooLabs (/sys/boss/v1/*, используется строго в режиме чтения)."
    ),
    group_order=28,
    fields=(
        SettingFieldSpec(
            key="itoolabs_api_url",
            label="Хост (URL сервера)",
            type="url",
            placeholder="https://pbx.example.com",
            description=(
                "Базовый URL хоста платформы iTooLabs (например, https://pbx.example.com). "
                "Префикс /sys/boss/v1 добавляется автоматически, если не указан."
            ),
            section=_AUTH_SECTION,
            section_description=(
                "Учётные данные системного оператора для HTTP Basic-авторизации "
                "в OPERATOR's REST API (https://{host}/sys/boss/v1/{endpoint}). "
                "Платформа выполняет исключительно read-only запросы (GET/HEAD)."
            ),
        ),
        SettingFieldSpec(
            key="itoolabs_api_login",
            label="Логин системного оператора",
            type="text",
            placeholder="Введите логин",
            description="Логин системного оператора ВАТС iTooLabs (HTTP Basic Auth).",
            section=_AUTH_SECTION,
        ),
        SettingFieldSpec(
            key="itoolabs_api_password",
            label="Пароль системного оператора",
            type="password",
            secret=True,
            placeholder="Введите пароль",
            description="Пароль системного оператора ВАТС iTooLabs (хранится в зашифрованном виде).",
            section=_AUTH_SECTION,
        ),
        SettingFieldSpec(
            key="itoolabs_verify_ssl",
            label="Проверять SSL-сертификат (TLS)",
            type="boolean",
            default=True,
            description=(
                "Отключите только если сервер iTooLabs использует самоподписанный сертификат "
                "во внутренней сети."
            ),
            section=_AUTH_SECTION,
            layout="checkbox_inline",
        ),
    ),
    connection_tests=(
        ConnectionTestSpec(
            id="itoolabs_boss_rest",
            section=_AUTH_SECTION,
            handler=check_itoolabs_connection,
            label="Проверить связь",
            description=(
                "Выполняет read-only запрос GET /sys/boss/v1/domains с указанными "
                "учётными данными без внесения изменений."
            ),
        ),
    ),
)
