from __future__ import annotations

import asyncio
import ftplib
import ipaddress
import re
import socket
from dataclasses import dataclass, field
from typing import Mapping

from app.config import settings
from app.core.block_contract import ConnectionTestResult

RTU_CDR_GROUP_ID = "rtu_cdr"

_PASV_RE = re.compile(r"\((\d+),(\d+),(\d+),(\d+),(\d+),(\d+)\)")
_VALID_DELIMITERS = frozenset({";", ",", "\t", "auto"})
_VALID_QUOTECHARS = frozenset({'"', "'", "none"})
_VALID_ENCODINGS = frozenset({"auto", "utf-8", "cp1251"})


class RtuCdrConfigError(ValueError):
    """Raised when RTU CDR FTP receiver or CSV settings are invalid."""


@dataclass(frozen=True, slots=True)
class FtpRuntimeConfig:
    enabled: bool
    login: str
    password: str = field(repr=False)
    upload_dir: str
    allowed_networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]
    passive_host: str


@dataclass(frozen=True, slots=True)
class CsvParseOptions:
    delimiter: str = ";"
    quotechar: str = '"'
    encoding: str = "auto"
    retention_days: int = 30


def _parse_bool(raw: str | None, *, default: bool = False) -> bool:
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def normalize_ftp_upload_dir(raw: str | None) -> str:
    """Normalize virtual FTP upload directory path inside the chroot."""
    cleaned = (raw or "").strip().replace("\\", "/")
    if not cleaned or cleaned == "/":
        return "/"
    parts = [p for p in cleaned.split("/") if p]
    for part in parts:
        if part in (".", "..") or "\x00" in part:
            raise RtuCdrConfigError(
                f"Недопустимый каталог выгрузки FTP: {raw!r} (относительные переходы запрещены)."
            )
    return "/" + "/".join(parts)


def parse_allowed_networks(
    raw: str | None,
) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Parse comma/semicolon/whitespace-separated list of IP addresses or CIDR ranges."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return ()
    tokens = [tok.strip() for tok in re.split(r"[\s,;]+", cleaned) if tok.strip()]
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for tok in tokens:
        try:
            net = ipaddress.ip_network(tok, strict=False)
        except ValueError as exc:
            raise RtuCdrConfigError(
                f"Некорректный IP или CIDR в белом списке FTP: {tok!r}"
            ) from exc
        if net not in networks:
            networks.append(net)
    return tuple(networks)


def resolve_ipv4_for_pasv(host_or_ip: str | None) -> str | None:
    """Resolve an IPv4 address for RFC 959 PASV masquerade_address (returns None if blank/unresolvable)."""
    cleaned = (host_or_ip or "").strip()
    if not cleaned:
        return None
    try:
        ip_obj = ipaddress.ip_address(cleaned)
        if isinstance(ip_obj, ipaddress.IPv4Address):
            return str(ip_obj)
        if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
            return str(ip_obj.ipv4_mapped)
        return None
    except ValueError:
        pass
    try:
        return socket.gethostbyname(cleaned)
    except OSError:
        return None


def parse_ftp_runtime_settings(
    raw_settings: Mapping[str, str],
    *,
    default_passive_host: str | None = None,
) -> FtpRuntimeConfig:
    enabled = _parse_bool(raw_settings.get("ftp_enabled"), default=False)
    login = (raw_settings.get("ftp_login") or "").strip()
    password = raw_settings.get("ftp_password") or ""
    upload_dir = normalize_ftp_upload_dir(raw_settings.get("ftp_upload_dir"))
    allowed_networks = parse_allowed_networks(raw_settings.get("ftp_allowed_ips"))
    passive_host = (raw_settings.get("ftp_passive_host") or "").strip()
    if not passive_host:
        passive_host = (
            default_passive_host
            if default_passive_host is not None
            else settings.oss_ftp_public_host
        ).strip()
    return FtpRuntimeConfig(
        enabled=enabled,
        login=login,
        password=password,
        upload_dir=upload_dir,
        allowed_networks=allowed_networks,
        passive_host=passive_host,
    )


