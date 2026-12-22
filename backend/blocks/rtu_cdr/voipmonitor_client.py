from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import httpx

from app.core.block_contract import ConnectionTestResult
from app.core.settings_store import get_group_settings_raw
from blocks.rtu_cdr.ftp_config import RTU_CDR_GROUP_ID

VOIPMONITOR_API_SUFFIX = "/php/api.php"
VOIPMONITOR_GUI_SUFFIX = "/admin.php"

# Complete allowlist of strictly read-only HTTP API 2 tasks allowed against VoIPmonitor.
ALLOWED_VOIPMONITOR_TASKS: frozenset[str] = frozenset({"getVoipCalls", "listCdrIds"})

_FORBIDDEN_SSRF_HOSTNAMES: frozenset[str] = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata",
        "metadata.google.internal",
        "host.docker.internal",
        "gateway.docker.internal",
        "db",
        "backend",
        "web",
        "worker",
        "ftp",
    }
)
_ZERO_NETWORK_V4 = ipaddress.ip_network("0.0.0.0/8")
_CGNAT_NETWORK_V4 = ipaddress.ip_network("100.64.0.0/10")
_NAT64_NETWORK_V6 = ipaddress.ip_network("64:ff9b::/96")
_SITE_LOCAL_NETWORK_V6 = ipaddress.ip_network("fec0::/10")

_STRIP_URL_SUFFIXES: tuple[str, ...] = (
    "/php/api.php",
    "/php/model/sql.php",
    "/admin.php",
    "/index.php",
)


class VoipmonitorConfigError(RuntimeError):
    """Raised when VoIPmonitor API connection settings are missing or invalid."""


class VoipmonitorReadOnlyViolation(RuntimeError):
    """Raised whenever any code attempts a non-read-only task against VoIPmonitor API."""


