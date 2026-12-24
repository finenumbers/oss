from __future__ import annotations

import asyncio
import ipaddress
import logging
import math
import socket
from collections import Counter
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit

import httpx

from app.core.block_contract import ConnectionTestResult
from blocks.numbering.providers.base import (
    ProgressCallback,
    ProviderFetchResult,
    RawNumberItem,
    normalize_ru_phone,
    to_decimal_price,
)

logger = logging.getLogger("oss.numbering.exolve")

EXOLVE_PROVIDER_ID = "exolve"
EXOLVE_PROVIDER_LABEL = "MTS Exolve"
EXOLVE_DEFAULT_URL = "https://api.exolve.ru"
EXOLVE_DOCS_URL = "https://exolve.ru/docs/ru/api-reference/numbering-api/"

# Strict runtime allowlist of read-only MTS Exolve Numbering API POST paths.
# Mutating methods (`Lock`, `Unlock`, `Buy`, `Delete`, `SetCallForwarding`,
# `DeleteCallForwarding`, `SetAmdState`) and paths outside this set are forbidden.
_ALLOWED_POST_PATHS: frozenset[str] = frozenset(
    {
        "/number/reference/v1/GetList",
        "/number/v1/GetFree",
        "/number/customer/v1/GetList",
    }
)

_DEFAULT_RUSSIA_REGION_ID = 10084
_REGIONAL_RU_TYPE_NAMES: frozenset[str] = frozenset({"DEF", "ABC"})
_FEDERAL_RU_TYPE_NAMES: frozenset[str] = frozenset({"KDU", "UAN"})
_FALLBACK_TYPES: tuple[tuple[int, str], ...] = (
    (1104, "DEF"),
    (1105, "ABC"),
    (1106, "KDU"),
    (1723, "UAN"),
)

_FREE_ADAPTIVE_LIMITS: tuple[int, ...] = (1_000, 500, 200, 100, 50)
_PURCHASED_ADAPTIVE_LIMITS: tuple[int, ...] = (1_000, 500, 200, 100, 50)
_CANDIDATE_SILENT_CAPS: frozenset[int] = frozenset({25, 50, 100, 200, 250, 500})
_FREE_CONCURRENCY = 8
_MAX_MASK_DEPTH = 3
_MAX_PAGES_PER_SLICE = 2_000
_STALE_PAGES_LIMIT = 2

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


class ExolveConfigError(RuntimeError):
    """Raised when MTS Exolve API connection settings are missing or invalid."""


