from __future__ import annotations

import asyncio
import stat
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Callable, Mapping

import asyncssh

from app.core.block_contract import ConnectionTestResult
from app.core.settings_store import SettingsValidationError

SMG_PARKING_BLOCK_ID = "smg_parking"
SMG_CDR_GROUP_ID = "smg_cdr"

DEFAULT_PARKING_SSH_PORT = 22
PARKING_SSH_CONNECT_TIMEOUT_SECONDS = 10.0
PARKING_SSH_LOGIN_TIMEOUT_SECONDS = 10.0
PARKING_HEAD_FINGERPRINT_BYTES = 4096
PARKING_MAX_BYTES_PER_SYNC = 16 * 1024 * 1024  # 16 MiB per 1-minute cycle
PARKING_READ_CHUNK_BYTES = 262_144  # 256 KiB streaming chunk

# Strict read-only SFTP allowlist for Parking log access.
# NEVER execute remote shell commands or open files in write/append mode.
ALLOWED_SFTP_OPEN_MODE = "rb"


@dataclass(frozen=True, slots=True)
class ParkingSshConfig:
    enabled: bool = False
    host: str = ""
    port: int = DEFAULT_PARKING_SSH_PORT
    username: str = ""
    private_key: str = ""
    passphrase: str = ""
    log_path: str = ""


def _parse_bool(raw: Any, *, default: bool = False) -> bool:
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return default
    s = str(raw).strip().lower()
    if s in ("1", "true", "yes", "on", "да"):
        return True
    if s in ("0", "false", "no", "off", "нет", ""):
        return False
    return default


def _has_control_or_whitespace(value: str) -> bool:
    return any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)


def parse_parking_ssh_key(private_key_pem: str, passphrase: str | None = None) -> asyncssh.SSHKey:
    """Parse an OpenSSH/PEM private key in memory (never written to disk)."""
    normalized = private_key_pem.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        raise SettingsValidationError("Не указан приватный SSH-ключ.")
    normalized = normalized + "\n"
    pwd = passphrase if passphrase else None
    try:
        return asyncssh.import_private_key(normalized, passphrase=pwd)
    except (asyncssh.KeyImportError, ValueError, TypeError) as exc:
        raise SettingsValidationError(
            "Не удалось прочитать или расшифровать приватный SSH-ключ. "
            "Проверьте формат ключа (OpenSSH / PEM) и пароль (passphrase) к ключу."
        ) from exc


def parse_parking_ssh_settings(
    raw_settings: Mapping[str, Any],
    *,
    strict: bool = False,
) -> ParkingSshConfig:
    """Validate and parse SSH read-only settings for AntiFraud Parking log ingestion."""
    enabled = _parse_bool(raw_settings.get("parking_ssh_enabled"), default=False)
    host = str(raw_settings.get("parking_ssh_host") or "").strip()
    username = str(raw_settings.get("parking_ssh_user") or "").strip()
    private_key = str(raw_settings.get("parking_ssh_private_key") or "").strip()
    passphrase = str(raw_settings.get("parking_ssh_key_passphrase") or "")
    log_path = str(raw_settings.get("parking_log_path") or "").strip()

    raw_port = str(raw_settings.get("parking_ssh_port") or "").strip()
    if not raw_port:
        port = DEFAULT_PARKING_SSH_PORT
    else:
        try:
            port = int(raw_port)
        except ValueError as exc:
            if strict:
                raise SettingsValidationError("Порт SSH сервера паркинга должен быть целым числом.") from exc
            port = DEFAULT_PARKING_SSH_PORT
        if port < 1 or port > 65535:
            if strict:
                raise SettingsValidationError("Порт SSH сервера паркинга должен быть в диапазоне 1–65535.")
            port = DEFAULT_PARKING_SSH_PORT

    if strict:
        if host and (_has_control_or_whitespace(host) or "/" in host or "@" in host):
            raise SettingsValidationError(
                "Некорректный адрес сервера паркинга: укажите только IP-адрес или доменное имя."
            )
        if username and _has_control_or_whitespace(username):
            raise SettingsValidationError(
                "Некорректное имя пользователя SSH: не должно содержать пробелов или управляющих символов."
            )
        if log_path:
            if any(ch in log_path for ch in ("\x00", "\r", "\n")):
                raise SettingsValidationError("Некорректный путь к файлу логов паркинга.")
            if not log_path.startswith("/"):
                raise SettingsValidationError(
                    "Путь к файлу логов паркинга должен быть абсолютным (начинаться с «/»)."
                )
            if "/../" in log_path or log_path.endswith("/.."):
                raise SettingsValidationError(
                    "Путь к файлу логов паркинга не должен содержать «..»."
                )
        if private_key:
            parse_parking_ssh_key(private_key, passphrase)
        if enabled:
            missing: list[str] = []
            if not host:
                missing.append("Сервер (IP / хост)")
            if not username:
                missing.append("Пользователь SSH")
            if not private_key:
                missing.append("Приватный SSH-ключ")
            if not log_path:
                missing.append("Путь к файлу логов")
            if missing:
                raise SettingsValidationError(
                    f"Для включения загрузки логов паркинга заполните поля: {', '.join(missing)}."
                )

    return ParkingSshConfig(
        enabled=enabled,
        host=host,
        port=port,
        username=username,
        private_key=private_key,
        passphrase=passphrase,
        log_path=log_path,
    )