class VoipmonitorApiError(RuntimeError):
    """Raised when VoIPmonitor HTTP API returns an unexpected HTTP error or error payload."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _parse_bool(raw: str | None, *, default: bool = True) -> bool:
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _parse_optional_sensor_id(raw: str | None) -> int | None:
    if raw is None or raw.strip() == "":
        return None
    text = raw.strip()
    try:
        val = int(float(text))
    except ValueError as exc:
        raise VoipmonitorConfigError(
            f"Некорректный ID сенсора VoIPmonitor ({text!r}): ожидается целое положительное число."
        ) from exc
    if val < 1 or val > 65535:
        raise VoipmonitorConfigError(
            f"ID сенсора VoIPmonitor ({val}) вне допустимого диапазона 1..65535."
        )
    return val


def _assert_allowed_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    host_label: str,
) -> None:
    """Block loopback, link-local/cloud metadata, unspecified, multicast, and reserved IPs.

    RFC1918 private networks (10/8, 172.16/12, 192.168/16) are permitted because self-hosted
    VoIPmonitor instances may reside in a private management network.
    """
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    if (
        ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
        or (isinstance(ip, ipaddress.IPv4Address) and (ip in _ZERO_NETWORK_V4 or ip in _CGNAT_NETWORK_V4))
        or (
            isinstance(ip, ipaddress.IPv6Address)
            and (ip in _NAT64_NETWORK_V6 or ip in _SITE_LOCAL_NETWORK_V6)
        )
    ):
        raise VoipmonitorConfigError(
            f"Адрес сервера VoIPmonitor ({host_label}) указывает на запрещённый сетевой диапазон "
            "(loopback / link-local / metadata / служебный адрес)."
        )


def normalize_voipmonitor_base_url(raw_url: str) -> str:
    """Normalize VoIPmonitor URL to its base GUI URL (e.g. `https://voipmon.example.com`)."""
    cleaned = raw_url.strip()
    if not cleaned:
        raise VoipmonitorConfigError(
            "Не указан URL веб-интерфейса VoIPmonitor в настройках блока «Трафик РТУ»."
        )

    if "://" not in cleaned:
        cleaned = f"https://{cleaned}"

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise VoipmonitorConfigError(
            "Некорректный URL VoIPmonitor: ожидается адрес вида https://voipmon.example.com или http://192.0.2.10"
        )
    if parsed.username or parsed.password:
        raise VoipmonitorConfigError(
            "Укажите логин и пароль VoIPmonitor в отдельных полях настроек, а не внутри URL."
        )

    try:
        port = parsed.port
    except ValueError as exc:
        raise VoipmonitorConfigError("Некорректный порт в URL VoIPmonitor.") from exc

    host = parsed.hostname.lower().rstrip(".")
    if not host or host in _FORBIDDEN_SSRF_HOSTNAMES or host.endswith(".localhost"):
        raise VoipmonitorConfigError(
            f"Запрещённый хост в URL VoIPmonitor ({host or raw_url}): "
            "обращения к локальным и служебным хостам заблокированы."
        )

    try:
        ip_literal = ipaddress.ip_address(host)
    except ValueError:
        ip_literal = None
    if ip_literal is not None:
        _assert_allowed_ip(ip_literal, host)

    path = parsed.path.rstrip("/")
    low_path = path.lower()
    for suffix in _STRIP_URL_SUFFIXES:
        if low_path.endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")
            break

    host_netloc = f"[{host}]" if ":" in host else host
    netloc = f"{host_netloc}:{port}" if port is not None else host_netloc
    return urlunsplit((scheme, netloc, path, "", ""))


async def validate_voipmonitor_url_target(url: str) -> str:
    """Resolve hostname via DNS and validate every returned IP against the SSRF deny-list."""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or host in _FORBIDDEN_SSRF_HOSTNAMES or host.endswith(".localhost"):
        raise VoipmonitorConfigError(f"Запрещённый хост в URL VoIPmonitor ({host}).")

    try:
        ip_literal = ipaddress.ip_address(host)
    except ValueError:
        ip_literal = None

    if ip_literal is not None:
        _assert_allowed_ip(ip_literal, host)
        return str(ip_literal)

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    loop = asyncio.get_running_loop()
    try:
        addr_infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise VoipmonitorConfigError(
            f"Не удалось разрешить DNS-имя хоста VoIPmonitor ({host}): {exc}"
        ) from exc

    resolved_ips: list[str] = []
    for _family, _socktype, _proto, _canonname, sockaddr in addr_infos:
        ip_str = str(sockaddr[0]).split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        _assert_allowed_ip(ip_obj, host)
        if ip_str not in resolved_ips:
            resolved_ips.append(ip_str)

    if not resolved_ips:
        raise VoipmonitorConfigError(
            f"DNS не вернул ни одного IP-адреса для хоста VoIPmonitor ({host})."
        )
    return resolved_ips[0]


def assert_read_only_voipmonitor_task(task: str) -> str:
    """Unconditionally enforce strictly read-only VoIPmonitor API tasks."""
    norm = task.strip()
    if norm not in ALLOWED_VOIPMONITOR_TASKS:
        raise VoipmonitorReadOnlyViolation(
            f"Задача VoIPmonitor API {norm!r} запрещена: платформа работает строго в режиме чтения."
        )
    return norm


@dataclass(frozen=True, slots=True)
class VoipmonitorConfig:
    base_url: str
    login: str
    password: str = field(repr=False)
    sensor_id: int | None = None
    verify_ssl: bool = True
    timeout_seconds: float = 20.0

    @property
    def api_url(self) -> str:
        return f"{self.base_url}{VOIPMONITOR_API_SUFFIX}"

    @property
    def gui_url(self) -> str:
        return f"{self.base_url}{VOIPMONITOR_GUI_SUFFIX}"


def parse_voipmonitor_config(
    raw_settings: Mapping[str, str],
    *,
    timeout_seconds: float = 20.0,
) -> VoipmonitorConfig:
    """Parse and validate VoIPmonitor HTTP API 2 settings from `rtu_cdr` group settings."""
    raw_url = (raw_settings.get("voipmonitor_url") or "").strip()
    login = (raw_settings.get("voipmonitor_login") or "").strip()
    password = raw_settings.get("voipmonitor_password") or ""
    sensor_id = _parse_optional_sensor_id(raw_settings.get("voipmonitor_sensor_id"))
    verify_ssl = _parse_bool(raw_settings.get("voipmonitor_verify_ssl"), default=True)

    missing: list[str] = []
    if not raw_url:
        missing.append("URL веб-интерфейса VoIPmonitor")
    if not login:
        missing.append("Логин")
    if not password:
        missing.append("Пароль")
    if missing:
        raise VoipmonitorConfigError(
            "Не заполнены настройки подключения к VoIPmonitor: "
            f"{', '.join(missing)}. Откройте настройки блока «Трафик РТУ»."
        )

    base_url = normalize_voipmonitor_base_url(raw_url)
    return VoipmonitorConfig(
        base_url=base_url,
        login=login,
        password=password,
        sensor_id=sensor_id,
        verify_ssl=verify_ssl,
        timeout_seconds=timeout_seconds,
    )


async def load_voipmonitor_config(
    pool: asyncpg.Pool,
    *,
    timeout_seconds: float = 20.0,
) -> VoipmonitorConfig:
    raw = await get_group_settings_raw(pool, RTU_CDR_GROUP_ID)
    return parse_voipmonitor_config(raw, timeout_seconds=timeout_seconds)


def _extract_error_reason(payload: Mapping[str, Any]) -> str | None:
    if payload.get("success") is False:
        for key in ("error", "message", "msg", "reason"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        errors = payload.get("errors")
        if isinstance(errors, Mapping):
            for key in ("reason", "message", "error"):
                val = errors.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
            return json.dumps(errors, ensure_ascii=False)[:240]
        if isinstance(errors, str) and errors.strip():
            return errors.strip()
        return "VoIPmonitor отклонил запрос (success=false)."

    err = payload.get("error")
    if isinstance(err, str) and err.strip():
        return err.strip()
    if err is True:
        msg = payload.get("message") or payload.get("msg") or payload.get("reason")
        return str(msg).strip() if msg else "VoIPmonitor вернул ошибку."
    return None


def extract_voip_calls_rows(payload: Any) -> list[dict[str, Any]]:
    """Normalize `getVoipCalls` JSON payload (list or envelope dict) into a list of call dicts."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, Mapping):
        err = _extract_error_reason(payload)
        if err is not None:
            raise VoipmonitorApiError(f"Ошибка VoIPmonitor API: {err}")
        for key in ("cdr", "rows", "results", "data", "calls", "cdrs"):
            val = payload.get(key)
            if isinstance(val, list):
                return [item for item in val if isinstance(item, dict)]
        # Some VoIPmonitor versions return `{"success": true}` or `{}` when 0 calls matched
        if payload.get("success") is True or len(payload) == 0:
            return []
        raise VoipmonitorApiError(
            "Неожиданный формат ответа VoIPmonitor API "
            f"(ключи: {', '.join(sorted(str(k) for k in payload.keys())[:8])})."
        )
    raise VoipmonitorApiError(
        f"Неожиданный тип ответа VoIPmonitor API: {type(payload).__name__}."
    )


