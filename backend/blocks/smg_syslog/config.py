from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Mapping

import asyncpg

from app.config import settings
from app.core.block_contract import ConnectionTestResult
from app.core.settings_store import SettingsValidationError

SMG_SYSLOG_BLOCK_ID = "smg_syslog"
SMG_CDR_GROUP_ID = "smg_cdr"
SMG_ANTIFRAUD_SERVERS_SETTING_KEY = "antifraud_servers"
DEFAULT_SYSLOG_DB_RETENTION_DAYS = 7
MIN_SYSLOG_DB_RETENTION_DAYS = 1
MAX_SYSLOG_DB_RETENTION_DAYS = 3650

ANTIFRAUD_SERVER_ROLE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("dev", "Dev AF"),
    ("prod", "Prod AF"),
    ("parking", "Parking"),
    ("other", "Без колонки"),
)

_VALID_AF_SERVER_ROLES: frozenset[str] = frozenset(r for r, _ in ANTIFRAUD_SERVER_ROLE_OPTIONS)


@dataclass(frozen=True, slots=True)
class AntiFraudServerConfig:
    name: str
    address: str
    role: str = "other"
    sort_order: int = 0


def normalize_radius_server_ip(raw: str | None) -> str:
    """Extract normalized bare IP/host (no `:port`, `,port,group`, or IPv4-mapped `::ffff:` prefix)."""
    if not raw:
        return ""
    text = str(raw).strip()
    if not text:
        return ""
    # Eltex SMG-1016M CDR `rejecting_radius_server` uses comma-separated `<IP>,<PORT>,<GROUP>` format
    if "," in text:
        text = text.split(",", 1)[0].strip()
    if text.startswith("["):
        end_bracket = text.find("]")
        if end_bracket > 1:
            text = text[1:end_bracket].strip()
    else:
        # Strip trailing `:port` (and optional `:secret`) for IPv4 or hostname
        if text.count(":") == 1:
            host_part, port_part = text.rsplit(":", 1)
            if port_part.isdigit():
                text = host_part.strip()
        elif text.count(":") >= 2 and not text.startswith("::"):
            # Could be IPv4:port:secret or IPv6
            parts = text.split(":")
            if len(parts) >= 3 and parts[1].isdigit() and "." in parts[0]:
                text = parts[0].strip()
    if text.lower().startswith("::ffff:"):
        text = text[7:]
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return text.lower()


def parse_antifraud_servers(
    raw_settings: Mapping[str, Any],
    *,
    strict: bool = False,
) -> tuple[AntiFraudServerConfig, ...]:
    """Parse configured AntiFraud RADIUS server directory from `antifraud_servers` JSON setting."""
    raw_json = str(raw_settings.get(SMG_ANTIFRAUD_SERVERS_SETTING_KEY) or "").strip()
    if not raw_json:
        return ()
    try:
        items = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        if strict:
            raise SettingsValidationError("Некорректный формат списка серверов АнтиФрод.") from exc
        return ()
    if not isinstance(items, list):
        if strict:
            raise SettingsValidationError("Список серверов АнтиФрод должен быть массивом.")
        return ()

    result: list[AntiFraudServerConfig] = []
    seen_addrs: set[str] = set()
    seen_names: set[str] = set()
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        raw_addr = str(item.get("address") or "").strip()
        role = str(item.get("role") or "other").strip().lower() or "other"
        if not name or not raw_addr:
            if strict:
                raise SettingsValidationError(
                    f"В сервере АнтиФрод #{idx} необходимо заполнить название и IP-адрес."
                )
            continue
        addr = normalize_radius_server_ip(raw_addr)
        if not addr:
            if strict:
                raise SettingsValidationError(
                    f"В сервере АнтиФрод #{idx} указан некорректный адрес: {raw_addr!r}."
                )
            continue
        if role not in _VALID_AF_SERVER_ROLES:
            if strict:
                raise SettingsValidationError(
                    f"В сервере АнтиФрод #{idx} указана неизвестная роль колонки задержки: {role!r}."
                )
            role = "other"
        if addr in seen_addrs:
            if strict:
                raise SettingsValidationError(
                    f"IP-адрес сервера АнтиФрод {addr} указан более одного раза."
                )
            continue
        if name.lower() in seen_names:
            if strict:
                raise SettingsValidationError(
                    f"Название сервера АнтиФрод «{name}» указано более одного раза."
                )
            continue
        seen_addrs.add(addr)
        seen_names.add(name.lower())
        result.append(
            AntiFraudServerConfig(
                name=name,
                address=addr,
                role=role,
                sort_order=idx - 1,
            )
        )
    return tuple(result)