class ExolveApiError(RuntimeError):
    """Raised when MTS Exolve API returns an HTTP error or invalid payload."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _parse_bool(raw: str | None, *, default: bool = True) -> bool:
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clean_bearer_token(raw_token: str | None) -> str:
    token = (raw_token or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return token


def _assert_allowed_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    host_label: str,
) -> None:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    if (
        ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
        or (
            isinstance(ip, ipaddress.IPv4Address)
            and (ip in _ZERO_NETWORK_V4 or ip in _CGNAT_NETWORK_V4)
        )
        or (
            isinstance(ip, ipaddress.IPv6Address)
            and (ip in _NAT64_NETWORK_V6 or ip in _SITE_LOCAL_NETWORK_V6)
        )
    ):
        raise ExolveConfigError(
            f"Адрес MTS Exolve API ({host_label}) указывает на запрещённый сетевой диапазон "
            "(loopback / link-local / metadata / служебный адрес)."
        )


def normalize_exolve_base_url(raw_url: str | None) -> str:
    """Normalize MTS Exolve API base URL into `https://{host[:port]}` without `/number/...` suffix."""
    cleaned = (raw_url or "").strip() or EXOLVE_DEFAULT_URL
    if "://" not in cleaned:
        cleaned = f"https://{cleaned}"

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise ExolveConfigError(
            f"Некорректный URL MTS Exolve API: ожидается адрес вида {EXOLVE_DEFAULT_URL}"
        )
    if parsed.username or parsed.password:
        raise ExolveConfigError(
            "Укажите API-ключ MTS Exolve в отдельном поле настроек, а не внутри URL."
        )

    try:
        port = parsed.port
    except ValueError as exc:
        raise ExolveConfigError("Некорректный порт в URL MTS Exolve API.") from exc

    host_lower = parsed.hostname.lower().rstrip(".")
    if not host_lower or host_lower in _FORBIDDEN_SSRF_HOSTNAMES:
        raise ExolveConfigError(
            f"Недопустимый хост MTS Exolve API ({parsed.hostname}): локальные и служебные адреса запрещены."
        )
    try:
        ip_obj = ipaddress.ip_address(host_lower)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        _assert_allowed_ip(ip_obj, parsed.hostname)

    netloc = parsed.hostname
    if ":" in netloc and not netloc.startswith("["):
        netloc = f"[{netloc}]"
    if port is not None:
        netloc = f"{netloc}:{port}"

    path = parsed.path.rstrip("/")
    for suffix in (
        "/number/reference/v1/getlist",
        "/number/customer/v1/getlist",
        "/number/customer/v1/getinfo",
        "/number/v1/getfree",
        "/number/reference/v1",
        "/number/customer/v1",
        "/number/v1",
        "/number",
    ):
        if path.lower().endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")

    return urlunsplit((scheme, netloc, path, "", "")).rstrip("/")


async def _validate_resolved_host_ssrf(base_url: str) -> None:
    parsed = urlsplit(base_url)
    host = parsed.hostname
    if not host:
        raise ExolveConfigError("Не указан хост MTS Exolve API.")
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        _assert_allowed_ip(ip_obj, host)
        return

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return

    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(raw_ip)
        except ValueError:
            continue
        _assert_allowed_ip(resolved_ip, f"{host} -> {raw_ip}")


@dataclass(frozen=True, slots=True)
class ExolveConfig:
    api_url: str
    api_token: str
    application_uuid: str | None = None
    verify_ssl: bool = True


def build_exolve_config(raw_settings: Mapping[str, str]) -> ExolveConfig:
    api_url = normalize_exolve_base_url(raw_settings.get("exolve_api_url"))
    api_token = _clean_bearer_token(raw_settings.get("exolve_api_token"))
    app_uuid = (raw_settings.get("exolve_application_uuid") or "").strip() or None
    verify_ssl = _parse_bool(raw_settings.get("exolve_verify_ssl"), default=True)

    if not api_token:
        raise ExolveConfigError("Не указан API-ключ (Bearer) для MTS Exolve.")

    return ExolveConfig(
        api_url=api_url,
        api_token=api_token,
        application_uuid=app_uuid,
        verify_ssl=verify_ssl,
    )


def _extract_error_message(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        if isinstance(body, Mapping):
            msg = body.get("message") or body.get("error") or body.get("detail")
            if isinstance(msg, list):
                msg = "; ".join(str(x) for x in msg if x)
            if isinstance(msg, str) and msg.strip():
                return msg.strip()
    except Exception:  # noqa: BLE001
        pass
    snippet = (resp.text or "").strip().replace("\n", " ")
    return snippet[:200] if snippet else f"HTTP {resp.status_code}"


def _format_http_error(path: str, resp: httpx.Response) -> str:
    detail = _extract_error_message(resp)
    if resp.status_code == 401:
        return (
            "Ошибка авторизации MTS Exolve (HTTP 401): "
            "проверьте актуальность API-ключа приложения (Bearer) в настройках блока."
        )
    if resp.status_code == 403:
        return (
            f"Доступ к MTS Exolve ({path}, HTTP 403) отклонён: "
            "проверьте права API-ключа приложения в личном кабинете MTS Exolve."
        )
    if resp.status_code == 404:
        return f"Эндпоинт MTS Exolve ({path}) не найден (HTTP 404): проверьте базовый URL API."
    return f"MTS Exolve ({path}) вернул HTTP {resp.status_code}: {detail}"


class ExolveApiClient:
    """Strictly read-only HTTP POST JSON client for MTS Exolve Numbering API."""

    def __init__(
        self,
        config: ExolveConfig,
        *,
        timeout: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
        rate_limit_wait_cap: float = 65.0,
    ) -> None:
        self.config = config
        self._timeout = timeout
        self._transport = transport
        self._rate_limit_wait_cap = rate_limit_wait_cap
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> ExolveApiClient:
        await self.start()
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.close()

    async def start(self) -> None:
        if self._client is not None:
            return
        if self._transport is None:
            await _validate_resolved_host_ssrf(self.config.api_url)
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(self._timeout, connect=15.0),
            verify=self.config.verify_ssl,
            follow_redirects=False,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.config.api_token}",
            },
            transport=self._transport,
        )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _require_client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("ExolveApiClient is not started")
        return self._client

    async def post_readonly(
        self,
        path: str,
        payload: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        clean_path = (path or "").strip()
        if clean_path not in _ALLOWED_POST_PATHS:
            raise ExolveApiError(
                f"Запрещённый метод MTS Exolve API ({clean_path!r}): "
                "взаимодействие с API источников нумерации разрешено строго в режиме чтения "
                "(по белому списку read-only методов)."
            )

        client = self._require_client()
        url = f"{self.config.api_url}{clean_path}"
        body = {k: v for k, v in (payload or {}).items() if v is not None}
        last_exc: Exception | None = None

        for attempt in range(4):
            try:
                resp = await client.post(
                    url,
                    json=body,
                    timeout=timeout or self._timeout,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < 3:
                    await asyncio.sleep(0.75 * (attempt + 1))
                    continue
                raise ExolveApiError(f"Сетевая ошибка MTS Exolve ({clean_path}): {exc}") from exc

            if resp.status_code in (429, 502, 503, 504) and attempt < 3:
                if resp.status_code == 429:
                    retry_after = _safe_int(resp.headers.get("Retry-After"), 0)
                    wait_sec = float(retry_after) if retry_after > 0 else 2.0 * (attempt + 1)
                    wait_sec = min(max(0.5, wait_sec), max(0.0, self._rate_limit_wait_cap))
                else:
                    wait_sec = 1.0 * (attempt + 1)
                if wait_sec > 0:
                    await asyncio.sleep(wait_sec)
                continue

            if resp.status_code >= 400:
                raise ExolveApiError(
                    _format_http_error(clean_path, resp),
                    status_code=resp.status_code,
                )

            try:
                return resp.json()
            except ValueError as exc:
                raise ExolveApiError(
                    f"Некорректный JSON-ответ от MTS Exolve ({clean_path}).",
                    status_code=resp.status_code,
                ) from exc

        raise ExolveApiError(f"Не удалось выполнить POST {clean_path}: {last_exc}")


@dataclass(frozen=True, slots=True)
class ExolveNumberType:
    type_id: int
    type_name: str


@dataclass(frozen=True, slots=True)
class ExolveCategory:
    category_id: int
    type_id: int
    category_name: str


@dataclass(frozen=True, slots=True)
class ExolveRegion:
    region_id: int
    parent_region_id: int
    region_code: str
    region_name: str
    description: str


@dataclass(slots=True)
class ExolveSession:
    client: ExolveApiClient
    config: ExolveConfig
    types: list[ExolveNumberType]
    categories_by_type: dict[int, list[ExolveCategory]]
    regions: list[ExolveRegion]
    russia_region_id: int


def _parse_reference_payload(
    payload: Any,
) -> tuple[list[ExolveNumberType], dict[int, list[ExolveCategory]], list[ExolveRegion], int]:
    if not isinstance(payload, Mapping):
        raise ExolveApiError("Неожиданный формат ответа /number/reference/v1/GetList.")

    types_by_id: dict[int, ExolveNumberType] = {}
    raw_types = payload.get("types")
    if isinstance(raw_types, list):
        for r in raw_types:
            if not isinstance(r, Mapping):
                continue
            tid = _safe_int(r.get("type_id"), 0)
            if tid <= 0:
                continue
            tname = str(r.get("type_name") or f"TYPE_{tid}").strip()
            types_by_id[tid] = ExolveNumberType(type_id=tid, type_name=tname)

    if not types_by_id:
        for tid, tname in _FALLBACK_TYPES:
            types_by_id[tid] = ExolveNumberType(type_id=tid, type_name=tname)

    types = [types_by_id[k] for k in sorted(types_by_id)]

    categories_by_type: dict[int, list[ExolveCategory]] = {}
    seen_cats: set[tuple[int, int]] = set()
    raw_cats = payload.get("categories")
    if isinstance(raw_cats, list):
        for r in raw_cats:
            if not isinstance(r, Mapping):
                continue
            cid = _safe_int(r.get("category_id"), 0)
            tid = _safe_int(r.get("type_id"), 0)
            if cid <= 0 or tid <= 0 or (tid, cid) in seen_cats:
                continue
            seen_cats.add((tid, cid))
            cname = str(r.get("category_name") or f"CAT_{cid}").strip()
            categories_by_type.setdefault(tid, []).append(
                ExolveCategory(category_id=cid, type_id=tid, category_name=cname)
            )
    for tid in categories_by_type:
        categories_by_type[tid].sort(key=lambda c: c.category_id)

    regions_by_id: dict[int, ExolveRegion] = {}
    russia_region_id = _DEFAULT_RUSSIA_REGION_ID
    raw_regions = payload.get("regions")
    if isinstance(raw_regions, list):
        for r in raw_regions:
            if not isinstance(r, Mapping):
                continue
            rid = _safe_int(r.get("region_id"), 0)
            if rid <= 0:
                continue
            parent_rid = _safe_int(r.get("parent_region_id"), 0)
            rcode = str(r.get("region_code") or "").strip()
            rname = str(r.get("region_name") or "").strip()
            desc = str(r.get("description") or "").strip()
            regions_by_id[rid] = ExolveRegion(
                region_id=rid,
                parent_region_id=parent_rid,
                region_code=rcode,
                region_name=rname,
                description=desc,
            )
            if (
                rid == _DEFAULT_RUSSIA_REGION_ID
                or rname.lower() == "russia"
                or desc.lower() == "россия"
            ):
                russia_region_id = rid

    regions = [regions_by_id[k] for k in sorted(regions_by_id)]
    return types, categories_by_type, regions, russia_region_id


def _parse_exolve_number(row: Mapping[str, Any], *, is_purchased: bool = False) -> RawNumberItem | None:
    if is_purchased:
        raw_phone = row.get("number_name")
        if raw_phone is None or str(raw_phone).strip() == "":
            raw_phone = row.get("number_code")
    else:
        raw_phone = row.get("number_code")
        if raw_phone is None or str(raw_phone).strip() == "":
            raw_phone = row.get("number_name")

    if raw_phone is None or str(raw_phone).strip() == "":
        return None

    full_number = normalize_ru_phone(None, raw_phone)
    if not full_number or not (len(full_number) == 11 and full_number.startswith("7")):
        return None

    return RawNumberItem(
        full_number=full_number,
        purchase_price=to_decimal_price(row.get("install_fee")),
        monthly_fee=to_decimal_price(row.get("subscription_fee")),
    )


def _is_regional_ru_type(num_type: ExolveNumberType) -> bool:
    return num_type.type_name.upper() in _REGIONAL_RU_TYPE_NAMES or num_type.type_id in (1104, 1105)


def _is_federal_ru_type(num_type: ExolveNumberType) -> bool:
    return num_type.type_name.upper() in _FEDERAL_RU_TYPE_NAMES or num_type.type_id in (1106, 1723)


def _get_russia_child_regions(regions: list[ExolveRegion], russia_region_id: int) -> list[ExolveRegion]:
    return [
        r
        for r in regions
        if r.parent_region_id == russia_region_id and r.region_id != russia_region_id
    ]


def _pick_preferred_probe_region_id(
    num_type: ExolveNumberType,
    regions: list[ExolveRegion],
    russia_region_id: int,
) -> int:
    if _is_federal_ru_type(num_type):
        return russia_region_id
    child_regions = _get_russia_child_regions(regions, russia_region_id)
    if not child_regions:
        return russia_region_id
    moscow = next(
        (
            r
            for r in child_regions
            if r.region_code.upper() == "MOW"
            or r.region_name.lower() == "moscow"
            or "москв" in r.description.lower()
        ),
        None,
    )
    return moscow.region_id if moscow is not None else child_regions[0].region_id


def _pick_preferred_probe_category_id(
    num_type: ExolveNumberType,
    categories_by_type: dict[int, list[ExolveCategory]],
) -> int | None:
    cats = categories_by_type.get(num_type.type_id, [])
    if not cats:
        return None
    regular = next((c for c in cats if c.category_name.upper() == "REGULAR"), None)
    return regular.category_id if regular is not None else cats[0].category_id


def _build_free_slices(
    types: list[ExolveNumberType],
    categories_by_type: dict[int, list[ExolveCategory]],
    regions: list[ExolveRegion],
    russia_region_id: int,
) -> list[tuple[ExolveNumberType, int, int | None]]:
    """Build Russian `(type, region_id, category_id)` slices for `/number/v1/GetFree`.

    MTS Exolve requires all three filters (`type_id`, `region_id`, `category_id`) together;
    omitting `region_id` or `category_id` silently returns HTTP 200 with an empty list.
    - `DEF` / `ABC`: Russian child regions (`parent_region_id == russia_region_id`) × type categories.
    - `KDU` (`8-800`) / `UAN` (`8-804`): `russia_region_id` (`10084`) × type categories.
    - Non-Russian/global regions (e.g. `Global`/`CEN`) are intentionally excluded.
    """
    child_regions = _get_russia_child_regions(regions, russia_region_id)
    regional_ids = [r.region_id for r in child_regions] if child_regions else [russia_region_id]

    slices: list[tuple[ExolveNumberType, int, int | None]] = []
    for num_type in types:
        if _is_regional_ru_type(num_type):
            target_regions = regional_ids
        elif _is_federal_ru_type(num_type):
            target_regions = [russia_region_id]
        else:
            continue

        cats = categories_by_type.get(num_type.type_id, [])
        cat_ids: list[int | None] = [c.category_id for c in cats] if cats else [None]
        for rid in target_regions:
            for cid in cat_ids:
                slices.append((num_type, rid, cid))
    return slices


def _is_soft_slice_error(exc: ExolveApiError) -> bool:
    if exc.status_code in (400, 422):
        return True
    if exc.status_code == 500 and "price not found" in str(exc).lower():
        return True
    return False


class ExolveProvider:
    """NumberingProvider adapter for MTS Exolve Numbering API (strictly read-only)."""

    id = EXOLVE_PROVIDER_ID
    label = EXOLVE_PROVIDER_LABEL

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        rate_limit_wait_cap: float = 65.0,
        free_concurrency: int = _FREE_CONCURRENCY,
    ) -> None:
        self._transport = transport
        self._rate_limit_wait_cap = rate_limit_wait_cap
        self._free_concurrency = max(1, int(free_concurrency))

    def is_configured(self, raw_settings: Mapping[str, str]) -> tuple[bool, str]:
        enabled = _parse_bool(raw_settings.get("exolve_enabled"), default=True)
        if not enabled:
            return False, "Источник MTS Exolve отключён в настройках блока."
        token = _clean_bearer_token(raw_settings.get("exolve_api_token"))
        if not token:
            return False, "Не задан API-ключ (Bearer) MTS Exolve в настройках блока «Нумерация»."
        return True, "OK"

    async def open_session(
        self,
        raw_settings: Mapping[str, str],
        on_progress: ProgressCallback,
    ) -> tuple[ExolveSession, str]:
        config = build_exolve_config(raw_settings)
        client = ExolveApiClient(
            config,
            transport=self._transport,
            rate_limit_wait_cap=self._rate_limit_wait_cap,
        )
        await client.start()
        try:
            await on_progress("40%", None, "Загрузка справочника типов и регионов MTS Exolve…")
            ref_payload = await client.post_readonly("/number/reference/v1/GetList", {})
            types, categories_by_type, regions, russia_region_id = _parse_reference_payload(ref_payload)

            type_names = ", ".join(t.type_name for t in types)
            cat_count = sum(len(v) for v in categories_by_type.values())
            parts = [
                f"типов: {len(types)} ({type_names})",
                f"категорий: {cat_count}",
                f"регионов: {len(regions)}",
            ]
            if config.application_uuid:
                parts.append(f"приложение: {config.application_uuid}")

            return (
                ExolveSession(
                    client=client,
                    config=config,
                    types=types,
                    categories_by_type=categories_by_type,
                    regions=regions,
                    russia_region_id=russia_region_id,
                ),
                "; ".join(parts),
            )
        except Exception:
            await client.close()
            raise

    async def fetch_free_numbers(
        self,
        session: ExolveSession,
        on_progress: ProgressCallback,
    ) -> ProviderFetchResult:
        items_by_number: dict[str, RawNumberItem] = {}
        skipped_non_ru = 0
        type_counts: Counter[str] = Counter()
        skipped_slices = 0
        mask_shards_total = 0

        slices = _build_free_slices(
            session.types,
            session.categories_by_type,
            session.regions,
            session.russia_region_id,
        )
        if not slices:
            return ProviderFetchResult(
                items=[],
                details="Метод: POST number/v1/GetFree; подходящих российских срезов (тип/регион/категория) не найдено",
            )

        sem = asyncio.Semaphore(self._free_concurrency)
        chosen_limit: int = _FREE_ADAPTIVE_LIMITS[-1]
        observed_server_cap: int | None = None
        checked_silent_cap_sizes: set[int] = set()
        offset_hard_capped = False
        completed_base_slices = 0
        total_base_slices = len(slices)

        def _collect(rows: list[Mapping[str, Any]], type_label: str) -> int:
            nonlocal skipped_non_ru
            before = len(items_by_number)
            for r in rows:
                item = _parse_exolve_number(r, is_purchased=False)
                if item is None:
                    skipped_non_ru += 1
                    continue
                if item.full_number not in items_by_number:
                    type_counts[type_label] += 1
                items_by_number[item.full_number] = item
            return len(items_by_number) - before

        async def _post_free(body: Mapping[str, Any]) -> list[Mapping[str, Any]]:
            async with sem:
                payload = await session.client.post_readonly("/number/v1/GetFree", body)
            if not isinstance(payload, Mapping):
                raise ExolveApiError("Неожиданный формат ответа /number/v1/GetFree.")
            raw_rows = payload.get("numbers")
            return [r for r in raw_rows if isinstance(r, Mapping)] if isinstance(raw_rows, list) else []

        async def _emit_progress() -> None:
            if on_progress is None:
                return
            pct = min(
                99 if completed_base_slices < total_base_slices else 100,
                int(round((completed_base_slices / max(1, total_base_slices)) * 100)),
            )
            shard_note = f", шардов по маске: {mask_shards_total}" if mask_shards_total else ""
            await on_progress(
                f"{pct}% ({completed_base_slices}/{total_base_slices})",
                len(items_by_number),
                f"Свободные MTS Exolve: получено {len(items_by_number)} "
                f"(срезов: {completed_base_slices}/{total_base_slices}{shard_note})",
            )

        # Step 1: Discover accepted `limit` once on the first slice before fanning out concurrently.
        def _slice_body(
            num_type: ExolveNumberType,
            region_id: int,
            category_id: int | None,
            *,
            mask: str | None = None,
        ) -> dict[str, Any]:
            body: dict[str, Any] = {
                "type_id": num_type.type_id,
                "region_id": region_id,
            }
            if category_id is not None:
                body["category_id"] = category_id
            if mask is not None:
                body["mask"] = mask
            return body

        first_slice_rows: list[Mapping[str, Any]] | None = None
        first_slice_error: ExolveApiError | None = None
        first_type, first_rid, first_cid = slices[0]
        first_base = _slice_body(first_type, first_rid, first_cid)

        for cand_limit in _FREE_ADAPTIVE_LIMITS:
            try:
                first_slice_rows = await _post_free({**first_base, "limit": cand_limit, "offset": 0})
                chosen_limit = cand_limit
                break
            except ExolveApiError as exc:
                if exc.status_code in (400, 422) and cand_limit != _FREE_ADAPTIVE_LIMITS[-1]:
                    logger.info(
                        "MTS Exolve GetFree rejected limit=%d (HTTP %s); retrying smaller limit",
                        cand_limit,
                        exc.status_code,
                    )
                    continue
                if _is_soft_slice_error(exc):
                    first_slice_error = exc
                    chosen_limit = cand_limit
                    break
                raise

        async def _subdivide_by_suffix(
            num_type: ExolveNumberType,
            region_id: int,
            category_id: int | None,
            suffix: str,
            depth: int,
        ) -> None:
            """Recursively split a capped bucket via exact suffix masks (`*0`..`*9` → `*00`..`*99`)."""
            nonlocal mask_shards_total
            if depth >= _MAX_MASK_DEPTH:
                return
            child_suffixes = [f"{d}{suffix}" for d in "0123456789"]

            async def _fetch_child(child_suf: str) -> None:
                nonlocal mask_shards_total
                mask_shards_total += 1
                mask_val = f"*{child_suf}"
                body = _slice_body(num_type, region_id, category_id, mask=mask_val)
                eff_lim = observed_server_cap or chosen_limit
                try:
                    rows = await _post_free({**body, "limit": eff_lim, "offset": 0})
                except ExolveApiError as exc:
                    if _is_soft_slice_error(exc):
                        return
                    raise
                if not rows:
                    return

                # Verify that the server actually honored suffix filtering (guards against mock/server ignoring `mask`).
                matched_suffix = 0
                for r in rows:
                    raw_code = str(r.get("number_code") or r.get("number_name") or "").strip()
                    if raw_code.endswith(child_suf):
                        matched_suffix += 1
                _collect(rows, num_type.type_name)
                if matched_suffix != len(rows):
                    return

                if len(rows) >= eff_lim and (depth + 1) < _MAX_MASK_DEPTH:
                    await _subdivide_by_suffix(num_type, region_id, category_id, child_suf, depth + 1)

            tasks = [asyncio.create_task(_fetch_child(cs)) for cs in child_suffixes]
            try:
                await asyncio.gather(*tasks)
            except Exception:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

        async def _process_slice(
            num_type: ExolveNumberType,
            region_id: int,
            category_id: int | None,
            *,
            preloaded_rows: list[Mapping[str, Any]] | None = None,
            preloaded_error: ExolveApiError | None = None,
        ) -> bool:
            """Fetch all numbers in one `(type, region, category)` slice. Returns True on success."""
            nonlocal observed_server_cap, offset_hard_capped, skipped_slices, completed_base_slices

            base_body = _slice_body(num_type, region_id, category_id)
            eff_limit = observed_server_cap or chosen_limit

            try:
                if preloaded_error is not None:
                    raise preloaded_error
                if preloaded_rows is not None:
                    first_rows = preloaded_rows
                else:
                    first_rows = await _post_free({**base_body, "limit": eff_limit, "offset": 0})
            except ExolveApiError as exc:
                if _is_soft_slice_error(exc):
                    skipped_slices += 1
                    completed_base_slices += 1
                    await _emit_progress()
                    return False
                raise

            if not first_rows:
                completed_base_slices += 1
                await _emit_progress()
                return True

            _collect(first_rows, num_type.type_name)
            offset = len(first_rows)

            # Case 1: Short page 1 matching a common page cap -> probe page 2 once per candidate size
            # to detect silent server-side page caps without wasting requests on normal short slices.
            probe_silent_cap = (
                observed_server_cap is None
                and not offset_hard_capped
                and 0 < len(first_rows) < eff_limit
                and len(first_rows) in _CANDIDATE_SILENT_CAPS
                and len(first_rows) not in checked_silent_cap_sizes
            )
            if probe_silent_cap:
                checked_silent_cap_sizes.add(len(first_rows))
            need_more = len(first_rows) >= eff_limit or probe_silent_cap

            if need_more:
                if offset_hard_capped and len(first_rows) >= eff_limit:
                    await _subdivide_by_suffix(num_type, region_id, category_id, "", 0)
                else:
                    page_num = 2
                    stale_pages = 0
                    hit_cap_need_mask = False
                    while page_num <= _MAX_PAGES_PER_SLICE:
                        try:
                            rows = await _post_free({**base_body, "limit": eff_limit, "offset": offset})
                        except ExolveApiError as exc:
                            if exc.status_code in (400, 422):
                                hit_cap_need_mask = True
                                break
                            raise

                        if not rows:
                            if page_num == 2 and len(first_rows) >= eff_limit and not probe_silent_cap:
                                # Server returned full page 1 (e.g. 1000) and empty page 2 at offset=1000:
                                # MTS Exolve hard-caps offset+limit at 1000 -> subdivide by suffix mask.
                                offset_hard_capped = True
                                hit_cap_need_mask = True
                            break

                        if probe_silent_cap:
                            eff_limit = len(first_rows)
                            observed_server_cap = eff_limit
                            probe_silent_cap = False

                        added = _collect(rows, num_type.type_name)
                        offset += len(rows)

                        if added == 0:
                            stale_pages += 1
                            if stale_pages >= _STALE_PAGES_LIMIT:
                                break
                        else:
                            stale_pages = 0

                        if len(rows) < eff_limit:
                            break
                        page_num += 1

                    if hit_cap_need_mask:
                        await _subdivide_by_suffix(num_type, region_id, category_id, "", 0)

            completed_base_slices += 1
            await _emit_progress()
            return True

        # Process slice 0 first (completes limit/cap/offset-cap detection), then run remaining slices concurrently.
        succeeded_slices = 0
        if await _process_slice(
            first_type,
            first_rid,
            first_cid,
            preloaded_rows=first_slice_rows,
            preloaded_error=first_slice_error,
        ):
            succeeded_slices += 1

        if len(slices) > 1:
            tasks = [
                asyncio.create_task(_process_slice(t, rid, cid))
                for t, rid, cid in slices[1:]
            ]
            try:
                results = await asyncio.gather(*tasks)
            except Exception:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            succeeded_slices += sum(1 for ok in results if ok)

        if succeeded_slices == 0 and first_slice_error is not None:
            raise first_slice_error

        items = list(items_by_number.values())
        with_purchase = sum(1 for i in items if i.purchase_price is not None)
        with_rent = sum(1 for i in items if i.monthly_fee is not None)
        eff_page_note = observed_server_cap or chosen_limit

        parts = [
            f"всего уникальных: {len(items)}",
            f"с ценой покупки: {with_purchase}",
            f"с абонплатой: {with_rent}",
            f"срезов: {total_base_slices}",
        ]
        if mask_shards_total > 0:
            parts.append(f"шардов по маске: {mask_shards_total}")
        if type_counts:
            breakdown = ", ".join(f"{k}={v}" for k, v in type_counts.most_common())
            parts.append(f"по типам: {breakdown}")
        if skipped_non_ru > 0:
            parts.append(f"пропущено (не РФ): {skipped_non_ru}")
        if skipped_slices > 0:
            parts.append(f"пропущено срезов: {skipped_slices}")

        details = (
            f"Метод: POST number/v1/GetFree ({eff_page_note}/стр., потоков: {self._free_concurrency}); "
            + "; ".join(parts)
        )
        return ProviderFetchResult(items=items, details=details)

    async def fetch_purchased_numbers(
        self,
        session: ExolveSession,
        on_progress: ProgressCallback,
    ) -> ProviderFetchResult:
        items_by_number: dict[str, RawNumberItem] = {}
        skipped_invalid = 0

        def _collect(rows: list[Mapping[str, Any]]) -> int:
            nonlocal skipped_invalid
            before = len(items_by_number)
            for r in rows:
                item = _parse_exolve_number(r, is_purchased=True)
                if item is None:
                    skipped_invalid += 1
                    continue
                items_by_number[item.full_number] = item
            return len(items_by_number) - before

        base_body: dict[str, Any] = {}
        if session.config.application_uuid:
            base_body["application_uuid"] = session.config.application_uuid

        chosen_limit = _PURCHASED_ADAPTIVE_LIMITS[-1]
        first_payload: Any = None
        for cand_limit in _PURCHASED_ADAPTIVE_LIMITS:
            try:
                first_payload = await session.client.post_readonly(
                    "/number/customer/v1/GetList",
                    {**base_body, "limit": cand_limit, "offset": 0},
                )
                chosen_limit = cand_limit
                break
            except ExolveApiError as exc:
                if exc.status_code in (400, 422) and cand_limit != _PURCHASED_ADAPTIVE_LIMITS[-1]:
                    logger.info(
                        "MTS Exolve customer/GetList rejected limit=%d (HTTP %s); retrying smaller limit",
                        cand_limit,
                        exc.status_code,
                    )
                    continue
                raise

        if not isinstance(first_payload, Mapping):
            raise ExolveApiError("Неожиданный формат ответа /number/customer/v1/GetList.")

        raw_first = first_payload.get("numbers")
        first_rows = [r for r in raw_first if isinstance(r, Mapping)] if isinstance(raw_first, list) else []
        total_count = _safe_int(first_payload.get("total"), 0)

        _collect(first_rows)
        offset = len(first_rows)

        eff_limit = chosen_limit
        if 0 < len(first_rows) < chosen_limit and total_count > len(first_rows):
            eff_limit = len(first_rows)

        if on_progress is not None:
            if total_count > 0:
                pct = min(
                    100 if offset >= total_count else 99,
                    int(round((offset / max(1, total_count)) * 100)),
                )
                total_pages = max(1, math.ceil(total_count / max(1, eff_limit)))
                await on_progress(
                    f"{pct}% (стр. 1/{total_pages})",
                    offset,
                    f"Купленные MTS Exolve: получено {offset} из {total_count}",
                )
            else:
                await on_progress(
                    "стр. 1",
                    offset,
                    f"Купленные MTS Exolve: получено {offset}",
                )

        page_num = 2
        stale_pages = 0
        while (
            first_rows
            and page_num <= _MAX_PAGES_PER_SLICE
            and (
                (total_count > 0 and offset < total_count)
                or (total_count <= 0 and len(first_rows) >= eff_limit)
            )
        ):
            payload = await session.client.post_readonly(
                "/number/customer/v1/GetList",
                {**base_body, "limit": eff_limit, "offset": offset},
            )
            if not isinstance(payload, Mapping):
                break
            raw_rows = payload.get("numbers")
            rows = [r for r in raw_rows if isinstance(r, Mapping)] if isinstance(raw_rows, list) else []
            if not rows:
                break

            added = _collect(rows)
            offset += len(rows)

            if added == 0:
                stale_pages += 1
                if stale_pages >= _STALE_PAGES_LIMIT:
                    break
            else:
                stale_pages = 0

            if on_progress is not None:
                if total_count > 0:
                    pct = min(99, int(round((offset / max(1, total_count)) * 100)))
                    total_pages = max(1, math.ceil(total_count / max(1, eff_limit)))
                    await on_progress(
                        f"{pct}% (стр. {page_num}/{total_pages})",
                        offset,
                        f"Купленные MTS Exolve: получено {offset} из {total_count}",
                    )
                else:
                    await on_progress(
                        f"стр. {page_num}",
                        offset,
                        f"Купленные MTS Exolve: получено {offset}",
                    )

            if total_count > 0 and offset >= total_count:
                break
            if total_count <= 0 and len(rows) < eff_limit:
                break
            page_num += 1

        items = list(items_by_number.values())
        with_purchase = sum(1 for i in items if i.purchase_price is not None)
        with_rent = sum(1 for i in items if i.monthly_fee is not None)
        total_note = f"{len(items)}/{total_count}" if total_count > 0 else f"{len(items)}"

        parts = [
            f"всего уникальных: {total_note}",
            f"с ценой покупки: {with_purchase}",
            f"с абонплатой: {with_rent}",
        ]
        if session.config.application_uuid:
            parts.append(f"application_uuid={session.config.application_uuid}")
        if skipped_invalid > 0:
            parts.append(f"пропущено: {skipped_invalid}")

        details = "Метод: POST number/customer/v1/GetList; " + ", ".join(parts)
        return ProviderFetchResult(items=items, details=details)

    async def close_session(self, session: ExolveSession) -> None:
        await session.client.close()


async def check_exolve_connection(
    raw_settings: dict[str, str],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ConnectionTestResult:
    """Strictly read-only auth & Numbering API capability probe for MTS Exolve settings modal."""
    try:
        config = build_exolve_config(raw_settings)
    except ExolveConfigError as exc:
        return ConnectionTestResult(ok=False, message=str(exc))

    try:
        async with ExolveApiClient(
            config,
            timeout=20.0,
            transport=transport,
            rate_limit_wait_cap=0.0,
        ) as client:
            ref_payload = await client.post_readonly("/number/reference/v1/GetList", {})
            types, categories_by_type, regions, russia_region_id = _parse_reference_payload(ref_payload)

            # Probe free numbers showcase using a real (type_id, region_id, category_id) tuple
            # (MTS Exolve returns empty list unless all three filters are provided together).
            probe_type = next(
                (t for t in types if t.type_name.upper() in ("DEF", "ABC")),
                next((t for t in types if _is_federal_ru_type(t)), types[0]),
            )
            probe_region_id = _pick_preferred_probe_region_id(probe_type, regions, russia_region_id)
            probe_category_id = _pick_preferred_probe_category_id(probe_type, categories_by_type)
            free_probe_body: dict[str, Any] = {
                "type_id": probe_type.type_id,
                "region_id": probe_region_id,
                "limit": 1,
                "offset": 0,
            }
            if probe_category_id is not None:
                free_probe_body["category_id"] = probe_category_id

            free_status: str
            free_sample_count: int | None = None
            try:
                free_payload = await client.post_readonly("/number/v1/GetFree", free_probe_body)
                if isinstance(free_payload, Mapping):
                    raw_free = free_payload.get("numbers")
                    free_sample_count = len(raw_free) if isinstance(raw_free, list) else 0
                    free_status = f"доступна (проба {probe_type.type_name}: {free_sample_count} шт.)"
                else:
                    free_status = "неожиданный формат ответа"
            except ExolveApiError as exc:
                free_status = f"ошибка (HTTP {exc.status_code or '?'})"

            # Probe customer purchased numbers list
            purch_body: dict[str, Any] = {"limit": 1, "offset": 0}
            if config.application_uuid:
                purch_body["application_uuid"] = config.application_uuid

            purchased_total: int | str = "недоступно"
            try:
                purch_payload = await client.post_readonly("/number/customer/v1/GetList", purch_body)
                if isinstance(purch_payload, Mapping):
                    raw_purch = purch_payload.get("numbers")
                    fallback_cnt = len(raw_purch) if isinstance(raw_purch, list) else 0
                    purchased_total = _safe_int(purch_payload.get("total"), fallback_cnt)
            except ExolveApiError as exc:
                purchased_total = f"ошибка (HTTP {exc.status_code or '?'})"

            cat_count = sum(len(v) for v in categories_by_type.values())
            type_names = ", ".join(t.type_name for t in types)
            app_note = f" (приложение: {config.application_uuid})" if config.application_uuid else ""

            return ConnectionTestResult(
                ok=True,
                message=(
                    f"Подключение к MTS Exolve Numbering API успешно{app_note}. "
                    f"Справочник: типов {len(types)} ({type_names}), категорий {cat_count}, регионов {len(regions)}. "
                    f"Витрина свободных: {free_status}; купленных номеров: {purchased_total}."
                ),
                details={
                    "types_count": len(types),
                    "categories_count": cat_count,
                    "regions_count": len(regions),
                    "free_probe_type": probe_type.type_name,
                    "free_sample_count": free_sample_count,
                    "purchased_total": purchased_total,
                    "application_uuid": config.application_uuid,
                },
            )
    except (ExolveConfigError, ExolveApiError) as exc:
        return ConnectionTestResult(ok=False, message=str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.exception("Unexpected error during MTS Exolve connection check")
        return ConnectionTestResult(
            ok=False,
            message=f"Неожиданная ошибка при проверке MTS Exolve API: {exc}",
        )
