from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Mapping

from app.config import settings
from app.core.block_contract import ConnectionTestResult
from app.core.settings_store import SettingsValidationError

SMG_SYSLOG_BLOCK_ID = "smg_syslog"
SMG_CDR_GROUP_ID = "smg_cdr"
DEFAULT_SYSLOG_DB_RETENTION_DAYS = 90
MIN_SYSLOG_DB_RETENTION_DAYS = 1
MAX_SYSLOG_DB_RETENTION_DAYS = 3650


@dataclass(frozen=True, slots=True)
class SyslogRuntimeConfig:
    enabled: bool = False
    allowed_ips: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()
    db_retention_days: int = DEFAULT_SYSLOG_DB_RETENTION_DAYS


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


def parse_syslog_runtime_settings(raw_settings: Mapping[str, Any]) -> SyslogRuntimeConfig:
    """Validate and parse Syslog receiver settings stored in `smg_cdr` group settings."""
    enabled = _parse_bool(raw_settings.get("syslog_enabled"), default=False)

    raw_ips = str(raw_settings.get("syslog_allowed_ips") or "").strip()
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    if raw_ips:
        for tok in re.split(r"[\s,;]+", raw_ips):
            cleaned_tok = tok.strip()
            if not cleaned_tok:
                continue
            try:
                networks.append(ipaddress.ip_network(cleaned_tok, strict=False))
            except ValueError as exc:
                raise SettingsValidationError(
                    f"Некорректный IP или CIDR в белом списке Syslog: {cleaned_tok!r}"
                ) from exc
    allowed_ips = tuple(networks)

    raw_ret = str(raw_settings.get("syslog_db_retention_days") or "").strip()
    if not raw_ret:
        retention_days = DEFAULT_SYSLOG_DB_RETENTION_DAYS
    else:
        try:
            retention_days = int(raw_ret)
        except ValueError as exc:
            raise SettingsValidationError(
                "Срок хранения индекса Syslog в БД должен быть целым числом (дней)."
            ) from exc
        if retention_days < MIN_SYSLOG_DB_RETENTION_DAYS or retention_days > MAX_SYSLOG_DB_RETENTION_DAYS:
            raise SettingsValidationError(
                f"Срок хранения индекса Syslog в БД должен быть в диапазоне "
                f"от {MIN_SYSLOG_DB_RETENTION_DAYS} до {MAX_SYSLOG_DB_RETENTION_DAYS} дней."
            )

    return SyslogRuntimeConfig(
        enabled=enabled,
        allowed_ips=allowed_ips,
        db_retention_days=retention_days,
    )


def _fetch_syslog_health_sync(host: str, health_port: int) -> dict[str, Any]:
    url = f"http://{host}:{health_port}/healthz"
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=4.0) as resp:
        body = resp.read().decode("utf-8", errors="replace")
        return json.loads(body)


async def check_smg_syslog_receiver_connection(
    effective_settings: dict[str, str],
    *,
    host: str | None = None,
    health_port: int | None = None,
) -> ConnectionTestResult:
    """Validate SMG Syslog settings and perform a live health check of the UDP receiver container."""
    try:
        cfg = parse_syslog_runtime_settings(effective_settings)
    except SettingsValidationError as exc:
        return ConnectionTestResult(ok=False, message=str(exc))

    target_host = host or settings.oss_syslog_internal_host
    target_health_port = health_port if health_port is not None else settings.oss_syslog_health_port
    udp_port = settings.oss_syslog_port

    try:
        info = await asyncio.to_thread(_fetch_syslog_health_sync, target_host, target_health_port)
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
        return ConnectionTestResult(
            ok=False,
            message=(
                f"Не удалось связаться с сервисом Syslog ({target_host}:{target_health_port}): {exc}. "
                "Убедитесь, что контейнер finenumbers-oss-syslog запущен."
            ),
        )

    listening = bool(info.get("listening"))
    actual_port = info.get("udp_port", udp_port)
    received = int(info.get("packets_received") or 0)
    active_slots = int(info.get("active_slots") or 0)
    configured_sources = int(info.get("configured_sources") or 0)
    dropped_unknown = int(info.get("dropped_unknown_source") or 0)
    rcvbuf = int(info.get("recv_buffer_bytes") or 0)

    if not listening:
        return ConnectionTestResult(
            ok=False,
            message="Сервис Syslog запущен, но UDP-сокет не активен.",
            details=info,
        )

    if not cfg.enabled:
        return ConnectionTestResult(
            ok=False,
            message=(
                f"UDP-приёмник слушает порт {actual_port}/udp, но приём Syslog выключен в настройках. "
                "Включите «Включить приём Syslog (UDP)» и нажмите «Сохранить»."
            ),
            details=info,
        )

    buf_mb = round(rcvbuf / (1024 * 1024), 1) if rcvbuf > 0 else 0.0
    buf_note = f", SO_RCVBUF {buf_mb} МБ" if buf_mb > 0 else ""
    unknown_note = (
        f", проигнорировано с неизвестных IP: {dropped_unknown}"
        if dropped_unknown > 0
        else ""
    )
    sources_note = (
        " Внимание: не добавлено ни одного узла SMG — все входящие пакеты игнорируются."
        if configured_sources == 0
        else ""
    )
    return ConnectionTestResult(
        ok=True,
        message=(
            f"Syslog-приёмник активен (порт {actual_port}/udp{buf_note}). "
            f"Настроено узлов SMG: {configured_sources}, принято пакетов: {received}, "
            f"активных 10-мин блоков: {active_slots}{unknown_note}.{sources_note}"
        ),
        details=info,
    )
