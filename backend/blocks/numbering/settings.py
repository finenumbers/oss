from __future__ import annotations

from app.core.block_contract import ConnectionTestSpec, GroupSettingsSpec, SettingFieldSpec
from blocks.numbering.config import (
    NUMBERING_GROUP_ID,
    NUMBERING_GROUP_ORDER,
    NUMBERING_GROUP_TITLE,
)
from blocks.numbering.providers.exolve import (
    EXOLVE_DEFAULT_URL,
    EXOLVE_DOCS_URL,
    check_exolve_connection,
)
from blocks.numbering.providers.finenumbers import check_finenumbers_connection
from blocks.numbering.providers.mcn import (
    MCN_DOCS_URL,
    MCN_SHOP_DEFAULT_URL,
    MCN_VPBX_DEFAULT_URL,
    check_mcn_connection,
)
from blocks.numbering.providers.runexis import (
    RUNEXIS_DEFAULT_URL,
    check_runexis_connection,
)
from blocks.numbering.providers.sipout import (
    SIPOUT_DEFAULT_URL,
    SIPOUT_DOCS_URL,
    check_sipout_connection,
)
from blocks.numbering.providers.uis import (
    UIS_DEFAULT_URL,
    UIS_DOCS_URL,
    check_uis_connection,
)

