from __future__ import annotations

import asyncio
import io
import ipaddress
import logging
import socket
import ssl
from dataclasses import dataclass
from typing import Any, AsyncIterator, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import httpx
from lxml import etree
from zeep import AsyncClient, Plugin, Settings as ZeepSettings, xsd
from zeep.exceptions import Error as ZeepError, Fault as ZeepFault
from zeep.helpers import serialize_object
from zeep.proxy import AsyncServiceProxy
from zeep.transports import AsyncTransport

from app.core.block_contract import ConnectionTestResult
from app.core.settings_store import get_group_settings_raw

RTU_GROUP_ID = "rtu"
logger = logging.getLogger("oss.rtu.client")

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
MAX_RTU_WSDL_BYTES = 10 * 1024 * 1024  # 10 MiB hard cap for WSDL response

# SOAP header namespaces documented in "РТУ МТТ 2.2 — Справочник по API" (DOC064358, §§ 2.3, 2.6).
RTU_AUTH_NAMESPACE = "auth"
RTU_ARGS_NAMESPACE = "args"

# Complete allowlist of STRICTLY READ-ONLY operations in Satel RTU MTT 2.2 SOAP API v.2.
ALLOWED_READ_ONLY_OPERATIONS: frozenset[str] = frozenset(
    {
        "getObjectId",
        "getObjects",
        "getLookup",
        "describeObject",
        "describeTable",
        "describeProcedure",
        "describeProcedureContext",
        "selectRowset",
        "countRowset",
    }
)

# Documented mutating / side-effect operations in RTU MTT 2.2 SOAP API v.2 — unconditionally blocked.
FORBIDDEN_MUTATING_OPERATIONS: frozenset[str] = frozenset(
    {
        "insertRowset",
        "updateRowset",
        "deleteRowset",
        "transaction",
        "checkRowset",
        "call",
        "callContext",
    }
)
_FORBIDDEN_LOWER: frozenset[str] = frozenset(op.lower() for op in FORBIDDEN_MUTATING_OPERATIONS)

VALID_FILTER_COND_OPERATORS: frozenset[str] = frozenset(
    {"=", "<>", "<", "<=", ">", ">=", "like", "not like", "regexp"}
)
VALID_FILTER_AGG_OPERATORS: frozenset[str] = frozenset({"and", "or", "not_and", "not_or"})
VALID_SORT_DIRS: frozenset[str] = frozenset({"asc", "desc"})


class RtuConfigError(RuntimeError):
    """Raised when Satel RTU MTT 2.2 connection settings are missing or invalid."""


class RtuReadOnlyViolation(RuntimeError):
    """Raised whenever any code attempts a non-read-only SOAP operation against Satel RTU MTT 2.2."""


class RtuSoapFaultError(RuntimeError):
    """Raised when Satel RTU MTT 2.2 returns a SOAP Fault."""

    def __init__(self, message: str, *, code: str | None = None, detail: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail


def _parse_bool(raw: str | None, *, default: bool = True) -> bool:
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _assert_allowed_rtu_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    host_label: str,
) -> None:
    """Block loopback, link-local/cloud metadata, unspecified, multicast, and reserved IPs.

    RFC1918 private networks (10/8, 172.16/12, 192.168/16) are intentionally permitted because
    Satel RTU MTT 2.2 typically resides in the operator's internal corporate network.
    """
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    if (
        ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_multicast
        or ip.is_reserved
        or (isinstance(ip, ipaddress.IPv4Address) and (ip in _ZERO_NETWORK_V4 or ip in _CGNAT_NETWORK_V4))
        or (
            isinstance(ip, ipaddress.IPv6Address)
            and (ip in _NAT64_NETWORK_V6 or ip in _SITE_LOCAL_NETWORK_V6)
        )
    ):
        raise RtuConfigError(
            f"Адрес {host_label!r} ({ip}) запрещён политикой безопасности (loopback/link-local/metadata/multicast)."
        )