@asynccontextmanager
async def open_parking_sftp_readonly(cfg: ParkingSshConfig) -> AsyncIterator[asyncssh.SFTPClient]:
    """Open a strictly read-only SSH/SFTP session using user + encrypted private key (no shell, no writes)."""
    pkey = parse_parking_ssh_key(cfg.private_key, cfg.passphrase)
    async with asyncssh.connect(
        host=cfg.host,
        port=cfg.port,
        username=cfg.username,
        client_keys=[pkey],
        preferred_auth=("publickey",),
        password=None,
        known_hosts=None,
        connect_timeout=PARKING_SSH_CONNECT_TIMEOUT_SECONDS,
        login_timeout=PARKING_SSH_LOGIN_TIMEOUT_SECONDS,
    ) as conn:
        async with conn.start_sftp_client() as sftp:
            yield sftp


def _format_bytes_ru(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} Б"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} КБ"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.2f} МБ"
    return f"{num_bytes / (1024 * 1024 * 1024):.2f} ГБ"


def _format_ssh_error(exc: Exception) -> str:
    """Return a clean user-facing SSH/SFTP error message without leaking secrets."""
    if isinstance(exc, asyncssh.PermissionDenied):
        return "SSH-сервер отклонил авторизацию: проверьте пользователя, приватный ключ и пароль (passphrase)."
    if isinstance(exc, asyncssh.SFTPNoSuchFile):
        return "Указанный файл логов не найден на сервере."
    if isinstance(exc, asyncssh.SFTPPermissionDenied):
        return "Нет прав на чтение указанного файла логов на сервере."
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return "Превышено время ожидания подключения к SSH-серверу."
    if isinstance(exc, OSError):
        return f"Сетевая ошибка подключения к SSH-серверу: {exc.strerror or exc}."
    return f"Ошибка SSH/SFTP: {type(exc).__name__}: {exc}"


async def check_smg_parking_ssh_connection(
    effective_settings: dict[str, str],
    *,
    sftp_opener: Callable[[ParkingSshConfig], Any] | None = None,
) -> ConnectionTestResult:
    """Strictly read-only SSH/SFTP connectivity and log-file readability check."""
    try:
        cfg = parse_parking_ssh_settings(effective_settings, strict=True)
    except SettingsValidationError as exc:
        return ConnectionTestResult(ok=False, message=str(exc))

    missing: list[str] = []
    if not cfg.host:
        missing.append("Сервер (IP / хост)")
    if not cfg.username:
        missing.append("Пользователь SSH")
    if not cfg.private_key:
        missing.append("Приватный SSH-ключ")
    if not cfg.log_path:
        missing.append("Путь к файлу логов")
    if missing:
        return ConnectionTestResult(
            ok=False,
            message=f"Не заполнены обязательные поля: {', '.join(missing)}.",
        )

    opener = sftp_opener or open_parking_sftp_readonly
    try:
        async with opener(cfg) as sftp:
            attrs = await sftp.stat(cfg.log_path)
            perms = getattr(attrs, "permissions", None)
            if perms is not None and not stat.S_ISREG(perms):
                return ConnectionTestResult(
                    ok=False,
                    message=f"Указанный путь {cfg.log_path!r} не является обычным файлом.",
                )
            file_size = int(getattr(attrs, "size", 0) or 0)
            mtime_raw = getattr(attrs, "mtime", None)
            mtime_iso = (
                datetime.fromtimestamp(float(mtime_raw), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
                if mtime_raw is not None
                else None
            )
            # Verify actual read permission via strictly read-only open ('rb') on a tiny tail slice
            probe_bytes = 0
            async with sftp.open(cfg.log_path, ALLOWED_SFTP_OPEN_MODE) as fh:
                if file_size > 0:
                    seek_pos = max(0, file_size - 4096)
                    await fh.seek(seek_pos)
                    sample = await fh.read(4096)
                    probe_bytes = len(sample) if sample else 0
    except SettingsValidationError as exc:
        return ConnectionTestResult(ok=False, message=str(exc))
    except Exception as exc:
        return ConnectionTestResult(ok=False, message=_format_ssh_error(exc))

    mtime_note = f", изменён: {mtime_iso}" if mtime_iso else ""
    disabled_note = (
        " Автозагрузка выключена — включите «Включить чтение логов паркинга по SSH» и сохраните."
        if not cfg.enabled
        else ""
    )
    return ConnectionTestResult(
        ok=True,
        message=(
            f"SSH/SFTP подключение успешно (строго чтение): {cfg.username}@{cfg.host}:{cfg.port}, "
            f"файл {cfg.log_path} доступен ({_format_bytes_ru(file_size)}{mtime_note}).{disabled_note}"
        ),
        details={
            "host": cfg.host,
            "port": cfg.port,
            "username": cfg.username,
            "log_path": cfg.log_path,
            "file_size": file_size,
            "mtime_utc": mtime_iso,
            "probe_bytes": probe_bytes,
            "read_only": True,
        },
    )
