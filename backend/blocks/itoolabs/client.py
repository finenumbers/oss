from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
from dataclasses import dataclass, field
from typing import Any, Mapping
from urllib.parse import quote, urlsplit, urlunsplit

import asyncpg
import httpx

from app.core.block_contract import ConnectionTestResult
from app.core.settings_store import get_group_settings_raw

ITOOLABS_GROUP_ID = "itoolabs"
BOSS_API_PREFIX = "/sys/boss/v1"

# Complete allowlist of strictly read-only HTTP methods for iTooLabs OPERATOR's REST API.
ALLOWED_HTTP_METHODS: frozenset[str] = frozenset({"GET", "HEAD"})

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


class ItooLabsConfigError(RuntimeError):
    """Raised when iTooLabs OPERATOR's REST API connection settings are missing or invalid."""


class ItooLabsReadOnlyViolation(RuntimeError):
    """Raised whenever any code attempts a non-read-only HTTP method against iTooLabs API."""


class ItooLabsApiError(RuntimeError):
    """Raised when iTooLabs OPERATOR's REST API returns an unexpected HTTP error or payload."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _parse_bool(raw: str | None, *, default: bool = True) -> bool:
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _assert_allowed_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    host_label: str,
) -> None:
    """Block loopback, link-local/cloud metadata, unspecified, multicast, and reserved IPs.

    RFC1918 private networks (10/8, 172.16/12, 192.168/16) are permitted because operator
    iTooLabs instances may reside in a private management network.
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
        raise ItooLabsConfigError(
            f"Адрес сервера iTooLabs ({host_label}) указывает на запрещённый сетевой диапазон "
            "(loopback / link-local / metadata / служебный адрес)."
        )


def normalize_itoolabs_base_url(raw_url: str) -> str:
    """Normalize host/base URL into `https://{host[:port]}/sys/boss/v1`."""
    cleaned = raw_url.strip()
    if not cleaned:
        raise ItooLabsConfigError("Не указан хост (URL) API iTooLabs в настройках блока.")

    # Allow bare hostnames if supplied programmatically while defaulting to https://
    if "://" not in cleaned:
        cleaned = f"https://{cleaned}"

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise ItooLabsConfigError(
            "Некорректный URL хоста iTooLabs: ожидается адрес вида https://pbx.example.com"
        )
    if parsed.username or parsed.password:
        raise ItooLabsConfigError(
            "Укажите логин и пароль системного оператора в отдельных полях настроек, а не внутри URL."
        )

    try:
        port = parsed.port
    except ValueError as exc:
        raise ItooLabsConfigError("Некорректный порт в URL хоста iTooLabs.") from exc

    host = parsed.hostname.lower().rstrip(".")
    if not host or host in _FORBIDDEN_SSRF_HOSTNAMES or host.endswith(".localhost"):
        raise ItooLabsConfigError(
            f"Запрещённый хост в URL iTooLabs ({host or raw_url}): обращения к локальным и служебным хостам заблокированы."
        )

    try:
        ip_literal = ipaddress.ip_address(host)
    except ValueError:
        ip_literal = None
    if ip_literal is not None:
        _assert_allowed_ip(ip_literal, host)

    path = parsed.path.rstrip("/")
    if path.lower().endswith(BOSS_API_PREFIX):
        normalized_path = path
    elif path == "":
        normalized_path = BOSS_API_PREFIX
    else:
        normalized_path = f"{path}{BOSS_API_PREFIX}"

    host_netloc = f"[{host}]" if ":" in host else host
    netloc = f"{host_netloc}:{port}" if port is not None else host_netloc
    return urlunsplit((scheme, netloc, normalized_path, "", ""))


