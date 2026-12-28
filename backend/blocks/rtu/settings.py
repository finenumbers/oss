from __future__ import annotations

from app.core.block_contract import ConnectionTestSpec, GroupSettingsSpec, SettingFieldSpec
from blocks.rtu.client import check_rtu_mtt_connection

_AUTH_SECTION = "Авторизация в API Satel RTU MTT 2.2 (SOAP v.2)"

RTU_SETTINGS = GroupSettingsSpec(
    group_id="rtu",
    group_title="Софтсвитч РТУ",
    description=(
        "Параметры подключения и авторизации к SOAP API v.2 программного коммутатора "
        "Satel RTU MTT 2.2 (чтение данных и точечное включение/выключение оконечного оборудования)."
    ),
    group_order=20,
    fields=(
        SettingFieldSpec(
            key="rtu_api_url",
            label="URL веб-сервера / WSDL",
            type="url",
            placeholder="https://rtu.example.com:8445",
            description=(
                "Базовый URL веб-интерфейса РТУ МТТ 2.2 (например, https://10.0.0.1:8445) "
                "или полный URL WSDL v.2 (https://10.0.0.1:8445/service/?wsdl_v2). "
                "Если путь WSDL не указан, /service/?wsdl_v2 добавляется автоматически."
            ),
            section=_AUTH_SECTION,
            section_description=(
                "Учетные данные веб-интерфейса РТУ МТТ 2.2 для доступа к SOAP API v.2 (?wsdl_v2). "
                "Передаются в SOAP-заголовках auth:Login и auth:Password на каждый запрос. "
                "Все фоновые коллекторы работают строго в режиме чтения; единственная операция записи — "
                "точечное включение/выключение флага активности оконечного оборудования из блока «Управление»."
            ),
        ),
        SettingFieldSpec(
            key="rtu_api_login",
            label="Логин",
            type="text",
            placeholder="Введите логин",
            description="Имя пользователя веб-интерфейса РТУ МТТ 2.2 (SOAP-заголовок auth:Login).",
            section=_AUTH_SECTION,
        ),
        SettingFieldSpec(
            key="rtu_api_password",
            label="Пароль",
            type="password",
            secret=True,
            placeholder="Введите пароль",
            description="Пароль учетной записи веб-интерфейса РТУ МТТ 2.2 (SOAP-заголовок auth:Password).",
            section=_AUTH_SECTION,
        ),
        SettingFieldSpec(
            key="rtu_verify_ssl",
            label="Проверять SSL-сертификат (TLS)",
            type="boolean",
            default=True,
            description=(
                "Отключите только если веб-сервер РТУ МТТ 2.2 использует "
                "самоподписанный сертификат во внутренней сети."
            ),
            section=_AUTH_SECTION,
            layout="checkbox_inline",
        ),
    ),
    connection_tests=(
        ConnectionTestSpec(
            id="rtu_soap_v2",
            section=_AUTH_SECTION,
            handler=check_rtu_mtt_connection,
            label="Проверить связь",
            description=(
                "Загружает ?wsdl_v2 и выполняет read-only вызов getObjects с заголовками "
                "auth:Login / auth:Password без внесения изменений."
            ),
        ),
    ),
)
