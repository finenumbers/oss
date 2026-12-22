from __future__ import annotations

import asyncpg

from app.core.block_contract import ConnectionTestSpec, GroupSettingsSpec, SettingFieldSpec
from app.core.settings_store import SettingsValidationError
from blocks.rtu_cdr.ftp_config import (
    RTU_CDR_GROUP_ID,
    RtuCdrConfigError,
    check_rtu_cdr_ftp_connection,
    parse_ftp_runtime_settings,
)
from blocks.rtu_cdr.voipmonitor_client import check_voipmonitor_connection


async def _validate_rtu_cdr_settings(
    conn: asyncpg.Connection,
    final_settings: dict[str, str],
) -> None:
    try:
        ftp_cfg = parse_ftp_runtime_settings(final_settings)
    except RtuCdrConfigError as exc:
        raise SettingsValidationError(str(exc)) from exc
    if ftp_cfg.login:
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext($1))",
            "core:ftp_login_uniqueness",
        )
        other_login = await conn.fetchval(
            """
            SELECT value
            FROM core.block_group_settings
            WHERE group_id = 'smg_cdr' AND setting_key = 'ftp_login'
            """
        )
        if other_login is not None and str(other_login).strip().lower() == ftp_cfg.login.lower():
            raise SettingsValidationError(
                f"Логин FTP «{ftp_cfg.login}» уже используется в блоке «Трафик SMG». "
                "Укажите отдельный логин для «Трафик РТУ»."
            )

_FTP_SECTION = "Приём CDR-файлов по FTP (сервер)"
_CSV_SECTION = "Параметры разбора CDR-файлов (CSV)"
_VOIPMONITOR_SECTION = "Авторизация в API VoIPmonitor (Calltrace)"