async def validate_itoolabs_url_target(url: str) -> str:
    """Resolve hostname via DNS and validate every returned IP against the SSRF deny-list."""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or host in _FORBIDDEN_SSRF_HOSTNAMES or host.endswith(".localhost"):
        raise ItooLabsConfigError(f"Запрещённый хост в URL iTooLabs ({host}).")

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
        raise ItooLabsConfigError(
            f"Не удалось разрешить DNS-имя хоста iTooLabs ({host}): {exc}"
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
        raise ItooLabsConfigError(f"DNS не вернул ни одного IP-адреса для хоста iTooLabs ({host}).")
    return resolved_ips[0]


@dataclass(frozen=True, slots=True)
class ItooLabsConfig:
    base_url: str
    login: str
    password: str = field(repr=False)
    verify_ssl: bool = True
    timeout_seconds: float = 30.0
    max_concurrency: int = 10


def parse_itoolabs_config(
    raw_settings: Mapping[str, str],
    *,
    timeout_seconds: float = 30.0,
) -> ItooLabsConfig:
    """Parse and validate iTooLabs OPERATOR's REST API credentials from group settings."""
    raw_url = (raw_settings.get("itoolabs_api_url") or "").strip()
    login = (raw_settings.get("itoolabs_api_login") or "").strip()
    password = raw_settings.get("itoolabs_api_password") or ""
    verify_ssl = _parse_bool(raw_settings.get("itoolabs_verify_ssl"), default=True)

    missing: list[str] = []
    if not raw_url:
        missing.append("Хост (URL)")
    if not login:
        missing.append("Логин системного оператора")
    if not password:
        missing.append("Пароль системного оператора")
    if missing:
        raise ItooLabsConfigError(
            "Не заполнены настройки подключения к iTooLabs: "
            f"{', '.join(missing)}. Откройте настройки блока «iTooLabs»."
        )

    base_url = normalize_itoolabs_base_url(raw_url)
    return ItooLabsConfig(
        base_url=base_url,
        login=login,
        password=password,
        verify_ssl=verify_ssl,
        timeout_seconds=timeout_seconds,
    )


async def load_itoolabs_config(
    pool: asyncpg.Pool,
    *,
    timeout_seconds: float = 30.0,
) -> ItooLabsConfig:
    raw = await get_group_settings_raw(pool, ITOOLABS_GROUP_ID)
    return parse_itoolabs_config(raw, timeout_seconds=timeout_seconds)


def assert_read_only_http_method(method: str) -> str:
    """Unconditionally enforce strictly read-only HTTP methods (`GET` / `HEAD`)."""
    norm = method.strip().upper()
    if norm not in ALLOWED_HTTP_METHODS:
        raise ItooLabsReadOnlyViolation(
            f"HTTP-метод {norm!r} запрещён: платформа работает с iTooLabs API строго в режиме чтения (GET/HEAD)."
        )
    return norm


def encode_path_segment(segment: str) -> str:
    clean = segment.strip()
    if not clean:
        raise ValueError("Empty URL path segment for iTooLabs API request")
    return quote(clean, safe="")


class ItooLabsBossClient:
    """Strictly read-only async client for iTooLabs OPERATOR's REST API (`/sys/boss/v1/*`)."""

    def __init__(
        self,
        config: ItooLabsConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._config = config
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._validated_targets: dict[tuple[str, str, int], float] = {}

    async def _validate_url_cached(self, url: str) -> None:
        parsed = urlsplit(url)
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port or (443 if scheme == "https" else 80)
        key = (scheme, host, port)
        now = time.monotonic()
        cached_at = self._validated_targets.get(key)
        if cached_at is not None and (now - cached_at) < 30.0:
            return
        await validate_itoolabs_url_target(url)
        self._validated_targets[key] = time.monotonic()

    async def __aenter__(self) -> ItooLabsBossClient:
        if self._transport is None:
            await self._validate_url_cached(self._config.base_url)

        client_kwargs: dict[str, Any] = {
            "base_url": self._config.base_url,
            "auth": httpx.BasicAuth(self._config.login, self._config.password),
            "headers": {
                "Accept": "application/json",
                "User-Agent": "Finenumbers-OSS/1.4 (read-only)",
            },
            "timeout": httpx.Timeout(self._config.timeout_seconds, connect=10.0),
            "follow_redirects": False,
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        else:
            async def _guard_request(request: httpx.Request) -> None:
                await self._validate_url_cached(str(request.url))

            client_kwargs["event_hooks"] = {"request": [_guard_request]}
            client_kwargs["verify"] = self._config.verify_ssl
            client_kwargs["limits"] = httpx.Limits(
                max_connections=max(16, self._config.max_concurrency + 4),
                max_keepalive_connections=max(16, self._config.max_concurrency + 4),
            )

        self._client = httpx.AsyncClient(**client_kwargs)
        return self

    async def __aexit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _require_client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("ItooLabsBossClient must be used inside `async with`.")
        return self._client

    async def request_json(
        self,
        method: str,
        endpoint: str,
        *,
        allow_404: bool = False,
        retries: int = 1,
    ) -> Any:
        """Execute a strictly read-only JSON request to `/sys/boss/v1/{endpoint}`."""
        safe_method = assert_read_only_http_method(method)
        rel = endpoint.lstrip("/")
        if not rel or ".." in rel.split("/"):
            raise ValueError(f"Invalid iTooLabs API endpoint: {endpoint!r}")

        client = self._require_client()
        url = f"/{rel}"

        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                resp = await client.request(safe_method, url)
            except httpx.TimeoutException as exc:
                last_exc = exc
                if attempt < retries:
                    await asyncio.sleep(0.35 * (attempt + 1))
                    continue
                raise ItooLabsApiError(
                    f"Превышено время ожидания ответа от iTooLabs API ({url})."
                ) from exc
            except httpx.HTTPError as exc:
                last_exc = exc
                err_text = str(exc)
                if "CERTIFICATE_VERIFY_FAILED" in err_text or "SSL" in err_text.upper():
                    raise ItooLabsApiError(
                        "Ошибка проверки SSL-сертификата хоста iTooLabs. "
                        "Проверьте сертификат или отключите проверку TLS в настройках блока."
                    ) from exc
                if attempt < retries:
                    await asyncio.sleep(0.35 * (attempt + 1))
                    continue
                raise ItooLabsApiError(
                    f"Ошибка сети при обращении к iTooLabs API: {exc}"
                ) from exc

            status = resp.status_code
            if status == 401:
                raise ItooLabsApiError(
                    "Ошибка авторизации iTooLabs (HTTP 401): данные системного оператора отсутствуют или невалидны.",
                    status_code=401,
                )
            if status == 403:
                raise ItooLabsApiError(
                    "Доступ к iTooLabs API запрещён (HTTP 403): недостаточно прав у учётной записи.",
                    status_code=403,
                )
            if status == 404 and allow_404:
                return None
            if 300 <= status < 400:
                location = resp.headers.get("location", "")
                raise ItooLabsApiError(
                    f"Сервер iTooLabs вернул перенаправление (HTTP {status} -> {location or 'unknown'}). "
                    "Проверьте корректность URL хоста (схему https:// и домен).",
                    status_code=status,
                )
            if status == 429:
                if attempt < retries:
                    retry_after_raw = (resp.headers.get("retry-after") or "").strip()
                    delay = 0.5 * (attempt + 1)
                    try:
                        delay = min(max(float(retry_after_raw), 0.1), 5.0)
                    except ValueError:
                        pass
                    await asyncio.sleep(delay)
                    continue
                raise ItooLabsApiError(
                    f"Превышен лимит запросов к iTooLabs API (HTTP 429) при запросе {url}.",
                    status_code=429,
                )
            if status >= 500:
                if attempt < retries:
                    await asyncio.sleep(0.4 * (attempt + 1))
                    continue
                raise ItooLabsApiError(
                    f"Внутренняя ошибка сервера iTooLabs (HTTP {status}) при запросе {url}.",
                    status_code=status,
                )
            if status >= 400:
                raise ItooLabsApiError(
                    f"Неожиданный ответ iTooLabs API (HTTP {status}) при запросе {url}.",
                    status_code=status,
                )

            if status == 204 or not resp.content:
                return None

            try:
                return resp.json()
            except ValueError as exc:
                snippet = resp.text[:160].strip()
                raise ItooLabsApiError(
                    f"Сервер iTooLabs вернул невалидный JSON ({url}): {snippet!r}",
                    status_code=status,
                ) from exc

        raise ItooLabsApiError(f"Не удалось выполнить запрос к iTooLabs API: {last_exc}")

    # ---- High-level read-only methods (OPERATOR's REST API v1) ----

    async def list_domains(self) -> list[str]:
        """GET /sys/boss/v1/domains -> list of domain names."""
        data = await self.request_json("GET", "domains")
        if data is None:
            return []
        if not isinstance(data, list):
            raise ItooLabsApiError("Ожидался JSON-массив доменов от /sys/boss/v1/domains.")
        return [str(item).strip() for item in data if item is not None and str(item).strip()]

    async def get_domain(self, domain: str) -> dict[str, Any] | None:
        """GET /sys/boss/v1/domains/{domain} -> domain configuration object."""
        seg = encode_path_segment(domain)
        data = await self.request_json("GET", f"domains/{seg}", allow_404=True)
        return data if isinstance(data, dict) else None

    async def get_domain_stat(self, domain: str) -> dict[str, Any] | None:
        """GET /sys/boss/v1/domains/{domain}/stat -> domain statistics object."""
        seg = encode_path_segment(domain)
        data = await self.request_json("GET", f"domains/{seg}/stat", allow_404=True)
        return data if isinstance(data, dict) else None

    async def list_telnums(self) -> list[str]:
        """GET /sys/boss/v1/telnums -> list of global telephone numbers."""
        data = await self.request_json("GET", "telnums")
        if data is None:
            return []
        if not isinstance(data, list):
            raise ItooLabsApiError("Ожидался JSON-массив номеров от /sys/boss/v1/telnums.")
        return [str(item).strip() for item in data if item is not None and str(item).strip()]

    async def get_telnum(self, telnum: str) -> dict[str, Any] | None:
        """GET /sys/boss/v1/telnums/{telnum} -> global telnum allocation/gateway info."""
        seg = encode_path_segment(telnum)
        data = await self.request_json("GET", f"telnums/{seg}", allow_404=True)
        return data if isinstance(data, dict) else None

    async def list_domain_telnums(self, domain: str) -> list[str]:
        """GET /sys/boss/v1/domains/{domain}/telnums -> list of telnums belonging to domain."""
        seg = encode_path_segment(domain)
        data = await self.request_json("GET", f"domains/{seg}/telnums", allow_404=True)
        if not isinstance(data, list):
            return []
        return [str(item).strip() for item in data if item is not None and str(item).strip()]

    async def get_domain_telnum(self, domain: str, telnum: str) -> dict[str, Any] | None:
        """GET /sys/boss/v1/domains/{domain}/telnums/{telnum} -> detailed number settings in domain."""
        dom_seg = encode_path_segment(domain)
        num_seg = encode_path_segment(telnum)
        data = await self.request_json(
            "GET",
            f"domains/{dom_seg}/telnums/{num_seg}",
            allow_404=True,
        )
        return data if isinstance(data, dict) else None

    async def _list_named_lookup(self, endpoint: str) -> dict[str, str]:
        try:
            data = await self.request_json("GET", endpoint, allow_404=True, retries=0)
        except ItooLabsApiError:
            return {}
        if not isinstance(data, list):
            return {}
        out: dict[str, str] = {}
        for item in data:
            if not isinstance(item, dict):
                continue
            obj_id = str(item.get("id") or "").strip()
            obj_name = str(item.get("name") or "").strip()
            if obj_id and obj_name:
                out[obj_id] = obj_name
        return out

    async def list_gateways_map(self) -> dict[str, str]:
        """GET /sys/boss/v1/gateways -> `{id: name}` lookup."""
        return await self._list_named_lookup("gateways")

    async def list_routes_map(self) -> dict[str, str]:
        """GET /sys/boss/v1/routes -> `{id: name}` lookup."""
        return await self._list_named_lookup("routes")

    async def list_dialplans_map(self) -> dict[str, str]:
        """GET /sys/boss/v1/dialplans -> `{id: name}` lookup."""
        return await self._list_named_lookup("dialplans")


async def check_itoolabs_connection(
    effective_settings: dict[str, str],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ConnectionTestResult:
    """Strictly read-only connectivity and auth test against `GET /sys/boss/v1/domains`."""
    try:
        cfg = parse_itoolabs_config(effective_settings, timeout_seconds=15.0)
    except ItooLabsConfigError as exc:
        return ConnectionTestResult(ok=False, message=str(exc))

    try:
        async with ItooLabsBossClient(cfg, transport=transport) as client:
            domains = await client.list_domains()
    except (ItooLabsConfigError, ItooLabsApiError) as exc:
        return ConnectionTestResult(ok=False, message=str(exc))

    return ConnectionTestResult(
        ok=True,
        message=f"Авторизация успешна. Доступно доменов в API: {len(domains)}.",
        details={
            "base_url": cfg.base_url,
            "domains_count": len(domains),
        },
    )