_RUNEXIS_SECTION = "Авторизация в Runexis (DID API)"
_UIS_SECTION = "Авторизация в UIS (Data API)"
_MCN_SECTION = "Авторизация в MCN Telecom"
_EXOLVE_SECTION = "Авторизация в MTS Exolve"
_SIPOUT_SECTION = "Авторизация в SipOut"
_FINENUMBERS_SECTION = "Собственная нумерация (Finenumbers)"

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
                "Если у аккаунта несколько проектов, можно указать UUID нужного проекта — он будет "
                "применяться к витрине свободных и списку купленных номеров. Оставьте пустым для "
                "автоматического определения проектов через GET /api/v1/tariffs."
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
        SettingFieldSpec(
            key="uis_enabled",
            label="Включить загрузку нумерации из UIS",
            type="boolean",
            default=True,
            description="Отключите, если нужно временно пропустить UIS при общей синхронизации.",
            section=_UIS_SECTION,
            section_url=UIS_DOCS_URL,
            section_description=(
                "Подключение к UIS Data API v2.0 (JSON-RPC 2.0) строго в режиме чтения "
                "(get.account, get.available_virtual_numbers, get.virtual_numbers). "
                "Внешний IP сервера должен быть добавлен в белый список API в личном кабинете UIS."
            ),
            layout="checkbox_inline",
        ),
        SettingFieldSpec(
            key="uis_api_url",
            label="URL API UIS",
            type="url",
            default=UIS_DEFAULT_URL,
            placeholder=UIS_DEFAULT_URL,
            description=(
                "Адрес эндпоинта UIS Data API (по умолчанию https://dataapi.uiscom.ru/v2.0). "
                "При отсутствии версии в пути автоматически добавляется /v2.0."
            ),
            section=_UIS_SECTION,
        ),
        SettingFieldSpec(
            key="uis_access_token",
            label="API-ключ (access_token)",
            type="password",
            secret=True,
            placeholder="Введите API-ключ UIS",
            description=(
                "Постоянный API-ключ клиентского аккаунта UIS (хранится в зашифрованном виде). "
                "Достаточно права «Управление номерами: просмотр» (number_management: select)."
            ),
            section=_UIS_SECTION,
        ),
        SettingFieldSpec(
            key="uis_verify_ssl",
            label="Проверять SSL-сертификат (TLS)",
            type="boolean",
            default=True,
            description="Рекомендуется держать включённым для работы с https://dataapi.uiscom.ru/v2.0.",
            section=_UIS_SECTION,
            layout="checkbox_inline",
        ),
        SettingFieldSpec(
            key="mcn_enabled",
            label="Включить загрузку нумерации из MCN Telecom",
            type="boolean",
            default=True,
            description="Отключите, если нужно временно пропустить MCN Telecom при общей синхронизации.",
            section=_MCN_SECTION,
            section_url=MCN_DOCS_URL,
            section_description=(
                "Подключение к API MCN Telecom (Витрина shop.mcn.ru + ВАТС vpbx.mcn.ru) строго в режиме чтения "
                "(HTTP GET с Bearer-токеном из ЛК MCN: Интеграции → Токены / Методы API)."
            ),
            layout="checkbox_inline",
        ),
        SettingFieldSpec(
            key="mcn_shop_api_url",
            label="URL API витрины (свободные)",
            type="url",
            default=MCN_SHOP_DEFAULT_URL,
            placeholder=MCN_SHOP_DEFAULT_URL,
            description="Базовый адрес API витрины свободных номеров MCN Telecom (по умолчанию https://shop.mcn.ru).",
            section=_MCN_SECTION,
        ),
        SettingFieldSpec(
            key="mcn_vpbx_api_url",
            label="URL API ВАТС (купленные)",
            type="url",
            default=MCN_VPBX_DEFAULT_URL,
            placeholder=MCN_VPBX_DEFAULT_URL,
            description="Базовый адрес API Виртуальной АТС MCN Telecom (по умолчанию https://vpbx.mcn.ru).",
            section=_MCN_SECTION,
        ),
        SettingFieldSpec(
            key="mcn_api_token",
            label="API-токен (Bearer)",
            type="password",
            secret=True,
            placeholder="Введите API-токен MCN Telecom",
            description=(
                "Токен доступа из личного кабинета MCN Telecom (хранится в зашифрованном виде). "
                "Передаётся в заголовке Authorization: Bearer."
            ),
            section=_MCN_SECTION,
        ),
        SettingFieldSpec(
            key="mcn_verify_ssl",
            label="Проверять SSL-сертификат (TLS)",
            type="boolean",
            default=True,
            description="Рекомендуется держать включённым для работы с https://shop.mcn.ru и https://vpbx.mcn.ru.",
            section=_MCN_SECTION,
            layout="checkbox_inline",
        ),
        SettingFieldSpec(
            key="exolve_enabled",
            label="Включить загрузку нумерации из MTS Exolve",
            type="boolean",
            default=True,
            description="Отключите, если нужно временно пропустить MTS Exolve при общей синхронизации.",
            section=_EXOLVE_SECTION,
            section_url=EXOLVE_DOCS_URL,
            section_description=(
                "Подключение к MTS Exolve Numbering API строго в режиме чтения "
                "(POST /number/reference/v1/GetList, /number/v1/GetFree, /number/customer/v1/GetList). "
                "API-ключ берётся в ЛК MTS Exolve: Приложения → нужное приложение → API-ключи."
            ),
            layout="checkbox_inline",
        ),
        SettingFieldSpec(
            key="exolve_api_url",
            label="URL API MTS Exolve",
            type="url",
            default=EXOLVE_DEFAULT_URL,
            placeholder=EXOLVE_DEFAULT_URL,
            description=(
                "Базовый адрес MTS Exolve API (по умолчанию https://api.exolve.ru). "
                "Пути методов /number/... добавляются автоматически."
            ),
            section=_EXOLVE_SECTION,
        ),
        SettingFieldSpec(
            key="exolve_api_token",
            label="API-ключ приложения (Bearer)",
            type="password",
            secret=True,
            placeholder="Введите API-ключ MTS Exolve",
            description=(
                "API-ключ приложения из личного кабинета MTS Exolve (хранится в зашифрованном виде). "
                "Передаётся в заголовке Authorization: Bearer."
            ),
            section=_EXOLVE_SECTION,
        ),
        SettingFieldSpec(
            key="exolve_application_uuid",
            label="ID приложения (application_uuid)",
            type="text",
            placeholder="Опционально — UUID приложения для фильтра купленных номеров",
            description=(
                "Оставьте пустым, чтобы загружать все купленные номера, доступные API-ключу. "
                "Если указать UUID приложения, список купленных номеров будет отфильтрован по нему."
            ),
            section=_EXOLVE_SECTION,
        ),
        SettingFieldSpec(
            key="exolve_verify_ssl",
            label="Проверять SSL-сертификат (TLS)",
            type="boolean",
            default=True,
            description="Рекомендуется держать включённым для работы с https://api.exolve.ru.",
            section=_EXOLVE_SECTION,
            layout="checkbox_inline",
        ),
        SettingFieldSpec(
            key="sipout_enabled",
            label="Включить загрузку нумерации из SipOut",
            type="boolean",
            default=True,
            description="Отключите, если нужно временно пропустить SipOut при общей синхронизации.",
            section=_SIPOUT_SECTION,
            section_url=SIPOUT_DOCS_URL,
            section_description=(
                "Подключение к SipOut User API строго в режиме чтения "
                "(GET did->get_cities, did->free_list, did->connected_list). "
                "API-ключ берётся в личном кабинете SipOut в разделе «Документация API»."
            ),
            layout="checkbox_inline",
        ),
        SettingFieldSpec(
            key="sipout_api_url",
            label="URL API SipOut",
            type="url",
            default=SIPOUT_DEFAULT_URL,
            placeholder=SIPOUT_DEFAULT_URL,
            description=(
                "Адрес эндпоинта SipOut API (по умолчанию https://lk.sipout.net/userapi/). "
                "Параметры key/method/action подставляются автоматически."
            ),
            section=_SIPOUT_SECTION,
        ),
        SettingFieldSpec(
            key="sipout_api_key",
            label="API-ключ (key)",
            type="password",
            secret=True,
            placeholder="Введите API-ключ SipOut",
            description=(
                "Постоянный API-ключ из раздела «Документация API» личного кабинета SipOut "
                "(хранится в зашифрованном виде)."
            ),
            section=_SIPOUT_SECTION,
        ),
        SettingFieldSpec(
            key="sipout_verify_ssl",
            label="Проверять SSL-сертификат (TLS)",
            type="boolean",
            default=True,
            description="Рекомендуется держать включённым для работы с https://lk.sipout.net/userapi/.",
            section=_SIPOUT_SECTION,
            layout="checkbox_inline",
        ),
        SettingFieldSpec(
            key="finenumbers_enabled",
            label="Включить загрузку собственной нумерации Finenumbers",
            type="boolean",
            default=True,
            description=(
                "Отключите, если нужно временно пропустить источник Finenumbers "
                "при синхронизации блока «Нумерация»."
            ),
            section=_FINENUMBERS_SECTION,
            section_description=(
                "Локальный источник собственной нумерации на основе загруженных таблиц БД "
                "(без внешних API-запросов). «Свободные» формируются из реестра Минцифры "
                "(Справочники → Нумерация) по указанному ИНН за вычетом всех оконечных номеров РТУ; "
                "«Купленные» — оконечные номера РТУ с тем же ИНН оператора связи. "
                "Покупка и Абонплата заполняются как 0.00."
            ),
            layout="checkbox_inline",
        ),
        SettingFieldSpec(
            key="finenumbers_inn",
            label="ИНН оператора связи (Минцифры)",
            type="text",
            placeholder="Например: 7700000000 (10 или 12 цифр)",
            description=(
                "ИНН оператора связи из реестра нумерации Минцифры (Справочники → Нумерация). "
                "При необходимости можно указать несколько ИНН через запятую."
            ),
            section=_FINENUMBERS_SECTION,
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
        ConnectionTestSpec(
            id="uis_data_api",
            section=_UIS_SECTION,
            handler=check_uis_connection,
            label="Проверить связь",
            description=(
                "Проверяет API-ключ и IP-доступ в UIS Data API (get.account), количество доступных "
                "свободных и подключённых номеров, а также остаток лимитов запросов."
            ),
        ),
        ConnectionTestSpec(
            id="mcn_telecom_api",
            section=_MCN_SECTION,
            handler=check_mcn_connection,
            label="Проверить связь",
            description=(
                "Проверяет Bearer-токен в ВАТС MCN Telecom, доступность витрины свободных номеров (РФ) "
                "и количество подключённых номеров по договору."
            ),
        ),
        ConnectionTestSpec(
            id="exolve_numbering_api",
            section=_EXOLVE_SECTION,
            handler=check_exolve_connection,
            label="Проверить связь",
            description=(
                "Проверяет Bearer-ключ в MTS Exolve Numbering API (справочник типов и регионов), "
                "доступность витрины свободных номеров и количество купленных номеров."
            ),
        ),
        ConnectionTestSpec(
            id="sipout_api",
            section=_SIPOUT_SECTION,
            handler=check_sipout_connection,
            label="Проверить связь",
            description=(
                "Проверяет API-ключ SipOut (did->get_cities), доступность витрины свободных номеров "
                "(did->free_list) и количество подключённых номеров (did->connected_list)."
            ),
        ),
        ConnectionTestSpec(
            id="finenumbers_local",
            section=_FINENUMBERS_SECTION,
            handler=check_finenumbers_connection,
            label="Проверить данные",
            description=(
                "Проверяет наличие диапазонов по указанному ИНН в локальном реестре Минцифры "
                "и подсчитывает количество номеров в Оборудовании РТУ («Купленные») и «Свободных»."
            ),
        ),
    ),
)