RTU_CDR_SETTINGS = GroupSettingsSpec(
    group_id=RTU_CDR_GROUP_ID,
    group_title="Трафик РТУ",
    description=(
        "Настройки встроенного FTP-сервера для приёма выгрузок CDR софтсвитча Satel RTU MTT 2.2 "
        "(порт 2233, пассивный режим PASV, обычный FTP), параметры разбора CSV-файлов и "
        "авторизация в API VoIPmonitor (строго в режиме чтения) для заполнения Calltrace In / Out."
    ),
    group_order=22,
    fields=(
        SettingFieldSpec(
            key="ftp_enabled",
            label="Включить приём файлов по FTP",
            type="boolean",
            default=False,
            description=(
                "Активирует авторизацию и приём CDR-файлов на встроенном FTP-сервере (порт 2233, "
                "пассивный режим PASV, без анонимного доступа)."
            ),
            section=_FTP_SECTION,
            section_description=(
                "Учётные данные и ограничения доступа для принимающего FTP-сервера проекта "
                "(порт 2233, пассивный диапазон 30000–30019, обычный FTP). "
                "Укажите эти реквизиты в настройках выгрузки CDR на стороне РТУ 2.2. "
                "После изменения параметров нажмите «Сохранить», затем проверьте работу сервера."
            ),
            layout="checkbox_inline",
        ),
        SettingFieldSpec(
            key="ftp_login",
            label="Логин FTP для РТУ",
            type="text",
            placeholder="rtu_cdr",
            description="Имя пользователя FTP, которое нужно указать в настройках выгрузки CDR на РТУ 2.2.",
            section=_FTP_SECTION,
        ),
        SettingFieldSpec(
            key="ftp_password",
            label="Пароль FTP для РТУ",
            type="password",
            secret=True,
            placeholder="Введите пароль",
            description="Пароль учётной записи FTP (хранится в зашифрованном виде).",
            section=_FTP_SECTION,
        ),
        SettingFieldSpec(
            key="ftp_upload_dir",
            label="Каталог выгрузки на FTP",
            type="text",
            default="/",
            placeholder="/",
            description=(
                "Виртуальный путь внутри FTP-сервера, в который РТУ отправляет файлы "
                "(например, / или /cdr). Создаётся автоматически."
            ),
            section=_FTP_SECTION,
        ),
        SettingFieldSpec(
            key="ftp_allowed_ips",
            label="Разрешённые IP / CIDR (белый список)",
            type="text",
            placeholder="Например: 192.0.2.10, 10.0.0.0/24",
            description=(
                "IP-адреса или подсети софтсвитча РТУ через запятую. "
                "Если пусто — подключения разрешены с любых IP (для прода рекомендуется указать IP РТУ)."
            ),
            section=_FTP_SECTION,
        ),
        SettingFieldSpec(
            key="ftp_passive_host",
            label="Внешний адрес для PASV (опционально)",
            type="text",
            placeholder="oss.example.com или внешний IP сервера",
            description=(
                "Внешний IPv4 или домен сервера, отдаваемый клиенту в ответе PASV. "
                "Если не указан, используется переменная окружения OSS_FTP_PUBLIC_HOST."
            ),
            section=_FTP_SECTION,
        ),
        SettingFieldSpec(
            key="cdr_delimiter",
            label="Разделитель столбцов CSV",
            type="select",
            default=";",
            options=(
                (";", "Точка с запятой (;)"),
                ("auto", "Автоопределение"),
                (",", "Запятая (,)"),
                ("\\t", "Табуляция (TAB)"),
            ),
            description="Символ-разделитель полей в CDR-файлах РТУ (по умолчанию «;»).",
            section=_CSV_SECTION,
            section_description=(
                "Настройки парсера принимаемых CDR-файлов Satel RTU MTT 2.2 (120 канонических полей, "
                "время хранится строго в UTC без сдвига, нестандартные колонки сохраняются в extra_fields)."
            ),
        ),
        SettingFieldSpec(
            key="cdr_quotechar",
            label="Кавычки для значений",
            type="select",
            default='"',
            options=(
                ('"', 'Двойная кавычка (")'),
                ("'", "Одинарная кавычка (')"),
                ("none", "Без кавычек"),
            ),
            description="Символ экранирования строковых значений в CSV (по умолчанию двойная кавычка).",
            section=_CSV_SECTION,
        ),
        SettingFieldSpec(
            key="cdr_encoding",
            label="Кодировка файлов",
            type="select",
            default="auto",
            options=(
                ("auto", "Авто (UTF-8 / Windows-1251)"),
                ("utf-8", "UTF-8"),
                ("cp1251", "Windows-1251 (CP1251)"),
            ),
            description="Кодировка CSV-файлов, выгружаемых РТУ.",
            section=_CSV_SECTION,
        ),
        SettingFieldSpec(
            key="cdr_file_retention_days",
            label="Срок хранения исходных файлов (дней)",
            type="number",
            default=30,
            min_value=1,
            max_value=3650,
            step=1,
            description=(
                "Сколько дней хранить исходные принятые файлы в архиве spool "
                "(записи в БД при этом не удаляются; архив нужен для возможного перепарсинга)."
            ),
            section=_CSV_SECTION,
        ),
        SettingFieldSpec(
            key="voipmonitor_url",
            label="URL веб-интерфейса VoIPmonitor",
            type="url",
            placeholder="https://voipmon.example.com",
            description=(
                "Базовый URL вашей инсталляции VoIPmonitor (например, https://voipmon.example.com). "
                "Путь /php/api.php добавляется автоматически."
            ),
            section=_VOIPMONITOR_SECTION,
            section_description=(
                "Учётные данные локального пользователя VoIPmonitor для доступа к HTTP API 2 "
                "(/php/api.php) в режиме строго только чтения. Рекомендуется отдельная учётная "
                "запись с правами просмотра CDR. Используется для точной верификации карточек "
                "входящего и исходящего плеча (Calltrace In / Calltrace Out)."
            ),
        ),
        SettingFieldSpec(
            key="voipmonitor_login",
            label="Логин VoIPmonitor",
            type="text",
            placeholder="Введите логин",
            description="Имя локального пользователя VoIPmonitor GUI/API (не LDAP/SSO).",
            section=_VOIPMONITOR_SECTION,
        ),
        SettingFieldSpec(
            key="voipmonitor_password",
            label="Пароль VoIPmonitor",
            type="password",
            secret=True,
            placeholder="Введите пароль",
            description="Пароль учётной записи VoIPmonitor (хранится в зашифрованном виде).",
            section=_VOIPMONITOR_SECTION,
        ),
        SettingFieldSpec(
            key="voipmonitor_sensor_id",
            label="ID сенсора РТУ (id_sensor, опционально)",
            type="number",
            min_value=1,
            max_value=65535,
            step=1,
            placeholder="Оставьте пустым для всех сенсоров",
            description=(
                "Опциональный фильтр по ID сенсора VoIPmonitor. Рекомендуется оставить пустым, "
                "если VoIPmonitor дедуплицирует плечи между несколькими сенсорами (например, РТУ "
                "и Service_Parking): однозначность привязки гарантируется по Call-ID, обоим "
                "сигнальным IP и времени."
            ),
            section=_VOIPMONITOR_SECTION,
        ),
        SettingFieldSpec(
            key="voipmonitor_verify_ssl",
            label="Проверять SSL-сертификат (TLS)",
            type="boolean",
            default=True,
            description=(
                "Отключите только если веб-сервер VoIPmonitor использует самоподписанный "
                "TLS-сертификат."
            ),
            section=_VOIPMONITOR_SECTION,
            layout="checkbox_inline",
        ),
    ),
    connection_tests=(
        ConnectionTestSpec(
            id="rtu_cdr_ftp_selfcheck",
            section=_FTP_SECTION,
            handler=check_rtu_cdr_ftp_connection,
            label="Проверить FTP-сервер",
            description=(
                "Подключается к встроенному FTP-серверу на порту 2233 с указанными логином и паролем "
                "и проверяет пассивный режим (PASV) и доступность каталога выгрузки."
            ),
        ),
        ConnectionTestSpec(
            id="rtu_cdr_voipmonitor",
            section=_VOIPMONITOR_SECTION,
            handler=check_voipmonitor_connection,
            label="Проверить VoIPmonitor",
            description=(
                "Выполняет read-only запрос getVoipCalls к /php/api.php за последние 5 минут UTC "
                "с указанными учётными данными без внесения изменений."
            ),
        ),
    ),
    custom_validator=_validate_rtu_cdr_settings,
)
