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
_CORE_TYPE_NAMES: frozenset[str] = frozenset({"DEF", "ABC", "KDU"})
_FALLBACK_TYPES: tuple[tuple[int, str], ...] = (
    (1104, "DEF"),
    (1105, "ABC"),
    (1106, "KDU"),
)

_FREE_ADAPTIVE_LIMITS: tuple[int, ...] = (1_000, 500, 200, 100, 50)
_PURCHASED_ADAPTIVE_LIMITS: tuple[int, ...] = (1_000, 500, 200, 100, 50)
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

        for attempt in range(3):
            try:
                resp = await client.post(
                    url,
                    json=body,
                    timeout=timeout or self._timeout,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < 2:
                    await asyncio.sleep(0.75 * (attempt + 1))
                    continue
                raise ExolveApiError(f"Сетевая ошибка MTS Exolve ({clean_path}): {exc}") from exc

            if resp.status_code in (429, 502, 503, 504) and attempt < 2:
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


def _is_kdu_type(num_type: ExolveNumberType) -> bool:
    return num_type.type_name.upper() == "KDU" or num_type.type_id == 1106


class ExolveProvider:
    """NumberingProvider adapter for MTS Exolve Numbering API (strictly read-only)."""

    id = EXOLVE_PROVIDER_ID
    label = EXOLVE_PROVIDER_LABEL

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        rate_limit_wait_cap: float = 65.0,
    ) -> None:
        self._transport = transport
        self._rate_limit_wait_cap = rate_limit_wait_cap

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
        skipped_types: list[str] = []
        chosen_limit: int | None = None
        observed_server_cap: int | None = None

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

        async def _request_first_page(
            base_body: dict[str, Any],
        ) -> tuple[list[Mapping[str, Any]], int]:
            nonlocal chosen_limit
            limits_to_try: tuple[int, ...] = (
                (chosen_limit,) + tuple(x for x in _FREE_ADAPTIVE_LIMITS if x < chosen_limit)
                if chosen_limit is not None
                else _FREE_ADAPTIVE_LIMITS
            )
            payload: Any = None
            used_limit = limits_to_try[-1]
            for cand_limit in limits_to_try:
                try:
                    payload = await session.client.post_readonly(
                        "/number/v1/GetFree",
                        {**base_body, "limit": cand_limit, "offset": 0},
                    )
                    used_limit = cand_limit
                    chosen_limit = cand_limit
                    break
                except ExolveApiError as exc:
                    if exc.status_code in (400, 422) and cand_limit != limits_to_try[-1]:
                        logger.info(
                            "MTS Exolve GetFree rejected limit=%d (HTTP %s); retrying smaller limit",
                            cand_limit,
                            exc.status_code,
                        )
                        continue
                    raise

            if not isinstance(payload, Mapping):
                raise ExolveApiError("Неожиданный формат ответа /number/v1/GetFree.")
            raw_rows = payload.get("numbers")
            rows = [r for r in raw_rows if isinstance(r, Mapping)] if isinstance(raw_rows, list) else []
            return rows, used_limit

        async def _fetch_slice(
            num_type: ExolveNumberType,
            *,
            region_id: int | None = None,
            category_id: int | None = None,
            type_idx: int,
            total_types: int,
        ) -> tuple[bool, bool]:
            """Fetch all pages for one `(type_id, region_id, category_id)` slice.

            Returns `(hit_offset_limit, ok)`.
            """
            nonlocal observed_server_cap
            base_body: dict[str, Any] = {"type_id": num_type.type_id}
            if region_id is not None:
                base_body["region_id"] = region_id
            if category_id is not None:
                base_body["category_id"] = category_id

            first_rows, req_limit = await _request_first_page(base_body)
            if not first_rows:
                return False, True

            _collect(first_rows, num_type.type_name)
            offset = len(first_rows)
            eff_limit = observed_server_cap if (observed_server_cap and observed_server_cap < req_limit) else req_limit

            if on_progress is not None:
                await on_progress(
                    f"{num_type.type_name} ({type_idx}/{total_types})",
                    len(items_by_number),
                    f"Свободные MTS Exolve ({num_type.type_name}): получено {len(items_by_number)}",
                )

            # Determine whether page 1 was silently capped by the server or is already the only page.
            # When len(first_rows) < eff_limit, probe once at offset=len(first_rows) to detect silent caps.
            probe_for_silent_cap = 0 < len(first_rows) < eff_limit
            if len(first_rows) < eff_limit and not probe_for_silent_cap:
                return False, True

            page_num = 2
            stale_pages = 0
            while page_num <= _MAX_PAGES_PER_SLICE:
                try:
                    payload = await session.client.post_readonly(
                        "/number/v1/GetFree",
                        {**base_body, "limit": eff_limit, "offset": offset},
                    )
                except ExolveApiError as exc:
                    if exc.status_code in (400, 422):
                        logger.info(
                            "MTS Exolve GetFree hit offset/limit ceiling for type=%s at offset=%d (HTTP %s)",
                            num_type.type_name,
                            offset,
                            exc.status_code,
                        )
                        return True, True
                    raise

                if not isinstance(payload, Mapping):
                    break
                raw_rows = payload.get("numbers")
                rows = [r for r in raw_rows if isinstance(r, Mapping)] if isinstance(raw_rows, list) else []
                if not rows:
                    break

                if probe_for_silent_cap:
                    # Server returned more rows after a short page 1 -> first_rows length is server's real cap.
                    eff_limit = len(first_rows)
                    observed_server_cap = eff_limit
                    probe_for_silent_cap = False

                added = _collect(rows, num_type.type_name)
                offset += len(rows)

                if added == 0:
                    stale_pages += 1
                    if stale_pages >= _STALE_PAGES_LIMIT:
                        logger.warning(
                            "MTS Exolve GetFree returned %d consecutive pages with 0 new numbers (type=%s, offset=%d); stopping slice.",
                            stale_pages,
                            num_type.type_name,
                            offset,
                        )
                        break
                else:
                    stale_pages = 0

                if on_progress is not None:
                    await on_progress(
                        f"{num_type.type_name} ({type_idx}/{total_types}, стр. {page_num})",
                        len(items_by_number),
                        f"Свободные MTS Exolve ({num_type.type_name}): получено {len(items_by_number)}",
                    )

                if len(rows) < eff_limit:
                    break
                page_num += 1

            return False, True

        total_types = len(session.types)
        succeeded_types = 0
        last_type_error: Exception | None = None

        for idx, num_type in enumerate(session.types, start=1):
            default_region_id = session.russia_region_id if _is_kdu_type(num_type) else None
            try:
                hit_ceiling, _ = await _fetch_slice(
                    num_type,
                    region_id=default_region_id,
                    type_idx=idx,
                    total_types=total_types,
                )
                succeeded_types += 1
            except ExolveApiError as exc:
                # If KDU rejected default region_id, retry once without region_id.
                if _is_kdu_type(num_type) and default_region_id is not None and exc.status_code in (400, 422):
                    try:
                        hit_ceiling, _ = await _fetch_slice(
                            num_type,
                            region_id=None,
                            type_idx=idx,
                            total_types=total_types,
                        )
                        succeeded_types += 1
                    except ExolveApiError as retry_exc:
                        last_type_error = retry_exc
                        skipped_types.append(f"{num_type.type_name}(HTTP {retry_exc.status_code or '?'})")
                        continue
                elif exc.status_code in (400, 422) and num_type.type_name.upper() not in _CORE_TYPE_NAMES:
                    logger.info(
                        "Skipping non-core MTS Exolve type %s (id=%d): HTTP %s",
                        num_type.type_name,
                        num_type.type_id,
                        exc.status_code,
                    )
                    skipped_types.append(f"{num_type.type_name}(HTTP {exc.status_code})")
                    continue
                elif exc.status_code in (400, 422) and session.regions and default_region_id is None:
                    # Account may require explicit region_id for this type -> fall back to per-region slicing.
                    hit_ceiling = True
                    succeeded_types += 1
                else:
                    raise

            if hit_ceiling:
                # Fallback slicing: first by category_id for this type, else by regions.
                type_cats = session.categories_by_type.get(num_type.type_id, [])
                if type_cats:
                    for cat in type_cats:
                        try:
                            cat_hit, _ = await _fetch_slice(
                                num_type,
                                region_id=default_region_id,
                                category_id=cat.category_id,
                                type_idx=idx,
                                total_types=total_types,
                            )
                        except ExolveApiError as exc:
                            if exc.status_code in (400, 422):
                                continue
                            raise
                        if cat_hit and session.regions and default_region_id is None:
                            for reg in session.regions:
                                try:
                                    await _fetch_slice(
                                        num_type,
                                        region_id=reg.region_id,
                                        category_id=cat.category_id,
                                        type_idx=idx,
                                        total_types=total_types,
                                    )
                                except ExolveApiError as exc:
                                    if exc.status_code in (400, 422):
                                        continue
                                    raise
                elif session.regions and default_region_id is None:
                    for reg in session.regions:
                        try:
                            await _fetch_slice(
                                num_type,
                                region_id=reg.region_id,
                                type_idx=idx,
                                total_types=total_types,
                            )
                        except ExolveApiError as exc:
                            if exc.status_code in (400, 422):
                                continue
                            raise

        if succeeded_types == 0 and last_type_error is not None:
            raise last_type_error

        items = list(items_by_number.values())
        with_purchase = sum(1 for i in items if i.purchase_price is not None)
        with_rent = sum(1 for i in items if i.monthly_fee is not None)
        eff_page_note = observed_server_cap or chosen_limit or _FREE_ADAPTIVE_LIMITS[-1]

        parts = [
            f"всего уникальных: {len(items)}",
            f"с ценой покупки: {with_purchase}",
            f"с абонплатой: {with_rent}",
        ]
        if type_counts:
            breakdown = ", ".join(f"{k}={v}" for k, v in type_counts.most_common())
            parts.append(f"по типам: {breakdown}")
        if skipped_non_ru > 0:
            parts.append(f"пропущено (не РФ): {skipped_non_ru}")
        if skipped_types:
            parts.append(f"пропущено типов: {', '.join(skipped_types)}")

        details = f"Метод: POST number/v1/GetFree ({eff_page_note}/стр.); " + "; ".join(parts)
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

            # Probe free numbers showcase using first available core type (preferring DEF/ABC)
            probe_type = next(
                (t for t in types if t.type_name.upper() in ("DEF", "ABC")),
                types[0],
            )
            free_probe_body: dict[str, Any] = {
                "type_id": probe_type.type_id,
                "limit": 1,
                "offset": 0,
            }
            if _is_kdu_type(probe_type):
                free_probe_body["region_id"] = russia_region_id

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