def validate_rtu_url_target(url: str, *, resolve_dns: bool = False) -> None:
    """Validate RTU URL against SSRF targets while allowing corporate RFC1918 addresses."""
    parsed = urlsplit(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise RtuConfigError(
            f"Некорректный URL сервера Satel RTU MTT 2.2: {url!r} (ожидается http:// или https://)."
        )

    host = parsed.hostname.lower().rstrip(".")
    if not host or host in _FORBIDDEN_SSRF_HOSTNAMES or host.endswith(".localhost"):
        raise RtuConfigError(
            f"Хост {host!r} запрещён политикой безопасности для подключения к РТУ."
        )

    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        _assert_allowed_rtu_ip(literal_ip, host)
        return

    if not resolve_dns:
        return

    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise RtuConfigError(f"Некорректный порт в URL РТУ: {url!r}.") from exc

    try:
        addrinfo = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        # Let httpx report DNS/connectivity error cleanly during actual connection attempt.
        return

    for _family, _socktype, _proto, _canonname, sockaddr in addrinfo:
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(raw_ip)
        except ValueError:
            continue
        _assert_allowed_rtu_ip(resolved_ip, host)


def _origin_key(parsed: Any) -> tuple[str, str, int] | None:
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return (scheme, parsed.hostname.lower().rstrip("."), port)


def pinned_rtu_service_url(wsdl_url: str, wsdl_address: str | None = None) -> str:
    """Pin SOAP endpoint origin strictly to wsdl_url while preserving same-origin WSDL path/query.

    For example, Satel RTU MTT 2.2 serves WSDL at `/service/?wsdl_v2` and binds SOAP operations to
    `/service/service.php?soap_v2` on the same host/port. If a WSDL tries to redirect to a different
    scheme, host, or port, the remote location is ignored and pinned to wsdl_url's origin+path.
    """
    base = urlsplit(wsdl_url)
    fallback_path = base.path or "/service/"
    fallback_url = urlunsplit((base.scheme, base.netloc, fallback_path, "", ""))
    if not wsdl_address:
        return fallback_url

    addr = urlsplit(wsdl_address.strip())
    if not addr.scheme and not addr.netloc:
        path = addr.path or fallback_path
        return urlunsplit((base.scheme, base.netloc, path, addr.query, ""))

    base_origin = _origin_key(base)
    addr_origin = _origin_key(addr)
    if base_origin is not None and addr_origin == base_origin:
        path = addr.path or fallback_path
        return urlunsplit((base.scheme, base.netloc, path, addr.query, ""))

    return fallback_url


def normalize_rtu_wsdl_url(raw_url: str) -> str:
    """Normalize a base RTU MTT 2.2 web URL or WSDL URL into the SOAP API v.2 WSDL endpoint.

    Examples:
        https://rtu.example.com:8445                -> https://rtu.example.com:8445/service/?wsdl_v2
        https://rtu.example.com:8445/service        -> https://rtu.example.com:8445/service/?wsdl_v2
        https://rtu.example.com:8445/service/?wsdl_v2 -> https://rtu.example.com:8445/service/?wsdl_v2

    Deprecated API v.1 (`?wsdl`) is explicitly rejected.
    """
    cleaned = raw_url.strip()
    if not cleaned:
        raise RtuConfigError(
            "Не задан URL веб-сервера Satel RTU MTT 2.2. "
            "Укажите параметры подключения в настройках блока «Софтсвитч РТУ»."
        )

    parsed = urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise RtuConfigError(
            f"Некорректный URL сервера Satel RTU MTT 2.2: {cleaned!r} (ожидается http:// или https://)."
        )
    if parsed.username or parsed.password:
        raise RtuConfigError(
            "Укажите логин и пароль Satel RTU в отдельных полях настроек, а не внутри URL."
        )
    try:
        _ = parsed.port
    except ValueError as exc:
        raise RtuConfigError(f"Некорректный порт в URL сервера Satel RTU: {cleaned!r}.") from exc

    validate_rtu_url_target(cleaned, resolve_dns=False)

    query_params = [part for part in parsed.query.split("&") if part]
    query_keys_lower = {part.split("=", 1)[0].lower() for part in query_params}

    if "wsdl" in query_keys_lower and "wsdl_v2" not in query_keys_lower:
        raise RtuConfigError(
            "Обнаружен устаревший URL SOAP API v.1 (?wsdl). "
            "Для Satel RTU MTT 2.2 используйте API v.2 (?wsdl_v2) или базовый URL сервера."
        )

    path = parsed.path or ""
    if "wsdl_v2" in query_keys_lower:
        normalized_path = path if path else "/service/"
        return urlunsplit((parsed.scheme, parsed.netloc, normalized_path, parsed.query, ""))

    stripped_path = path.rstrip("/")
    if not stripped_path:
        normalized_path = "/service/"
    elif stripped_path.endswith("/service"):
        normalized_path = f"{stripped_path}/"
    else:
        normalized_path = f"{stripped_path}/service/"

    return urlunsplit((parsed.scheme, parsed.netloc, normalized_path, "wsdl_v2", ""))


def assert_read_only_operation(operation: str) -> str:
    """Ensure the SOAP operation is one of the 9 strictly read-only RTU MTT 2.2 API v.2 methods."""
    op = operation.strip()
    if not op:
        raise RtuReadOnlyViolation("Пустое имя SOAP-операции запрещено в read-only режиме.")
    if op.lower() in _FORBIDDEN_LOWER:
        raise RtuReadOnlyViolation(
            f"SOAP-операция {op!r} запрещена: клиент Satel RTU MTT 2.2 работает строго на чтение (read-only)."
        )
    if op not in ALLOWED_READ_ONLY_OPERATIONS:
        raise RtuReadOnlyViolation(
            f"SOAP-операция {op!r} не входит в белый список read-only методов Satel RTU MTT 2.2 API v.2."
        )
    return op


def build_soap_headers(
    login: str,
    password: str,
    *,
    node: str | int | None = None,
) -> list[etree._Element]:
    """Build SOAP headers required by Satel RTU MTT 2.2: auth:Login, auth:Password, optional args:node."""
    login_el = etree.Element(f"{{{RTU_AUTH_NAMESPACE}}}Login", nsmap={"auth": RTU_AUTH_NAMESPACE})
    login_el.text = login

    password_el = etree.Element(f"{{{RTU_AUTH_NAMESPACE}}}Password", nsmap={"auth": RTU_AUTH_NAMESPACE})
    password_el.text = password

    headers: list[etree._Element] = [login_el, password_el]

    if node is not None:
        node_str = str(node).strip()
        if node_str:
            node_el = etree.Element(f"{{{RTU_ARGS_NAMESPACE}}}node", nsmap={"args": RTU_ARGS_NAMESPACE})
            node_el.text = node_str
            headers.append(node_el)

    return headers


def cond_filter(column: str, operator: str, value: Any) -> dict[str, Any]:
    """Build a simple RTU MTT 2.2 filter condition node (`type: 'cond'`)."""
    op = operator.strip().lower()
    if op not in VALID_FILTER_COND_OPERATORS:
        raise ValueError(
            f"Неподдерживаемый оператор фильтра RTU MTT 2.2: {operator!r}. "
            f"Допустимы: {sorted(VALID_FILTER_COND_OPERATORS)}"
        )
    return {
        "type": "cond",
        "column": column,
        "operator": op,
        "value": "" if value is None else str(value),
    }


def agg_filter(operator: str, childs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Build an aggregate RTU MTT 2.2 filter node (`type: 'agg'`)."""
    op = operator.strip().lower()
    if op not in VALID_FILTER_AGG_OPERATORS:
        raise ValueError(
            f"Неподдерживаемый агрегирующий оператор RTU MTT 2.2: {operator!r}. "
            f"Допустимы: {sorted(VALID_FILTER_AGG_OPERATORS)}"
        )
    if not childs:
        raise ValueError("Агрегирующий фильтр RTU MTT 2.2 должен содержать хотя бы одно условие (childs).")
    return {
        "type": "agg",
        "operator": op,
        "childs": [dict(c) for c in childs],
    }


def _prepare_soap_filter(filter_spec: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Adapt Python `cond_filter`/`agg_filter` dicts to Satel RTU WSDL v.2 `ns3:filter` XSD shape.

    In the real Satel RTU MTT 2.2 WSDL, `ns3:filter` uses `<s:all>` with nillable fields and
    `childs: ns3:filter_childs_arr(item: filter[])`. Passing a raw list for `childs` fails
    zeep XSD validation with `Missing element item (p_filter.childs)`.
    """
    if filter_spec is None:
        return None
    f_type = str(filter_spec.get("type") or "").strip().lower()
    if f_type == "agg":
        raw_childs = filter_spec.get("childs")
        if isinstance(raw_childs, Mapping) and "item" in raw_childs:
            child_list = list(raw_childs["item"])
        elif isinstance(raw_childs, Sequence) and not isinstance(raw_childs, (str, bytes)):
            child_list = list(raw_childs)
        else:
            child_list = []
        return {
            "type": "agg",
            "column": xsd.Nil,
            "operator": filter_spec.get("operator"),
            "value": xsd.Nil,
            "childs": {"item": [_prepare_soap_filter(c) for c in child_list]},
        }
    return {
        "type": f_type or "cond",
        "column": filter_spec.get("column"),
        "operator": filter_spec.get("operator"),
        "value": filter_spec.get("value"),
        "childs": xsd.Nil,
    }


def _as_list(value: Any) -> list[Any]:
    """Normalize SOAP XML responses where a 1-element sequence collapses into a single object."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, Mapping):
        if "item" in value:
            return _as_list(value["item"])
        return [value]
    return [value]


def _to_plain(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return serialize_object(value, target_cls=dict)


def _is_rowset_cell(obj: Any) -> bool:
    return (
        isinstance(obj, Mapping)
        and "name" in obj
        and "value" in obj
        and "item" not in obj
    )


def normalize_rowset(raw: Any) -> list[dict[str, Any]]:
    """Convert RTU MTT 2.2 `selectRowset` SOAP response into `list[dict[column_name, value]]`.

    Handles empty rowsets, single-row collapse (1 or N columns), and single-column collapse per API docs (p. 57).
    """
    plain = _to_plain(raw)
    if not plain:
        return []

    rows_raw = _as_list(plain)
    non_none = [r for r in rows_raw if r is not None]
    if not non_none:
        return []

    # Edge case: 1-row response (with 1 or N columns) collapsed so outer list holds cell dicts directly,
    # e.g. {"item": [{"name": "id", "value": "1"}, {"name": "name", "value": "gw-1"}]} or {"name": "id", "value": "42"}.
    if all(_is_rowset_cell(item) for item in non_none):
        rows_raw = [non_none]

    result: list[dict[str, Any]] = []
    for row_obj in rows_raw:
        if row_obj is None:
            continue
        if _is_rowset_cell(row_obj):
            cells = [row_obj]
        else:
            cells = _as_list(row_obj)

        record: dict[str, Any] = {}
        for cell in cells:
            if not isinstance(cell, Mapping):
                continue
            col_name = cell.get("name")
            if col_name is not None:
                record[str(col_name)] = cell.get("value")
        if record:
            result.append(record)
    return result


def normalize_lookup(raw: Any) -> list[dict[str, Any]]:
    """Convert RTU MTT 2.2 `getLookup` SOAP response into `list[{'key': ..., 'value': ...}]`."""
    plain = _to_plain(raw)
    if not plain:
        return []
    items = _as_list(plain)
    out: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, Mapping) and "key" in item:
            out.append({"key": item.get("key"), "value": item.get("value")})
    return out


def normalize_objects(raw: Any) -> list[dict[str, Any]]:
    """Convert RTU MTT 2.2 `getObjects` SOAP response into a list of object descriptor dicts."""
    plain = _to_plain(raw)
    if not plain:
        return []
    items = _as_list(plain)
    return [dict(item) for item in items if isinstance(item, Mapping)]


def normalize_table_descriptor(raw: Any) -> dict[str, Any]:
    """Convert RTU MTT 2.2 `describeTable` response into a dict with normalized `columns` list."""
    plain = _to_plain(raw)
    if not isinstance(plain, Mapping):
        return {}
    desc = dict(plain)
    desc["columns"] = [dict(c) for c in _as_list(desc.get("columns")) if isinstance(c, Mapping)]
    return desc


class _ReadOnlySoapGuardPlugin(Plugin):
    """Defense-in-depth zeep plugin blocking any non-read-only SOAP envelope at XML egress."""

    def egress(
        self,
        envelope: etree._Element,
        http_headers: dict[str, str],
        operation: Any,
        binding_options: dict[str, Any],
    ) -> tuple[etree._Element, dict[str, str]]:
        op_name = getattr(operation, "name", "") or ""
        assert_read_only_operation(op_name)

        # Also inspect the SOAP Body child element name directly in the outgoing XML envelope.
        body = envelope.find("{http://schemas.xmlsoap.org/soap/envelope/}Body")
        if body is None:
            body = envelope.find("{http://www.w3.org/2003/05/soap-envelope}Body")
        if body is not None and len(body) > 0:
            body_op = etree.QName(body[0]).localname
            assert_read_only_operation(body_op)

        return envelope, http_headers


@dataclass(frozen=True, slots=True)
class RtuMttConfig:
    api_url: str
    wsdl_url: str
    login: str
    password: str
    verify_ssl: bool = True

    def __repr__(self) -> str:
        return (
            f"RtuMttConfig(api_url={self.api_url!r}, wsdl_url={self.wsdl_url!r}, "
            f"login={self.login!r}, password={'***' if self.password else ''!r}, "
            f"verify_ssl={self.verify_ssl!r})"
        )


def parse_rtu_config(raw: Mapping[str, str]) -> RtuMttConfig:
    api_url = (raw.get("rtu_api_url") or "").strip().rstrip("/")
    wsdl_url = normalize_rtu_wsdl_url(api_url)

    login = (raw.get("rtu_api_login") or "").strip()
    password = raw.get("rtu_api_password") or ""
    verify_ssl = _parse_bool(raw.get("rtu_verify_ssl"), default=True)

    if not login or not password:
        raise RtuConfigError(
            "Не заданы логин и пароль для API Satel RTU MTT 2.2. "
            "Заполните их в настройках блока «Софтсвитч РТУ»."
        )

    return RtuMttConfig(
        api_url=api_url,
        wsdl_url=wsdl_url,
        login=login,
        password=password,
        verify_ssl=verify_ssl,
    )


async def load_rtu_config(pool: asyncpg.Pool) -> RtuMttConfig:
    """Load validated Satel RTU MTT 2.2 SOAP v.2 settings from core.block_group_settings."""
    raw = await get_group_settings_raw(pool, RTU_GROUP_ID)
    return parse_rtu_config(raw)


class RtuMttSoapClient:
    """Strictly read-only async SOAP API v.2 client for Satel RTU MTT 2.2."""

    def __init__(
        self,
        config: RtuMttConfig,
        *,
        timeout: httpx.Timeout | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sync_wsdl_transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.config = config
        self._timeout = timeout or httpx.Timeout(connect=10.0, read=60.0, write=15.0, pool=10.0)
        self._transport = transport
        self._sync_wsdl_transport = sync_wsdl_transport
        self._http_client: httpx.AsyncClient | None = None
        self._wsdl_http_client: httpx.Client | None = None
        self._soap_client: AsyncClient | None = None
        self._soap_service: Any | None = None
        self._object_id_cache: dict[tuple[str, str | None, str | None, str | None], str] = {}

    async def __aenter__(self) -> RtuMttSoapClient:
        # Validate target URL and DNS resolution before opening any network socket (SSRF guard).
        await asyncio.to_thread(
            validate_rtu_url_target,
            self.config.wsdl_url,
            resolve_dns=(self._transport is None),
        )

        headers = {"User-Agent": self._user_agent()}

        def _guard_sync_wsdl_request(request: httpx.Request) -> None:
            validate_rtu_url_target(
                str(request.url),
                resolve_dns=(self._sync_wsdl_transport is None),
            )

        async def _guard_async_http_request(request: httpx.Request) -> None:
            await asyncio.to_thread(
                validate_rtu_url_target,
                str(request.url),
                resolve_dns=(self._transport is None),
            )

        self._http_client = httpx.AsyncClient(
            headers=headers,
            verify=self.config.verify_ssl,
            timeout=self._timeout,
            follow_redirects=False,
            transport=self._transport,
            event_hooks={"request": [_guard_async_http_request]},
        )
        self._wsdl_http_client = httpx.Client(
            headers=headers,
            verify=self.config.verify_ssl,
            timeout=self._timeout,
            follow_redirects=False,
            transport=self._sync_wsdl_transport,
            event_hooks={"request": [_guard_sync_wsdl_request]},
        )

        try:
            # Fetch WSDL v.2 asynchronously with a strict response size cap (prevents memory exhaustion).
            wsdl_chunks = bytearray()
            async with self._http_client.stream("GET", self.config.wsdl_url) as wsdl_response:
                wsdl_response.raise_for_status()
                async for chunk in wsdl_response.aiter_bytes(chunk_size=65536):
                    if len(wsdl_chunks) + len(chunk) > MAX_RTU_WSDL_BYTES:
                        raise RuntimeError(
                            f"Размер WSDL-ответа Satel RTU превышает допустимый лимит "
                            f"({MAX_RTU_WSDL_BYTES // (1024 * 1024)} МБ)."
                        )
                    wsdl_chunks.extend(chunk)
            wsdl_stream = io.BytesIO(bytes(wsdl_chunks))

            zeep_transport = AsyncTransport(
                client=self._http_client,
                wsdl_client=self._wsdl_http_client,
            )
            zeep_settings = ZeepSettings(strict=False, xml_huge_tree=True)
            self._soap_client = AsyncClient(
                wsdl=wsdl_stream,
                transport=zeep_transport,
                settings=zeep_settings,
                plugins=self._create_soap_plugins(),
            )

            # Pin the SOAP service origin strictly to self.config.wsdl_url's scheme/host/port while
            # preserving a valid same-origin path/query (e.g. /service/service.php?soap_v2).
            # Use AsyncServiceProxy directly because zeep's create_service() returns a sync ServiceProxy.
            wsdl_address = self._soap_client.service._binding_options.get("address")
            pinned_url = pinned_rtu_service_url(self.config.wsdl_url, wsdl_address)
            self._soap_service = AsyncServiceProxy(
                self._soap_client,
                self._soap_client.service._binding,
                address=pinned_url,
            )
            return self
        except BaseException:
            await self.__aexit__(None, None, None)
            raise

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._soap_service = None
        self._soap_client = None
        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None
        if self._wsdl_http_client is not None:
            self._wsdl_http_client.close()
            self._wsdl_http_client = None

    def _user_agent(self) -> str:
        return "Finenumbers-OSS/0.1 (Satel-RTU-MTT-2.2-ReadOnly)"

    def _create_soap_plugins(self) -> list[Plugin]:
        return [_ReadOnlySoapGuardPlugin()]

    def _require_soap(self) -> AsyncClient:
        if self._soap_client is None:
            raise RuntimeError("RtuMttSoapClient must be used inside 'async with RtuMttSoapClient(...)'")
        return self._soap_client

    def _require_soap_service(self) -> Any:
        if self._soap_service is None:
            raise RuntimeError("RtuMttSoapClient must be used inside 'async with RtuMttSoapClient(...)'")
        return self._soap_service

    async def call_read_only(
        self,
        operation: str,
        *args: Any,
        node: str | int | None = None,
        **kwargs: Any,
    ) -> Any:
        """Invoke an explicitly allowlisted read-only SOAP API v.2 operation."""
        op_name = assert_read_only_operation(operation)
        service = self._require_soap_service()
        method = getattr(service, op_name)
        soap_headers = build_soap_headers(self.config.login, self.config.password, node=node)
        # In WSDL 1.1 RPC bindings (used by PHP SoapServer in RTU MTT 2.2), message parts are
        # non-nillable by default in zeep; passing xsd.Nil emits <param xsi:nil="true"/> (SOAP NULL).
        prepared_args = tuple(xsd.Nil if arg is None else arg for arg in args)
        prepared_kwargs = {k: (xsd.Nil if v is None else v) for k, v in kwargs.items()}
        try:
            return await method(*prepared_args, _soapheaders=soap_headers, **prepared_kwargs)
        except ZeepFault as exc:
            raise RtuSoapFaultError(
                f"SOAP Fault при вызове {op_name}: {exc.message}",
                code=getattr(exc, "code", None),
                detail=getattr(exc, "detail", None),
            ) from exc

    async def get_objects(
        self,
        *,
        types: Sequence[str] | None = None,
        parent_id: str | None = None,
        node: str | int | None = None,
    ) -> list[dict[str, Any]]:
        """Call `getObjects(p_types, p_parent_id)` to list available RTU MTT 2.2 objects.

        Per RTU MTT 2.2 API docs (p. 32), Python callers should pass an empty value when not filtering by type.
        """
        p_types: Any = {"item": list(types)} if types else ""
        raw = await self.call_read_only("getObjects", p_types, parent_id, node=node)
        return normalize_objects(raw)

    async def get_object_id(
        self,
        title: str,
        *,
        path: str | None = None,
        obj_type: str | None = None,
        parent_id: str | None = None,
        use_cache: bool = True,
        node: str | int | None = None,
    ) -> str:
        """Resolve an RTU MTT 2.2 object identifier (`hi`) by title/path and cache it per session."""
        cache_key = (title, path, obj_type, parent_id)
        if use_cache and cache_key in self._object_id_cache:
            return self._object_id_cache[cache_key]

        raw = await self.call_read_only(
            "getObjectId",
            title,
            path,
            obj_type,
            parent_id,
            node=node,
        )
        object_id = "" if raw is None else str(raw).strip()
        if use_cache and object_id:
            self._object_id_cache[cache_key] = object_id
        return object_id

    async def describe_object(
        self,
        object_id: str,
        *,
        node: str | int | None = None,
    ) -> dict[str, Any]:
        """Call `describeObject(p_object_id)`."""
        raw = await self.call_read_only("describeObject", object_id, node=node)
        plain = _to_plain(raw)
        return dict(plain) if isinstance(plain, Mapping) else {}

    async def describe_table(
        self,
        object_id: str,
        *,
        node: str | int | None = None,
    ) -> dict[str, Any]:
        """Call `describeTable(p_object_id)` and return normalized table + column descriptors."""
        raw = await self.call_read_only("describeTable", object_id, node=node)
        return normalize_table_descriptor(raw)

    async def describe_procedure(
        self,
        object_id: str,
        *,
        node: str | int | None = None,
    ) -> dict[str, Any]:
        """Call `describeProcedure(p_object_id)` (metadata inspection only — never executes procedures)."""
        raw = await self.call_read_only("describeProcedure", object_id, node=node)
        plain = _to_plain(raw)
        return dict(plain) if isinstance(plain, Mapping) else {}

    async def describe_procedure_context(
        self,
        object_id: str,
        *,
        node: str | int | None = None,
    ) -> dict[str, Any]:
        """Call `describeProcedureContext(p_object_id)` (metadata inspection only)."""
        raw = await self.call_read_only("describeProcedureContext", object_id, node=node)
        plain = _to_plain(raw)
        return dict(plain) if isinstance(plain, Mapping) else {}

    async def get_lookup(
        self,
        object_id: str,
        column_name: str,
        *,
        node: str | int | None = None,
    ) -> list[dict[str, Any]]:
        """Call `getLookup(p_object_id, p_column_nm)` for columns with `have_lookup=1`."""
        raw = await self.call_read_only("getLookup", object_id, column_name, node=node)
        return normalize_lookup(raw)

    async def get_lookup_map(
        self,
        object_id: str,
        column_name: str,
        *,
        node: str | int | None = None,
    ) -> dict[str, str]:
        """Return `getLookup` result as a `{str(key): str(value)}` dictionary."""
        items = await self.get_lookup(object_id, column_name, node=node)
        return {
            str(item["key"]): "" if item.get("value") is None else str(item["value"])
            for item in items
            if item.get("key") is not None
        }

    async def count_rowset(
        self,
        table_hi: str,
        *,
        filter_spec: Mapping[str, Any] | None = None,
        node: str | int | None = None,
    ) -> int:
        """Call `countRowset(p_table_hi, p_filter)` and return the integer row count."""
        raw = await self.call_read_only(
            "countRowset",
            table_hi,
            _prepare_soap_filter(filter_spec),
            node=node,
        )
        return int(raw or 0)

    async def select_rowset(
        self,
        table_hi: str,
        *,
        filter_spec: Mapping[str, Any] | None = None,
        sort: Sequence[Mapping[str, str]] | None = None,
        limit: int | None = None,
        offset: int | None = None,
        columns: Sequence[str] | None = None,
        node: str | int | None = None,
    ) -> list[dict[str, Any]]:
        """Call `selectRowset(p_table_hi, p_filter, p_sort, p_limit, p_offset, p_columns)`.

        Enforces the RTU MTT 2.2 rule (API docs pp. 37-38) that `p_limit` and `p_offset` must
        either both be non-null or both be null (when `limit` is provided without `offset`,
        `offset` automatically defaults to `0`).
        """
        if offset is not None and limit is None:
            raise ValueError(
                "В RTU MTT 2.2 нельзя передавать offset без limit: оба параметра должны быть заданы или оба None."
            )
        if limit is not None:
            if limit <= 0:
                raise ValueError("limit должен быть положительным целым числом.")
            if offset is None:
                offset = 0
            if offset < 0:
                raise ValueError("offset не может быть отрицательным.")

        # Real Satel RTU MTT 2.2 WSDL defines `p_sort` as `sort(item: sort_item[])`
        # and `p_columns` as `column_list(item: xsd:string[])`.
        sort_payload: dict[str, Any] | None = None
        if sort is not None:
            sort_items: list[dict[str, str]] = []
            for entry in sort:
                col = str(entry["column"])
                direction = str(entry.get("dir", "asc")).strip().lower()
                if direction not in VALID_SORT_DIRS:
                    raise ValueError(f"Некорректное направление сортировки: {direction!r} (ожидается asc/desc).")
                sort_items.append({"column": col, "dir": direction})
            if sort_items:
                sort_payload = {"item": sort_items}

        columns_payload: dict[str, Any] | None = {"item": list(columns)} if columns else None

        raw = await self.call_read_only(
            "selectRowset",
            table_hi,
            _prepare_soap_filter(filter_spec),
            sort_payload,
            limit,
            offset,
            columns_payload,
            node=node,
        )
        return normalize_rowset(raw)

    async def iter_rowset(
        self,
        table_hi: str,
        *,
        filter_spec: Mapping[str, Any] | None = None,
        sort: Sequence[Mapping[str, str]] | None = None,
        columns: Sequence[str] | None = None,
        page_size: int = 500,
        max_rows: int | None = None,
        dedup_key: str | None = None,
        max_pages: int = 2000,
        node: str | int | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream all rows of a table via paginated `selectRowset` calls (strictly read-only)."""
        if page_size <= 0:
            raise ValueError("page_size должен быть положительным целым числом.")
        if max_rows is not None and max_rows < 0:
            raise ValueError("max_rows не может быть отрицательным.")
        if max_pages <= 0:
            raise ValueError("max_pages должен быть положительным целым числом.")

        offset = 0
        yielded = 0
        pages_fetched = 0
        seen_pks: set[str] = set()
        while True:
            if max_rows is not None and yielded >= max_rows:
                return
            if pages_fetched >= max_pages:
                logger.warning(
                    "RTU iter_rowset(%s) reached max_pages=%d safety cap (yielded=%d); stopping pagination",
                    table_hi,
                    max_pages,
                    yielded,
                )
                return
            current_limit = page_size
            if max_rows is not None:
                current_limit = min(page_size, max_rows - yielded)

            batch = await self.select_rowset(
                table_hi,
                filter_spec=filter_spec,
                sort=sort,
                limit=current_limit,
                offset=offset,
                columns=columns,
                node=node,
            )
            pages_fetched += 1
            if not batch:
                return
            page_new_rows = 0
            for row in batch:
                if max_rows is not None and yielded >= max_rows:
                    return
                if dedup_key is not None:
                    pk_val = row.get(dedup_key)
                    if pk_val is not None:
                        pk_str = str(pk_val)
                        if pk_str in seen_pks:
                            continue
                        seen_pks.add(pk_str)
                page_new_rows += 1
                yield row
                yielded += 1
            if dedup_key is not None and page_new_rows == 0:
                logger.warning(
                    "RTU iter_rowset(%s) page at offset=%d contained only duplicate %r keys; stopping pagination",
                    table_hi,
                    offset,
                    dedup_key,
                )
                return
            if len(batch) < current_limit:
                return
            offset += len(batch)


def _is_ssl_error(exc: BaseException) -> bool:
    cur: BaseException | None = exc
    while cur is not None:
        if isinstance(cur, ssl.SSLError):
            return True
        if "CERTIFICATE_VERIFY_FAILED" in str(cur) or "SSL" in type(cur).__name__.upper():
            return True
        cur = cur.__cause__ or cur.__context__
    return False


async def check_rtu_mtt_connection(
    effective: Mapping[str, str],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ConnectionTestResult:
    """Strictly read-only SOAP v.2 connectivity & auth probe for Satel RTU MTT 2.2.

    Loads `?wsdl_v2` and executes `getObjects` (read-only) with `auth:Login` / `auth:Password`
    SOAP headers to verify both network/TLS reachability and credential validity without
    modifying any data on the softswitch.
    """
    try:
        cfg = parse_rtu_config(effective)
    except RtuConfigError as exc:
        return ConnectionTestResult(ok=False, message=str(exc))

    timeout = httpx.Timeout(connect=10.0, read=15.0, write=10.0, pool=10.0)
    try:
        async with RtuMttSoapClient(cfg, timeout=timeout, transport=transport) as client:
            objects = await client.get_objects()
        return ConnectionTestResult(
            ok=True,
            message=(
                f"Подключение и авторизация в РТУ МТТ 2.2 (SOAP v.2) успешны "
                f"(доступно объектов: {len(objects)})."
            ),
            details={"wsdl_url": cfg.wsdl_url, "objects_count": len(objects)},
        )
    except RtuConfigError as exc:
        return ConnectionTestResult(
            ok=False,
            message=str(exc),
            details={"wsdl_url": cfg.wsdl_url},
        )
    except RtuSoapFaultError as exc:
        return ConnectionTestResult(
            ok=False,
            message=f"Ошибка авторизации или SOAP Fault от РТУ МТТ 2.2: {exc}",
            details={"wsdl_url": cfg.wsdl_url},
        )
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        return ConnectionTestResult(
            ok=False,
            message=f"Веб-сервер РТУ МТТ 2.2 вернул HTTP {code} при обращении к {cfg.wsdl_url}.",
            details={"wsdl_url": cfg.wsdl_url, "http_status": code},
        )
    except httpx.TimeoutException:
        return ConnectionTestResult(
            ok=False,
            message=f"Таймаут подключения к РТУ МТТ 2.2 ({cfg.wsdl_url}).",
            details={"wsdl_url": cfg.wsdl_url},
        )
    except httpx.RequestError as exc:
        if _is_ssl_error(exc):
            return ConnectionTestResult(
                ok=False,
                message=(
                    "Ошибка проверки SSL/TLS-сертификата РТУ МТТ 2.2. "
                    "Если используется самоподписанный сертификат во внутренней сети, "
                    "снимите галочку «Проверять SSL-сертификат (TLS)»."
                ),
                details={"wsdl_url": cfg.wsdl_url},
            )
        return ConnectionTestResult(
            ok=False,
            message=f"Не удалось подключиться к {cfg.wsdl_url} ({type(exc).__name__}).",
            details={"wsdl_url": cfg.wsdl_url},
        )
    except (etree.XMLSyntaxError, ZeepError) as exc:
        return ConnectionTestResult(
            ok=False,
            message=f"Ответ от {cfg.wsdl_url} не является корректным WSDL v.2 / SOAP XML ({exc}).",
            details={"wsdl_url": cfg.wsdl_url},
        )


RTU_TERMINAL_EQUIPMENT_TYPE = 6
_EQUIPMENT_TOGGLE_SELECT_COLUMNS: tuple[str, ...] = (
    "gateway_id",
    "enable",
    "equipment_type",
    "endpoint_number",
    "gateway_name",
    "description",
    "ts",
)


class RtuEquipmentToggleConflictError(RuntimeError):
    """Raised when live RTU state conflicts with the requested terminal equipment toggle."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        actual_enabled: bool | None = None,
        actual_updated_at_rtu: str | None = None,
        equipment_name: str | None = None,
        client_description: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.actual_enabled = actual_enabled
        self.actual_updated_at_rtu = actual_updated_at_rtu
        self.equipment_name = equipment_name
        self.client_description = client_description


class RtuEquipmentVerificationError(RuntimeError):
    """Raised when the mandatory control read-after-write in RTU does not confirm the new status."""

    def __init__(
        self,
        message: str,
        *,
        affected_rows: int,
        before_enabled: bool,
        actual_enabled: bool | None = None,
        actual_updated_at_rtu: str | None = None,
        equipment_name: str | None = None,
        client_description: str | None = None,
    ) -> None:
        super().__init__(message)
        self.affected_rows = affected_rows
        self.before_enabled = before_enabled
        self.actual_enabled = actual_enabled
        self.actual_updated_at_rtu = actual_updated_at_rtu
        self.equipment_name = equipment_name
        self.client_description = client_description


@dataclass(frozen=True, slots=True)
class RtuEquipmentToggleResult:
    """Verified outcome of toggling a single RTU terminal equipment `enable` flag."""

    equipment_id: int
    equipment_name: str
    endpoint_number: str
    client_description: str | None
    before_enabled: bool
    after_enabled: bool
    target_enabled: bool
    affected_rows: int
    verified: bool
    updated_at_rtu: str | None


@dataclass(frozen=True, slots=True)
class _AllowedEquipmentEnableUpdate:
    table_hi: str
    equipment_id: int
    endpoint_number: str
    target_value: str  # strictly "0" or "1"


def _xml_children_by_localname(parent: etree._Element, localname: str) -> list[etree._Element]:
    return [child for child in parent if isinstance(child.tag, str) and etree.QName(child).localname == localname]


def _xml_first_child_text(parent: etree._Element, localname: str) -> str | None:
    matches = _xml_children_by_localname(parent, localname)
    if not matches:
        return None
    return (matches[0].text or "").strip()


class _EquipmentEnableOnlySoapGuardPlugin(Plugin):
    """Strict XML egress guard allowing ONLY read-only SOAP methods plus a single-row `enable` update.

    Unconditionally blocks `deleteRowset`, `insertRowset`, `transaction`, `call`, `callContext`,
    `callButton`, multi-row updates, any column other than `enable`, and any filter that does not
    simultaneously constrain `gateway_id`, `equipment_type = 6`, and `endpoint_number`.
    """

    def __init__(self) -> None:
        self._armed: _AllowedEquipmentEnableUpdate | None = None

    def arm(self, spec: _AllowedEquipmentEnableUpdate) -> None:
        if spec.target_value not in ("0", "1"):
            raise RtuReadOnlyViolation(f"Недопустимое значение флага enable: {spec.target_value!r}.")
        if spec.equipment_id <= 0 or not spec.table_hi.strip() or not spec.endpoint_number.strip():
            raise RtuReadOnlyViolation("Некорректные параметры для точечного переключения enable в РТУ.")
        self._armed = spec

    def disarm(self) -> None:
        self._armed = None

    def egress(
        self,
        envelope: etree._Element,
        http_headers: dict[str, str],
        operation: Any,
        binding_options: dict[str, Any],
    ) -> tuple[etree._Element, dict[str, str]]:
        op_name = (getattr(operation, "name", "") or "").strip()
        body = envelope.find("{http://schemas.xmlsoap.org/soap/envelope/}Body")
        if body is None:
            body = envelope.find("{http://www.w3.org/2003/05/soap-envelope}Body")
        if body is None or len(body) == 0:
            raise RtuReadOnlyViolation("Пустое тело SOAP-запроса запрещено.")

        body_el = body[0]
        body_op = etree.QName(body_el).localname

        if op_name in ALLOWED_READ_ONLY_OPERATIONS and body_op in ALLOWED_READ_ONLY_OPERATIONS:
            return envelope, http_headers

        if op_name != "updateRowset" or body_op != "updateRowset":
            raise RtuReadOnlyViolation(
                f"SOAP-операция {op_name or body_op!r} запрещена: разрешено только изменение флага enable "
                "через updateRowset (удаление/создание/вызов процедур строго запрещены)."
            )

        spec = self._armed
        if spec is None:
            raise RtuReadOnlyViolation(
                "Несанкционированный вызов updateRowset: XML-гвард не активирован для точечного переключения."
            )

        table_hi = _xml_first_child_text(body_el, "p_table_hi")
        if table_hi != spec.table_hi:
            raise RtuReadOnlyViolation(
                f"updateRowset разрешён только для таблицы «Оборудование» ({spec.table_hi!r}), "
                f"получено {table_hi!r}."
            )

        rowset_els = _xml_children_by_localname(body_el, "p_rowset")
        if len(rowset_els) != 1:
            raise RtuReadOnlyViolation("updateRowset должен содержать ровно один элемент p_rowset.")
        row_els = _xml_children_by_localname(rowset_els[0], "item")
        if len(row_els) != 1:
            raise RtuReadOnlyViolation(
                f"updateRowset разрешён строго для 1 объекта (строк в p_rowset: {len(row_els)})."
            )
        col_els = _xml_children_by_localname(row_els[0], "item")
        if len(col_els) != 1:
            raise RtuReadOnlyViolation(
                f"updateRowset разрешает менять строго 1 колонку enable (передано колонок: {len(col_els)})."
            )
        col_name = _xml_first_child_text(col_els[0], "name")
        col_val = _xml_first_child_text(col_els[0], "value")
        if col_name != "enable" or col_val != spec.target_value:
            raise RtuReadOnlyViolation(
                f"Запрещённое изменение колонки в updateRowset: {col_name!r}={col_val!r} "
                f"(разрешено строго enable={spec.target_value!r})."
            )

        filter_els = _xml_children_by_localname(body_el, "p_filter")
        if len(filter_els) != 1:
            raise RtuReadOnlyViolation("updateRowset без обязательного p_filter строго запрещён.")
        flt_el = filter_els[0]
        if _xml_first_child_text(flt_el, "type") != "agg" or _xml_first_child_text(flt_el, "operator") != "and":
            raise RtuReadOnlyViolation("p_filter в updateRowset должен быть агрегирующим фильтром AND.")
        childs_els = _xml_children_by_localname(flt_el, "childs")
        if len(childs_els) != 1:
            raise RtuReadOnlyViolation("p_filter в updateRowset должен содержать обязательные условия childs.")
        cond_items = _xml_children_by_localname(childs_els[0], "item")
        found_conds: set[tuple[str, str, str]] = set()
        for cond_el in cond_items:
            if _xml_first_child_text(cond_el, "type") != "cond":
                raise RtuReadOnlyViolation("Все дочерние узлы p_filter должны иметь type='cond'.")
            c_col = _xml_first_child_text(cond_el, "column") or ""
            c_op = _xml_first_child_text(cond_el, "operator") or ""
            c_val = _xml_first_child_text(cond_el, "value") or ""
            found_conds.add((c_col, c_op, c_val))

        expected_conds = {
            ("gateway_id", "=", str(spec.equipment_id)),
            ("equipment_type", "=", str(RTU_TERMINAL_EQUIPMENT_TYPE)),
            ("endpoint_number", "=", spec.endpoint_number),
        }
        if len(cond_items) != 3 or found_conds != expected_conds:
            raise RtuReadOnlyViolation(
                "p_filter в updateRowset обязан точно ограничивать gateway_id, "
                "equipment_type=6 и endpoint_number."
            )

        return envelope, http_headers


class _RtuEquipmentToggleSoapClient(RtuMttSoapClient):
    """Internal SOAP client restricted strictly to read-only calls + single-row `enable` toggle."""

    def __init__(
        self,
        config: RtuMttConfig,
        *,
        timeout: httpx.Timeout | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sync_wsdl_transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._toggle_guard = _EquipmentEnableOnlySoapGuardPlugin()
        super().__init__(
            config,
            timeout=timeout,
            transport=transport,
            sync_wsdl_transport=sync_wsdl_transport,
        )

    def _user_agent(self) -> str:
        return "Finenumbers-OSS/0.1 (Satel-RTU-MTT-2.2-EnableToggle)"

    def _create_soap_plugins(self) -> list[Plugin]:
        return [self._toggle_guard]

    async def update_single_terminal_enable(
        self,
        *,
        table_hi: str,
        equipment_id: int,
        endpoint_number: str,
        target_enabled: bool,
        node: str | int | None = None,
    ) -> int:
        """Invoke `updateRowset` strictly for `enable` on a single terminal equipment row."""
        service = self._require_soap_service()
        target_val = "1" if target_enabled else "0"
        spec = _AllowedEquipmentEnableUpdate(
            table_hi=table_hi,
            equipment_id=equipment_id,
            endpoint_number=endpoint_number,
            target_value=target_val,
        )
        rowset_payload = {
            "item": [
                {
                    "item": [
                        {"name": "enable", "value": target_val},
                    ]
                }
            ]
        }
        filter_payload = _prepare_soap_filter(
            agg_filter(
                "and",
                [
                    cond_filter("gateway_id", "=", str(equipment_id)),
                    cond_filter("equipment_type", "=", str(RTU_TERMINAL_EQUIPMENT_TYPE)),
                    cond_filter("endpoint_number", "=", endpoint_number),
                ],
            )
        )
        soap_headers = build_soap_headers(self.config.login, self.config.password, node=node)
        self._toggle_guard.arm(spec)
        try:
            raw = await service.updateRowset(
                table_hi,
                rowset_payload,
                filter_payload,
                _soapheaders=soap_headers,
            )
            return int(raw or 0)
        except ZeepFault as exc:
            raise RtuSoapFaultError(
                f"SOAP Fault при вызове updateRowset: {exc.message}",
                code=getattr(exc, "code", None),
                detail=getattr(exc, "detail", None),
            ) from exc
        finally:
            self._toggle_guard.disarm()


def _resolve_equipment_table_hi(objects: Sequence[Mapping[str, Any]]) -> str:
    tables = [obj for obj in objects if (obj.get("type") or "").strip().lower() == "table"]
    for obj in tables:
        path = (obj.get("path") or "").strip().lower()
        if path in ("оборудование;оборудование", "equipment;equipment") and obj.get("object_id"):
            return str(obj["object_id"]).strip()
    for obj in tables:
        title = (obj.get("title") or "").strip().lower()
        if title in ("оборудование", "equipment") and obj.get("object_id"):
            return str(obj["object_id"]).strip()
    raise RuntimeError(
        "Не удалось найти таблицу «Оборудование» в каталоге объектов РТУ МТТ 2.2 (getObjects)."
    )


def _parse_rtu_enable_bool(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    s = "" if raw is None else str(raw).strip().lower()
    return s in ("1", "true", "yes", "да", "on")


async def set_rtu_terminal_equipment_enabled(
    config: RtuMttConfig,
    *,
    equipment_id: int,
    endpoint_number: str,
    target_enabled: bool,
    timeout: httpx.Timeout | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    sync_wsdl_transport: httpx.BaseTransport | None = None,
) -> RtuEquipmentToggleResult:
    """Safely toggle `enable` on a single RTU terminal equipment object with pre-flight & control reads.

    1. Live pre-flight `selectRowset` verifying exact row identity, `equipment_type == 6`, and `endpoint_number`.
    2. Single-column `updateRowset` (`enable` only) guarded at XML egress by `_EquipmentEnableOnlySoapGuardPlugin`.
    3. Mandatory control read-after-write `selectRowset` confirming that `enable` in RTU equals `target_enabled`.
    """
    if equipment_id <= 0:
        raise ValueError("Некорректный идентификатор оборудования РТУ (equipment_id).")
    clean_number = endpoint_number.strip()
    if not clean_number:
        raise ValueError("Не указан номер оконечного оборудования (endpoint_number).")

    eff_timeout = timeout or httpx.Timeout(connect=10.0, read=30.0, write=15.0, pool=10.0)
    async with _RtuEquipmentToggleSoapClient(
        config,
        timeout=eff_timeout,
        transport=transport,
        sync_wsdl_transport=sync_wsdl_transport,
    ) as client:
        objects = await client.get_objects()
        equipment_hi = _resolve_equipment_table_hi(objects)

        # 1. Pre-flight live read directly from RTU
        before_rows = await client.select_rowset(
            equipment_hi,
            filter_spec=cond_filter("gateway_id", "=", str(equipment_id)),
            columns=_EQUIPMENT_TOGGLE_SELECT_COLUMNS,
        )
        if len(before_rows) == 0:
            raise RtuEquipmentToggleConflictError(
                f"Оборудование с ID {equipment_id} не найдено в РТУ МТТ 2.2.",
                code="not_found",
            )
        if len(before_rows) > 1:
            raise RtuEquipmentToggleConflictError(
                f"РТУ вернул неоднозначный результат ({len(before_rows)} записей) для ID {equipment_id}.",
                code="ambiguous",
            )

        before_row = before_rows[0]
        raw_type = str(before_row.get("equipment_type") or "").strip()
        try:
            live_type = int(raw_type)
        except ValueError:
            live_type = -1
        live_name = str(before_row.get("gateway_name") or "").strip()
        live_desc = str(before_row.get("description") or "").strip() or None
        live_ts = str(before_row.get("ts") or "").strip() or None
        before_enabled = _parse_rtu_enable_bool(before_row.get("enable"))

        if live_type != RTU_TERMINAL_EQUIPMENT_TYPE:
            raise RtuEquipmentToggleConflictError(
                f"Операция запрещена: объект ID {equipment_id} в РТУ имеет тип {raw_type!r}, "
                "а переключение разрешено строго для оконечного оборудования (тип 6).",
                code="wrong_type",
                actual_enabled=before_enabled,
                actual_updated_at_rtu=live_ts,
                equipment_name=live_name,
                client_description=live_desc,
            )

        live_number = str(before_row.get("endpoint_number") or "").strip()
        if live_number != clean_number:
            raise RtuEquipmentToggleConflictError(
                f"Номер оборудования ID {equipment_id} в РТУ изменился "
                f"(в РТУ: {live_number or '—'}, ожидался: {clean_number}). Обновите данные оборудования.",
                code="number_mismatch",
                actual_enabled=before_enabled,
                actual_updated_at_rtu=live_ts,
                equipment_name=live_name,
                client_description=live_desc,
            )

        if before_enabled == target_enabled:
            state_label = "Активно" if before_enabled else "Неактивно"
            raise RtuEquipmentToggleConflictError(
                f"Оборудование {live_name or f'ID {equipment_id}'} ({clean_number}) в РТУ уже находится "
                f"в статусе «{state_label}».",
                code="already_in_target_state",
                actual_enabled=before_enabled,
                actual_updated_at_rtu=live_ts,
                equipment_name=live_name,
                client_description=live_desc,
            )

        # 2. Single-column updateRowset (enable only)
        affected_rows = await client.update_single_terminal_enable(
            table_hi=equipment_hi,
            equipment_id=equipment_id,
            endpoint_number=clean_number,
            target_enabled=target_enabled,
        )

        # 3. Mandatory control read-after-write directly from RTU
        after_rows = await client.select_rowset(
            equipment_hi,
            filter_spec=cond_filter("gateway_id", "=", str(equipment_id)),
            columns=_EQUIPMENT_TOGGLE_SELECT_COLUMNS,
        )
        if len(after_rows) != 1:
            raise RtuEquipmentVerificationError(
                f"Контрольный запрос к РТУ после обновления вернул {len(after_rows)} записей "
                f"для ID {equipment_id} (ожидалась 1).",
                affected_rows=affected_rows,
                before_enabled=before_enabled,
                actual_enabled=None,
                equipment_name=live_name,
                client_description=live_desc,
            )

        after_row = after_rows[0]
        after_enabled = _parse_rtu_enable_bool(after_row.get("enable"))
        after_type = str(after_row.get("equipment_type") or "").strip()
        after_number = str(after_row.get("endpoint_number") or "").strip()
        after_ts = str(after_row.get("ts") or "").strip() or live_ts
        after_name = str(after_row.get("gateway_name") or "").strip() or live_name
        after_desc = str(after_row.get("description") or "").strip() or live_desc

        if (
            affected_rows != 1
            or after_enabled != target_enabled
            or after_type != str(RTU_TERMINAL_EQUIPMENT_TYPE)
            or after_number != clean_number
        ):
            expected_label = "Активно" if target_enabled else "Неактивно"
            actual_label = "Активно" if after_enabled else "Неактивно"
            raise RtuEquipmentVerificationError(
                f"Контрольная проверка в РТУ не подтвердила изменение статуса "
                f"(updateRowset={affected_rows}, ожидалось «{expected_label}», "
                f"фактически в РТУ «{actual_label}»).",
                affected_rows=affected_rows,
                before_enabled=before_enabled,
                actual_enabled=after_enabled,
                actual_updated_at_rtu=after_ts,
                equipment_name=after_name,
                client_description=after_desc,
            )

        return RtuEquipmentToggleResult(
            equipment_id=equipment_id,
            equipment_name=after_name,
            endpoint_number=clean_number,
            client_description=after_desc,
            before_enabled=before_enabled,
            after_enabled=after_enabled,
            target_enabled=target_enabled,
            affected_rows=affected_rows,
            verified=True,
            updated_at_rtu=after_ts,
        )