async def sync_antifraud_servers_table_in_tx(
    conn: asyncpg.Connection,
    servers: tuple[AntiFraudServerConfig, ...],
) -> tuple[bool, bool]:
    """Sync `block_smg_syslog.antifraud_servers` with configured settings inside an active transaction.

    Returns `(any_changed, roles_changed)` so callers can avoid unnecessary writes and only
    schedule background CDR delay recalculation when the `{ip -> role}` mapping changed.
    """
    has_table = await conn.fetchval(
        "SELECT to_regclass('block_smg_syslog.antifraud_servers') IS NOT NULL"
    )
    if not has_table:
        return False, False

    existing_rows = await conn.fetch(
        """
        SELECT server_name, address, role, sort_order
        FROM block_smg_syslog.antifraud_servers
        ORDER BY sort_order ASC, server_name ASC
        """
    )
    existing_full = [
        (
            str(r["server_name"]),
            normalize_radius_server_ip(r["address"]),
            str(r["role"] or "other").strip().lower(),
            int(r["sort_order"] or 0),
        )
        for r in existing_rows
    ]
    next_full = [(s.name, s.address, s.role, s.sort_order) for s in servers]

    existing_roles = {addr: role for _name, addr, role, _ord in existing_full if addr}
    next_roles = {s.address: s.role for s in servers if s.address}

    any_changed = existing_full != next_full
    roles_changed = existing_roles != next_roles

    if not any_changed:
        return False, False

    await conn.execute("DELETE FROM block_smg_syslog.antifraud_servers")
    if servers:
        await conn.executemany(
            """
            INSERT INTO block_smg_syslog.antifraud_servers (
                server_name, address, role, sort_order, updated_at
            )
            VALUES ($1, $2, $3, $4, NOW())
            """,
            next_full,
        )
    return True, roles_changed


async def load_active_antifraud_delay_roles(pool: asyncpg.Pool) -> frozenset[str]:
    """Return configured AntiFraud server roles that require a delay column (`dev` / `prod` / `parking`)."""
    async with pool.acquire() as conn:
        has_table = await conn.fetchval(
            "SELECT to_regclass('block_smg_syslog.antifraud_servers') IS NOT NULL"
        )
        if not has_table:
            return frozenset()
        rows = await conn.fetch(
            """
            SELECT DISTINCT lower(btrim(role)) AS role
            FROM block_smg_syslog.antifraud_servers
            WHERE role IS NOT NULL
              AND lower(btrim(role)) IN ('dev', 'prod', 'parking')
            """
        )
    return frozenset(str(r["role"]) for r in rows if r["role"])


async def load_antifraud_servers_by_ip(
    conn: asyncpg.Connection,
) -> dict[str, AntiFraudServerConfig]:
    """Load configured AntiFraud RADIUS servers keyed by normalized bare IP."""
    has_table = await conn.fetchval(
        "SELECT to_regclass('block_smg_syslog.antifraud_servers') IS NOT NULL"
    )
    if not has_table:
        return {}
    rows = await conn.fetch(
        """
        SELECT server_name, address, role, sort_order
        FROM block_smg_syslog.antifraud_servers
        ORDER BY sort_order ASC, server_name ASC
        """
    )
    out: dict[str, AntiFraudServerConfig] = {}
    for r in rows:
        addr = normalize_radius_server_ip(r["address"])
        if not addr:
            continue
        out[addr] = AntiFraudServerConfig(
            name=str(r["server_name"]),
            address=addr,
            role=str(r["role"] or "other").strip().lower(),
            sort_order=int(r["sort_order"] or 0),
        )
    return out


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
