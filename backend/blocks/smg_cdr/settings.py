from __future__ import annotations

from app.core.block_contract import (
    ConnectionTestSpec,
    GroupSettingsSpec,
    SettingFieldSpec,
    SettingListColumnSpec,
)
from blocks.smg_cdr.config import (
    SMG_CDR_GROUP_ID,
    SMG_SOURCES_SETTING_KEY,
    SMG_TIMEZONE_OPTIONS,
    check_smg_cdr_ftp_connection,
    sync_smg_sources_after_save,
    validate_smg_group_settings,
)
from blocks.smg_parking.config import (
    DEFAULT_PARKING_SSH_PORT,
    check_smg_parking_ssh_connection,
)
from blocks.smg_syslog.config import (
    ANTIFRAUD_SERVER_ROLE_OPTIONS,
    DEFAULT_SYSLOG_DB_RETENTION_DAYS,
    MAX_SYSLOG_DB_RETENTION_DAYS,
    MIN_SYSLOG_DB_RETENTION_DAYS,
    SMG_ANTIFRAUD_SERVERS_SETTING_KEY,
    check_smg_syslog_receiver_connection,
)

_SOURCES_SECTION = "Источники SMG-1016M (Узлы связи)"
_ANTIFRAUD_SERVERS_SECTION = "Серверы АнтиФрод (RADIUS)"
_PARKING_SSH_SECTION = "Сервер паркинга АнтиФрод (SSH)"
_FTP_SECTION = "Приём CDR-файлов по FTP (сервер)"
_CSV_SECTION = "Параметры разбора CDR-файлов (CSV)"
_SYSLOG_SECTION = "Приём Syslog-данных (UDP-сервер)"