class VoipmonitorClient:
    """Strictly read-only async client for VoIPmonitor HTTP API 2 (`/php/api.php`)."""

    def __init__(
        self,
        config: VoipmonitorConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._config = config
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> VoipmonitorClient:
        if self._transport is None:
            await validate_voipmonitor_url_target(self._config.base_url)

        client_kwargs: dict[str, Any] = {
            "headers": {
                "Accept": "application/json, text/plain;q=0.8",
                "User-Agent": "Finenumbers-OSS/1.6 (read-only)",
            },
            "timeout": httpx.Timeout(self._config.timeout_seconds, connect=10.0),
            "follow_redirects": False,
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        else:
            client_kwargs["verify"] = self._config.verify_ssl

        self._client = httpx.AsyncClient(**client_kwargs)
        return self

    async def __aexit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _require_client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("VoipmonitorClient must be used inside `async with`.")
        return self._client

    async def call_read_only_task(
        self,
        task: str,
        params: Mapping[str, Any],
    ) -> Any:
        """Execute an allowlisted read-only task against `/php/api.php` via POST form-urlencoded."""
        safe_task = assert_read_only_voipmonitor_task(task)
        client = self._require_client()

        form_data = {
            "task": safe_task,
            "user": self._config.login,
            "password": self._config.password,
            "params": json.dumps(dict(params), ensure_ascii=False, separators=(",", ":")),
        }

        try:
            resp = await client.post(self._config.api_url, data=form_data)
        except httpx.TimeoutException as exc:
            raise VoipmonitorApiError(
                f"Таймаут подключения к VoIPmonitor ({self._config.api_url}): {exc}"
            ) from exc
        except httpx.HTTPError as exc:
            raise VoipmonitorApiError(
                f"Сетевая ошибка при обращении к VoIPmonitor ({self._config.api_url}): {exc}"
            ) from exc

        if 300 <= resp.status_code < 400:
            location = (resp.headers.get("location") or "").strip()
            hint = f" → {location}" if location else ""
            raise VoipmonitorApiError(
                f"VoIPmonitor вернул перенаправление HTTP {resp.status_code}{hint}. "
                "Укажите итоговый URL (например, с https://) в настройках.",
                status_code=resp.status_code,
            )

        if resp.status_code in (401, 403):
            raise VoipmonitorApiError(
                f"Доступ к VoIPmonitor API отклонён (HTTP {resp.status_code}). "
                "Проверьте логин, пароль и права локальной учётной записи VoIPmonitor.",
                status_code=resp.status_code,
            )

        if resp.status_code >= 400:
            snippet = resp.text.strip().replace("\n", " ")[:180]
            detail = f": {snippet}" if snippet else ""
            raise VoipmonitorApiError(
                f"VoIPmonitor API вернул HTTP {resp.status_code}{detail}",
                status_code=resp.status_code,
            )

        raw_text = resp.text.strip()
        if not raw_text:
            raise VoipmonitorApiError(
                "VoIPmonitor API вернул пустой ответ. Проверьте путь /php/api.php и настройки веб-сервера."
            )

        try:
            data = resp.json()
        except ValueError as exc:
            low = raw_text.lower()
            if "<html" in low or "<!doctype" in low:
                raise VoipmonitorApiError(
                    "VoIPmonitor вернул HTML вместо JSON. Проверьте корректность базового URL "
                    "(конечная точка должна быть /php/api.php)."
                ) from exc
            if "invalid" in low or "auth" in low or "login" in low or "password" in low:
                raise VoipmonitorApiError(
                    f"Ошибка авторизации VoIPmonitor API: {raw_text[:180]}"
                ) from exc
            raise VoipmonitorApiError(
                f"VoIPmonitor API вернул не-JSON ответ: {raw_text[:180]}"
            ) from exc

        if isinstance(data, Mapping):
            err = _extract_error_reason(data)
            if err is not None:
                if err.lower() == "access denied":
                    raise VoipmonitorApiError(
                        "Ошибка VoIPmonitor API: access denied. Проверьте локальный логин "
                        "(поле Username в VoIPmonitor → Users, не email), пароль, отсутствие 2FA "
                        "и наличие прав на просмотр CDR у учётной записи."
                    )
                raise VoipmonitorApiError(f"Ошибка VoIPmonitor API: {err}")

        return data

    async def get_voip_calls(
        self,
        *,
        start_time: str,
        start_time_to: str | None = None,
        call_id: str | None = None,
        cdr_id: int | str | None = None,
        sensor_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """Query CDR rows via `getVoipCalls` (strictly read-only)."""
        params: dict[str, Any] = {"startTime": start_time}
        if start_time_to:
            params["startTimeTo"] = start_time_to
        if call_id:
            params["callId"] = call_id
        if cdr_id is not None and str(cdr_id).strip():
            params["cdrId"] = str(cdr_id).strip()
        effective_sensor = sensor_id if sensor_id is not None else self._config.sensor_id
        if effective_sensor is not None:
            params["id_sensor"] = effective_sensor

        payload = await self.call_read_only_task("getVoipCalls", params)
        return extract_voip_calls_rows(payload)


async def check_voipmonitor_connection(
    effective_settings: dict[str, str],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ConnectionTestResult:
    """Strictly read-only connectivity & auth check via `/php/api.php` (`getVoipCalls`)."""
    try:
        cfg = parse_voipmonitor_config(effective_settings, timeout_seconds=15.0)
    except VoipmonitorConfigError as exc:
        return ConnectionTestResult(ok=False, message=str(exc))

    now_utc = datetime.now(timezone.utc)
    start_str = (now_utc - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
    end_str = (now_utc + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")

    try:
        async with VoipmonitorClient(cfg, transport=transport) as client:
            rows = await client.get_voip_calls(
                start_time=start_str,
                start_time_to=end_str,
                sensor_id=cfg.sensor_id,
            )
    except (VoipmonitorConfigError, VoipmonitorApiError) as exc:
        return ConnectionTestResult(ok=False, message=str(exc))

    seen_sensors: list[str] = []
    for row in rows:
        raw_sid = row.get("id_sensor")
        if raw_sid is not None and str(raw_sid).strip() != "":
            sid_str = str(raw_sid).strip()
            if sid_str not in seen_sensors:
                seen_sensors.append(sid_str)

    sensor_note = (
        f" (фильтр id_sensor={cfg.sensor_id})"
        if cfg.sensor_id is not None
        else (f" (обнаружены id_sensor: {', '.join(seen_sensors[:10])})" if seen_sensors else "")
    )
    return ConnectionTestResult(
        ok=True,
        message=(
            f"Авторизация в VoIPmonitor успешна ({cfg.api_url}). "
            f"За последние 5 минут UTC получено CDR: {len(rows)}{sensor_note}."
        ),
        details={
            "api_url": cfg.api_url,
            "sensor_id": cfg.sensor_id,
            "sample_rows_count": len(rows),
            "seen_sensors": seen_sensors[:10],
        },
    )