def parse_csv_options(raw_settings: Mapping[str, str]) -> CsvParseOptions:
    delim = (raw_settings.get("cdr_delimiter") or ";")
    if delim == "\\t":
        delim = "\t"
    if delim not in _VALID_DELIMITERS:
        delim = ";"

    quotechar = (raw_settings.get("cdr_quotechar") or '"').strip()
    if quotechar not in _VALID_QUOTECHARS:
        quotechar = '"'

    encoding = (raw_settings.get("cdr_encoding") or "auto").strip().lower()
    if encoding not in _VALID_ENCODINGS:
        encoding = "auto"

    raw_ret = (raw_settings.get("cdr_file_retention_days") or "").strip()
    retention_days = 30
    if raw_ret:
        try:
            retention_days = max(1, min(3650, int(float(raw_ret))))
        except ValueError:
            retention_days = 30

    return CsvParseOptions(
        delimiter=delim,
        quotechar=quotechar,
        encoding=encoding,
        retention_days=retention_days,
    )


def _run_ftp_selfcheck_sync(
    *,
    host: str,
    port: int,
    login: str,
    password: str,
    upload_dir: str,
    timeout: float = 8.0,
) -> ConnectionTestResult:
    ftp = ftplib.FTP()
    try:
        banner = ftp.connect(host=host, port=port, timeout=timeout)
        ftp.login(user=login, passwd=password)
        pasv_reply = ftp.sendcmd("PASV")
        pasv_match = _PASV_RE.search(pasv_reply)
        pasv_ip = None
        pasv_port = None
        if pasv_match:
            h1, h2, h3, h4, p1, p2 = (int(g) for g in pasv_match.groups())
            pasv_ip = f"{h1}.{h2}.{h3}.{h4}"
            pasv_port = (p1 << 8) + p2
        if upload_dir and upload_dir != "/":
            ftp.cwd(upload_dir)
        pwd = ftp.pwd()
        try:
            ftp.quit()
        except Exception:
            ftp.close()
        pasv_note = (
            f", PASV {pasv_ip}:{pasv_port}"
            if pasv_ip and pasv_port
            else ", PASV OK"
        )
        return ConnectionTestResult(
            ok=True,
            message=(
                f"FTP-сервер активен (порт {port}{pasv_note}, каталог {pwd}). "
                "Готов к приёму CDR-файлов от РТУ в пассивном режиме."
            ),
            details={
                "host": host,
                "port": port,
                "pasv_ip": pasv_ip,
                "pasv_port": pasv_port,
                "pasv_range": f"{settings.oss_ftp_pasv_min}-{settings.oss_ftp_pasv_max}",
                "pwd": pwd,
                "banner": banner.strip(),
            },
        )
    except ftplib.error_perm as exc:
        msg = str(exc).strip()
        if msg.startswith("530"):
            return ConnectionTestResult(
                ok=False,
                message=(
                    "FTP-сервер доступен, но учётные данные отклонены (530). "
                    "Если вы только что включили приём или изменили логин/пароль — "
                    "сначала нажмите «Сохранить», затем повторите проверку."
                ),
            )
        return ConnectionTestResult(
            ok=False,
            message=f"FTP-сервер отклонил команду: {msg}",
        )
    except (OSError, ftplib.all_errors) as exc:
        return ConnectionTestResult(
            ok=False,
            message=(
                f"Не удалось подключиться к принимающему FTP-серверу ({host}:{port}): {exc}. "
                "Проверьте, что контейнер finenumbers-oss-ftp запущен."
            ),
        )
    finally:
        try:
            ftp.close()
        except Exception:
            pass


async def check_rtu_cdr_ftp_connection(
    effective_settings: dict[str, str],
    *,
    host: str | None = None,
    port: int | None = None,
) -> ConnectionTestResult:
    """Validate FTP receiver settings and perform a live passive-mode self-check."""
    try:
        cfg = parse_ftp_runtime_settings(effective_settings)
    except RtuCdrConfigError as exc:
        return ConnectionTestResult(ok=False, message=str(exc))

    if not cfg.enabled:
        return ConnectionTestResult(
            ok=False,
            message="Приём файлов по FTP выключен. Включите «Включить приём файлов по FTP» и сохраните настройки.",
        )

    missing: list[str] = []
    if not cfg.login:
        missing.append("Логин FTP")
    if not cfg.password:
        missing.append("Пароль FTP")
    if missing:
        return ConnectionTestResult(
            ok=False,
            message=f"Не заполнены обязательные поля: {', '.join(missing)}.",
        )

    target_host = host or settings.oss_ftp_internal_host
    target_port = port if port is not None else settings.oss_ftp_port
    return await asyncio.to_thread(
        _run_ftp_selfcheck_sync,
        host=target_host,
        port=target_port,
        login=cfg.login,
        password=cfg.password,
        upload_dir=cfg.upload_dir,
    )