SMG_CDR_SETTINGS = GroupSettingsSpec(
    group_id=SMG_CDR_GROUP_ID,
    group_title="Трафик SMG",
    description=(
        "Настройки источников цифровых транковых шлюзов Eltex SMG-1016M (ECSS-10), встроенного "
        "FTP-сервера для приёма выгрузок CDR (порт 2233, пассивный режим PASV, отдельный логин) "
        "и параметры разбора CSV-файлов. Время звонков каждого SMG хранится строго в неизменённом виде."
    ),
    group_order=23,
    fields=(
        SettingFieldSpec(
            key=SMG_SOURCES_SETTING_KEY,
            label="Шлюзы SMG-1016M",
            type="items_list",
            section=_SOURCES_SECTION,
            section_description=(
                "Укажите каждый шлюз Eltex SMG-1016M, отправляющий CDR на FTP-сервер. "
                "Определение шлюза при загрузке файла выполняется по 1-му столбцу CDR "
                "(«Отличительный признак»). Время звонков никогда не изменяется и не сдвигается."
            ),
            description=(
                "Если по FTP поступит файл с неизвестным отличительным признаком, он сохранится "
                "в «Журнале FTP-файлов» со статусом unknown_source и загрузится после добавления "
                "источника в этот список."
            ),
            add_button_label="Добавить узел связи SMG",
            empty_list_text=(
                "Источники SMG-1016M не настроены. Нажмите «+ Добавить узел связи SMG», "
                "чтобы указать узел связи, адрес, отличительный признак и часовой пояс."
            ),
            list_columns=(
                SettingListColumnSpec(
                    key="node_name",
                    label="Узел связи",
                    type="text",
                    placeholder="Напр.: Новосибирск",
                    required=True,
                    unique=True,
                    unique_case_insensitive=True,
                    width="1.2fr",
                ),
                SettingListColumnSpec(
                    key="address",
                    label="Адрес",
                    type="text",
                    placeholder="192.0.2.10",
                    required=True,
                    width="1.05fr",
                ),
                SettingListColumnSpec(
                    key="marker",
                    label="Отличительный признак",
                    type="text",
                    placeholder="SMG-NSK-01",
                    required=True,
                    unique=True,
                    width="1.1fr",
                ),
                SettingListColumnSpec(
                    key="timezone",
                    label="Часовой пояс",
                    type="select",
                    required=True,
                    default="Europe/Moscow",
                    options=SMG_TIMEZONE_OPTIONS,
                    width="1.35fr",
                ),
            ),
        ),
        SettingFieldSpec(
            key="ftp_enabled",
            label="Включить приём файлов по FTP",
            type="boolean",
            default=False,
            description=(
                "Активирует учётную запись FTP для приёма CDR-файлов от шлюзов SMG-1016M "
                "на общем FTP-сервере проекта (порт 2233, пассивный режим PASV, изолированный каталог)."
            ),
            section=_FTP_SECTION,
            section_description=(
                "Учётные данные и ограничения доступа для приёма CDR-файлов от SMG-1016M "
                "(порт 2233, пассивный диапазон 30000–30019, обычный FTP). "
                "Логин должен отличаться от логина «Трафик РТУ». "
                "После изменения параметров нажмите «Сохранить», затем проверьте работу сервера."
            ),
            layout="checkbox_inline",
        ),
        SettingFieldSpec(
            key="ftp_login",
            label="Логин FTP для SMG",
            type="text",
            placeholder="smg_cdr",
            description="Отдельное имя пользователя FTP, указываемое в настройках выгрузки CDR на шлюзах SMG-1016M.",
            section=_FTP_SECTION,
        ),
        SettingFieldSpec(
            key="ftp_password",
            label="Пароль FTP для SMG",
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
                "Виртуальный путь внутри изолированного каталога SMG на FTP-сервере "
                "(например, / или /cdr). Создаётся автоматически."
            ),
            section=_FTP_SECTION,
        ),
        SettingFieldSpec(
            key="ftp_allowed_ips",
            label="Разрешённые IP / CIDR (белый список)",
            type="text",
            placeholder="Например: 192.0.2.10, 198.51.100.20/32",
            description=(
                "IP-адреса или подсети шлюзов SMG-1016M через запятую. "
                "Если пусто — подключения разрешены с любых IP (для прода рекомендуется указать IP шлюзов)."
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
            description="Символ-разделитель полей в CDR-файлах SMG-1016M (по умолчанию «;»).",
            section=_CSV_SECTION,
            section_description=(
                "Настройки парсера принимаемых CDR-файлов Eltex SMG-1016M (ECSS-10). "
                "Служебная строка «SMG1016... File started at...» распознаётся автоматически; "
                "колонки определяются по строке заголовков."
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
            description="Кодировка текстовых CDR-файлов, выгружаемых SMG-1016M.",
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
                "(записи в БД и файлы со статусом unknown_source не удаляются)."
            ),
            section=_CSV_SECTION,
        ),
        SettingFieldSpec(
            key="syslog_enabled",
            label="Включить приём Syslog (UDP)",
            type="boolean",
            default=False,
            description=(
                "Активирует приём всех трёх потоков Syslog (Трассировки, История конфигурации, Доступ) "
                "от шлюзов Eltex SMG-1016M на единый UDP-порт 5514. Принимаются данные строго от шлюзов, "
                "добавленных в список «Шлюзы SMG-1016M» (по совпадению IP-адреса); все пакеты с "
                "недобавленных адресов полностью игнорируются и не сохраняются."
            ),
            section=_SYSLOG_SECTION,
            section_description=(
                "Параметры встроенного UDP Syslog-приёмника (порт 5514/udp, буфер 32 МБ). "
                "Входящие данные сохраняются в полном объёме в 10-минутные блоки (.log для текущего блока, "
                ".log.gz для закрытых, хранение бессрочно), а также индексируются в БД для анализа "
                "и извлечения АнтиФрод RADIUS-данных для раздела «Детализация»."
            ),
            layout="checkbox_inline",
        ),
        SettingFieldSpec(
            key="syslog_allowed_ips",
            label="Разрешённые IP / CIDR для Syslog",
            type="text",
            placeholder="Например: 192.0.2.10, 198.51.100.20/32",
            description=(
                "Дополнительный белый список IP-адресов или подсетей через запятую. "
                "Даже если поле пустое, приёмник обрабатывает данные ТОЛЬКО с IP-адресов шлюзов, "
                "добавленных в список «Шлюзы SMG-1016M»; пакеты с любых остальных IP полностью "
                "игнорируются и не сохраняются."
            ),
            section=_SYSLOG_SECTION,
        ),
        SettingFieldSpec(
            key="syslog_db_retention_days",
            label="Срок хранения индекса Syslog в БД (дней)",
            type="number",
            default=DEFAULT_SYSLOG_DB_RETENTION_DAYS,
            min_value=MIN_SYSLOG_DB_RETENTION_DAYS,
            max_value=MAX_SYSLOG_DB_RETENTION_DAYS,
            step=1,
            description=(
                "Сколько дней хранить проиндексированные события Syslog в таблице БД (по умолчанию 7 дней). "
                "Сжатые 10-минутные архивы на диске и структурированные данные Антифрода хранятся бессрочно."
            ),
            section=_SYSLOG_SECTION,
        ),
        SettingFieldSpec(
            key=SMG_ANTIFRAUD_SERVERS_SETTING_KEY,
            label="RADIUS-серверы АнтиФрод",
            type="items_list",
            section=_ANTIFRAUD_SERVERS_SECTION,
            section_description=(
                "Сопоставление IP-адресов RADIUS-серверов АнтиФрод с человекочитаемыми названиями "
                "(например, Dev Callhose, Prod Callhose, Parking) и колонками задержек ответа "
                "(«Dev AF», «Prod AF», «Parking») в разделе «Трафик SMG → Детализация» и в карточке АнтиФрод."
            ),
            description=(
                "При последовательном опросе нескольких серверов (failover / повторы) названия из этого списка "
                "отображаются в сводке цепочки опросов, а миллисекунды ответов разносятся по колонкам задержек. "
                "Неизвестные IP отображаются как адрес без названия."
            ),
            add_button_label="Добавить сервер АнтиФрод",
            empty_list_text=(
                "Серверы АнтиФрод не настроены. Нажмите «+ Добавить сервер АнтиФрод», "
                "чтобы задать название, IP-адрес и колонку задержки."
            ),
            list_columns=(
                SettingListColumnSpec(
                    key="name",
                    label="Название сервера",
                    type="text",
                    placeholder="Напр.: Dev Callhose",
                    required=True,
                    unique=True,
                    unique_case_insensitive=True,
                    width="1.35fr",
                ),
                SettingListColumnSpec(
                    key="address",
                    label="IP-адрес",
                    type="text",
                    placeholder="198.51.100.10",
                    required=True,
                    unique=True,
                    width="1.15fr",
                ),
                SettingListColumnSpec(
                    key="role",
                    label="Колонка задержки",
                    type="select",
                    required=True,
                    default="other",
                    options=ANTIFRAUD_SERVER_ROLE_OPTIONS,
                    width="1.1fr",
                ),
            ),
        ),
        SettingFieldSpec(
            key="parking_ssh_enabled",
            label="Включить чтение логов паркинга по SSH",
            type="boolean",
            default=False,
            description=(
                "Активирует строго read-only чтение файла логов АнтиФрод-сервера Parking по SSH/SFTP "
                "раз в минуту. При первой загрузке файл читается с текущего времени (UTC) без выгрузки истории."
            ),
            section=_PARKING_SSH_SECTION,
            section_description=(
                "Учётные данные SSH (пользователь + приватный ключ с паролем) и путь к файлу логов "
                "на сервере паркинга АнтиФрод. Подключение работает строго в режиме чтения через SFTP "
                "без выполнения удалённых команд и без записи на сервер."
            ),
            layout="checkbox_inline",
        ),
        SettingFieldSpec(
            key="parking_ssh_host",
            label="Сервер паркинга (IP / хост)",
            type="text",
            placeholder="203.0.113.10",
            description="IP-адрес или доменное имя сервера, на котором находится файл логов АнтиФрод Parking.",
            section=_PARKING_SSH_SECTION,
            affects_section_secrets=True,
        ),
        SettingFieldSpec(
            key="parking_ssh_port",
            label="Порт SSH",
            type="number",
            default=DEFAULT_PARKING_SSH_PORT,
            min_value=1,
            max_value=65535,
            step=1,
            description="TCP-порт SSH-сервера (по умолчанию 22).",
            section=_PARKING_SSH_SECTION,
            affects_section_secrets=True,
        ),
        SettingFieldSpec(
            key="parking_ssh_user",
            label="Пользователь SSH",
            type="text",
            placeholder="parking_ro",
            description="Имя пользователя SSH с правами только на чтение файла логов.",
            section=_PARKING_SSH_SECTION,
        ),
        SettingFieldSpec(
            key="parking_ssh_private_key",
            label="Приватный SSH-ключ",
            type="textarea",
            secret=True,
            placeholder="-----BEGIN OPENSSH PRIVATE KEY-----\n...\n-----END OPENSSH PRIVATE KEY-----",
            description=(
                "Приватный ключ в формате OpenSSH или PEM (хранится в зашифрованном виде, "
                "никогда не отдаётся в браузер и не записывается на диск контейнера)."
            ),
            section=_PARKING_SSH_SECTION,
        ),
        SettingFieldSpec(
            key="parking_ssh_key_passphrase",
            label="Пароль к SSH-ключу (passphrase)",
            type="password",
            secret=True,
            placeholder="Введите пароль к приватному ключу",
            description="Кодовая фраза для расшифровки приватного SSH-ключа (хранится в зашифрованном виде).",
            section=_PARKING_SSH_SECTION,
        ),
        SettingFieldSpec(
            key="parking_log_path",
            label="Путь к файлу логов на сервере",
            type="text",
            placeholder="/var/log/parking/antifraud.log",
            description="Абсолютный путь к файлу логов АнтиФрод-сервера Parking на удалённом сервере.",
            section=_PARKING_SSH_SECTION,
        ),
    ),
    connection_tests=(
        ConnectionTestSpec(
            id="smg_cdr_ftp_selfcheck",
            section=_FTP_SECTION,
            handler=check_smg_cdr_ftp_connection,
            label="Проверить FTP-сервер",
            description=(
                "Подключается к встроенному FTP-серверу на порту 2233 с учётными данными SMG "
                "и проверяет пассивный режим (PASV) и доступность каталога выгрузки."
            ),
        ),
        ConnectionTestSpec(
            id="smg_syslog_selfcheck",
            section=_SYSLOG_SECTION,
            handler=check_smg_syslog_receiver_connection,
            label="Проверить Syslog-приёмник",
            description=(
                "Проверяет статус контейнера finenumbers-oss-syslog, активность UDP-сокета "
                "на порту 5514, размер приёмного буфера и статистику принятых пакетов."
            ),
        ),
        ConnectionTestSpec(
            id="smg_parking_ssh_selfcheck",
            section=_PARKING_SSH_SECTION,
            handler=check_smg_parking_ssh_connection,
            label="Проверить SSH и файл лога",
            description=(
                "Подключается к серверу паркинга по SSH/SFTP (строго чтение) и проверяет "
                "доступность и размер указанного файла логов."
            ),
        ),
    ),
    custom_validator=validate_smg_group_settings,
    after_save_hook=sync_smg_sources_after_save,
)
