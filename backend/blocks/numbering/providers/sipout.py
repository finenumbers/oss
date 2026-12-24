from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping
from urllib.parse import quote, urlsplit, urlunsplit

import httpx

from app.core.block_contract import ConnectionTestResult
from blocks.numbering.providers.base import (
    ProgressCallback,
    ProviderFetchResult,
    RawNumberItem,
    normalize_ru_phone,
    to_decimal_price,
)

logger = logging.getLogger("oss.numbering.sipout")

SIPOUT_PROVIDER_ID = "sipout"
SIPOUT_PROVIDER_LABEL = "SipOut"
SIPOUT_DEFAULT_URL = "https://lk.sipout.net/userapi/"
SIPOUT_DOCS_URL = "https://lk.sipout.net/userapi_doc/"

# Strict runtime allowlist of read-only SipOut API (method, action) pairs via HTTP GET.
# Mutating actions (`did->connect`, `did->switch_off`, `peer->new`, `peer->edit`,
# `peer->remove`, `ai->add`) and any non-GET HTTP methods are strictly forbidden.
_ALLOWED_GET_ACTIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("did", "get_cities"),
        ("did", "free_list"),
        ("did", "connected_list"),
    }
)

_DEFAULT_PURCHASE_PRICE = Decimal("0.00")
_FREE_FALLBACK_CONCURRENCY = 6
_MAX_MASK_DEPTH = 2
_KEY_PARAM_RE = re.compile(r"(?i)([?&]key=)[^&\s'\"<>]+")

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


class SipoutConfigError(RuntimeError):
    """Raised when SipOut API connection settings are missing or invalid."""


class SipoutApiError(RuntimeError):
    """Raised when SipOut API returns an HTTP/API error or invalid payload."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        err_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.err_code = err_code


def _parse_bool(raw: str | None, *, default: bool = True) -> bool:
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _redact_secret(text: str, secret: str) -> str:
    """Strip any occurrence of the SipOut API key from URLs, logs, or error strings."""
    cleaned = _KEY_PARAM_RE.sub(r"\1***", text)
    if secret:
        cleaned = cleaned.replace(secret, "***")
        encoded = quote(secret, safe="")
        if encoded and encoded != secret:
            cleaned = cleaned.replace(encoded, "***")
    return cleaned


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
        raise SipoutConfigError(
            f"Адрес SipOut API ({host_label}) указывает на запрещённый сетевой диапазон "
            "(loopback / link-local / metadata / служебный адрес)."
        )


def normalize_sipout_api_url(raw_url: str | None) -> str:
    """Normalize SipOut API endpoint into `https://{host[:port]}/userapi/` without query params."""
    cleaned = (raw_url or "").strip() or SIPOUT_DEFAULT_URL
    if "://" not in cleaned:
        cleaned = f"https://{cleaned}"

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise SipoutConfigError(
            f"Некорректный URL SipOut API: ожидается адрес вида {SIPOUT_DEFAULT_URL}"
        )
    if parsed.username or parsed.password:
        raise SipoutConfigError(
            "Укажите API-ключ SipOut в отдельном поле настроек, а не внутри URL."
        )
    if parsed.query and "key=" in parsed.query.lower():
        raise SipoutConfigError(
            "Не передавайте параметр key= внутри URL SipOut API — укажите его в поле «API-ключ»."
        )

    try:
        port = parsed.port
    except ValueError as exc:
        raise SipoutConfigError("Некорректный порт в URL SipOut API.") from exc

    host_lower = parsed.hostname.lower().rstrip(".")
    if not host_lower or host_lower in _FORBIDDEN_SSRF_HOSTNAMES:
        raise SipoutConfigError(
            f"Недопустимый хост SipOut API ({parsed.hostname}): локальные и служебные адреса запрещены."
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
    path_lower = path.lower()
    if not path:
        path = "/userapi/"
    elif path_lower.endswith("/userapi_doc"):
        path = f"{path[: -len('/userapi_doc')]}/userapi/"
    elif path_lower.endswith("/userapi"):
        path = f"{path}/"
    else:
        path = f"{path}/"

    return urlunsplit((scheme, netloc, path, "", ""))


async def _validate_resolved_host_ssrf(api_url: str) -> None:
    parsed = urlsplit(api_url)
    host = parsed.hostname
    if not host:
        raise SipoutConfigError("Не указан хост SipOut API.")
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
class SipoutConfig:
    api_url: str
    api_key: str
    verify_ssl: bool = True


def build_sipout_config(raw_settings: Mapping[str, str]) -> SipoutConfig:
    api_url = normalize_sipout_api_url(raw_settings.get("sipout_api_url"))
    api_key = (raw_settings.get("sipout_api_key") or "").strip()
    verify_ssl = _parse_bool(raw_settings.get("sipout_verify_ssl"), default=True)

    if not api_key:
        raise SipoutConfigError("Не указан API-ключ для SipOut.")

    return SipoutConfig(
        api_url=api_url,
        api_key=api_key,
        verify_ssl=verify_ssl,
    )


def _extract_http_error_detail(resp: httpx.Response, secret: str) -> str:
    try:
        body = resp.json()
        if isinstance(body, Mapping):
            err_code = str(body.get("err") or "").strip()
            err_text = str(body.get("err_text") or body.get("message") or body.get("error") or "").strip()
            parts = [p for p in (err_code, err_text) if p]
            if parts:
                return _redact_secret(": ".join(parts), secret)
    except Exception:  # noqa: BLE001
        pass
    snippet = (resp.text or "").strip().replace("\n", " ")
    return _redact_secret(snippet[:200], secret) if snippet else f"HTTP {resp.status_code}"


def _format_http_error(method: str, action: str, resp: httpx.Response, secret: str) -> str:
    detail = _extract_http_error_detail(resp, secret)
    if resp.status_code == 401:
        return (
            "Ошибка авторизации SipOut (HTTP 401): "
            "проверьте актуальность API-ключа в настройках блока."
        )
    if resp.status_code == 403:
        return (
            f"Доступ к SipOut ({method}->{action}, HTTP 403) отклонён: "
            "проверьте права API-ключа в личном кабинете SipOut."
        )
    if resp.status_code == 404:
        return (
            f"Эндпоинт SipOut ({method}->{action}) не найден (HTTP 404): "
            "проверьте URL API (ожидается https://lk.sipout.net/userapi/)."
        )
    return f"SipOut ({method}->{action}) вернул HTTP {resp.status_code}: {detail}"


def _format_api_error(method: str, action: str, err_code: str, err_text: str, secret: str) -> str:
    code_clean = _redact_secret(err_code.strip(), secret)
    text_clean = _redact_secret(err_text.strip(), secret)
    lower_code = code_clean.lower()
    lower_text = text_clean.lower()

    if any(
        marker in lower_code or marker in lower_text
        for marker in ("key", "auth", "token", "ключа", "ключ", "авториз")
    ):
        suffix = f" ({code_clean}{': ' + text_clean if text_clean else ''})" if (code_clean or text_clean) else ""
        return (
            f"Ошибка авторизации SipOut{suffix}: "
            "проверьте актуальность API-ключа в разделе «Документация API» личного кабинета SipOut."
        )

    parts = [p for p in (code_clean, text_clean) if p]
    detail = ": ".join(parts) if parts else "неизвестная ошибка API"
    return f"SipOut ({method}->{action}) вернул ошибку: {detail}"


class SipoutApiClient:
    """Strictly read-only HTTP GET client for SipOut User API (`method=did`)."""

    def __init__(
        self,
        config: SipoutConfig,
        *,
        timeout: float = 90.0,
        transport: httpx.AsyncBaseTransport | None = None,
        rate_limit_wait_cap: float = 65.0,
    ) -> None:
        self.config = config
        self._timeout = timeout
        self._transport = transport
        self._rate_limit_wait_cap = rate_limit_wait_cap
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> SipoutApiClient:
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
            },
            transport=self._transport,
        )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _require_client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("SipoutApiClient is not started")
        return self._client

    async def get_readonly(
        self,
        method: str,
        action: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        clean_method = (method or "").strip()
        clean_action = (action or "").strip()
        if (clean_method, clean_action) not in _ALLOWED_GET_ACTIONS:
            raise SipoutApiError(
                f"Запрещённый метод SipOut API ({clean_method!r}->{clean_action!r}): "
                "взаимодействие с API источников нумерации разрешено строго в режиме чтения "
                "(по белому списку read-only методов)."
            )

        client = self._require_client()
        query: dict[str, Any] = {
            "key": self.config.api_key,
            "method": clean_method,
            "action": clean_action,
        }
        if params:
            for k, v in params.items():
                if v is not None and k not in ("key", "method", "action"):
                    query[k] = v

        last_exc: Exception | None = None
        for attempt in range(4):
            try:
                resp = await client.get(
                    self.config.api_url,
                    params=query,
                    timeout=timeout or self._timeout,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < 3:
                    await asyncio.sleep(0.75 * (attempt + 1))
                    continue
                safe_exc = _redact_secret(str(exc), self.config.api_key)
                raise SipoutApiError(
                    f"Сетевая ошибка SipOut ({clean_method}->{clean_action}): {safe_exc}"
                ) from exc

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
                raise SipoutApiError(
                    _format_http_error(clean_method, clean_action, resp, self.config.api_key),
                    status_code=resp.status_code,
                )

            try:
                payload = resp.json()
            except ValueError as exc:
                raise SipoutApiError(
                    f"Некорректный JSON-ответ от SipOut ({clean_method}->{clean_action}).",
                    status_code=resp.status_code,
                ) from exc

            if not isinstance(payload, Mapping):
                raise SipoutApiError(
                    f"Неожиданный формат ответа SipOut ({clean_method}->{clean_action}).",
                    status_code=resp.status_code,
                )

            result_status = str(payload.get("result") or "").strip().lower()
            if result_status != "ok":
                err_code = str(payload.get("err") or "")
                err_text = str(payload.get("err_text") or "")
                raise SipoutApiError(
                    _format_api_error(
                        clean_method,
                        clean_action,
                        err_code,
                        err_text,
                        self.config.api_key,
                    ),
                    status_code=resp.status_code,
                    err_code=err_code.strip() or None,
                )

            return payload.get("data")

        safe_last = _redact_secret(str(last_exc), self.config.api_key)
        raise SipoutApiError(f"Не удалось выполнить GET {clean_method}->{clean_action}: {safe_last}")


@dataclass(frozen=True, slots=True)
class SipoutCity:
    city_id: str
    name: str
    eng_name: str
    region_id: str


@dataclass(frozen=True, slots=True)
class SipoutRegion:
    region_id: str
    name: str
    capital_city: str
    eng_name: str
    gmt: str


@dataclass(slots=True)
class SipoutSession:
    client: SipoutApiClient
    config: SipoutConfig
    cities: list[SipoutCity]
    cities_by_id: dict[str, SipoutCity]
    regions: list[SipoutRegion]


def _parse_cities_payload(
    data: Any,
) -> tuple[list[SipoutCity], dict[str, SipoutCity], list[SipoutRegion]]:
    if not isinstance(data, Mapping):
        raise SipoutApiError("Неожиданный формат ответа did->get_cities.")

    cities_by_id: dict[str, SipoutCity] = {}
    raw_cities = data.get("cities")
    if isinstance(raw_cities, list):
        for row in raw_cities:
            if not isinstance(row, Mapping):
                continue
            cid = str(row.get("id") or "").strip()
            if not cid:
                continue
            city = SipoutCity(
                city_id=cid,
                name=str(row.get("name") or "").strip(),
                eng_name=str(row.get("eng_name") or "").strip(),
                region_id=str(row.get("region_id") or "").strip(),
            )
            cities_by_id[cid] = city

    regions_by_id: dict[str, SipoutRegion] = {}
    raw_regions = data.get("regions")
    if isinstance(raw_regions, list):
        for row in raw_regions:
            if not isinstance(row, Mapping):
                continue
            rid = str(row.get("id") or "").strip()
            if not rid:
                continue
            regions_by_id[rid] = SipoutRegion(
                region_id=rid,
                name=str(row.get("name") or "").strip(),
                capital_city=str(row.get("capital_city") or "").strip(),
                eng_name=str(row.get("eng_name") or "").strip(),
                gmt=str(row.get("gmt") or "").strip(),
            )

    def _id_sort_key(item_id: str) -> tuple[int, int | str]:
        return (0, int(item_id)) if item_id.isdigit() else (1, item_id)

    cities = [cities_by_id[k] for k in sorted(cities_by_id, key=_id_sort_key)]
    regions = [regions_by_id[k] for k in sorted(regions_by_id, key=_id_sort_key)]
    return cities, cities_by_id, regions


def _is_russian_city(city: SipoutCity) -> bool:
    return city.region_id not in ("", "0")


def _classify_number_type(full_number: str) -> str:
    if len(full_number) == 11 and full_number.startswith("79"):
        return "DEF"
    if len(full_number) == 11 and full_number.startswith("780"):
        return "8800"
    return "ABC"


def _parse_sipout_free_number(row: Mapping[str, Any]) -> RawNumberItem | None:
    raw_did = row.get("did")
    if raw_did is None or str(raw_did).strip() == "":
        return None

    full_number = normalize_ru_phone(None, raw_did)
    if not full_number or not (len(full_number) == 11 and full_number.startswith("7")):
        return None

    return RawNumberItem(
        full_number=full_number,
        purchase_price=_DEFAULT_PURCHASE_PRICE,
        monthly_fee=to_decimal_price(row.get("price")),
    )


def _parse_sipout_connected_number(row: Mapping[str, Any]) -> RawNumberItem | None:
    raw_did = row.get("did")
    if raw_did is None or str(raw_did).strip() == "":
        return None

    full_number = normalize_ru_phone(None, raw_did)
    if not full_number or not (len(full_number) == 11 and full_number.startswith("7")):
        return None

    return RawNumberItem(
        full_number=full_number,
        purchase_price=None,
        monthly_fee=None,
    )


def _extract_list_and_cnt(data: Any, *, action_label: str) -> tuple[list[Mapping[str, Any]], int]:
    if not isinstance(data, Mapping):
        raise SipoutApiError(f"Неожиданный формат ответа {action_label}.")
    raw_list = data.get("list")
    rows = [r for r in raw_list if isinstance(r, Mapping)] if isinstance(raw_list, list) else []
    reported_cnt = _safe_int(data.get("cnt"), len(rows))
    return rows, reported_cnt


def _pick_probe_city(cities: list[SipoutCity]) -> SipoutCity | None:
    ru_cities = [c for c in cities if _is_russian_city(c)]
    if not ru_cities:
        return cities[0] if cities else None
    moscow = next(
        (
            c
            for c in ru_cities
            if c.city_id == "41"
            or c.eng_name.lower() == "moscow"
            or c.name.lower() == "москва"
        ),
        None,
    )
    return moscow if moscow is not None else ru_cities[0]


class SipoutProvider:
    """NumberingProvider adapter for SipOut User API (strictly read-only)."""

    id = SIPOUT_PROVIDER_ID
    label = SIPOUT_PROVIDER_LABEL

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        rate_limit_wait_cap: float = 65.0,
        free_concurrency: int = _FREE_FALLBACK_CONCURRENCY,
    ) -> None:
        self._transport = transport
        self._rate_limit_wait_cap = rate_limit_wait_cap
        self._free_concurrency = max(1, int(free_concurrency))

    def is_configured(self, raw_settings: Mapping[str, str]) -> tuple[bool, str]:
        enabled = _parse_bool(raw_settings.get("sipout_enabled"), default=True)
        if not enabled:
            return False, "Источник SipOut отключён в настройках блока."
        api_key = (raw_settings.get("sipout_api_key") or "").strip()
        if not api_key:
            return False, "Не задан API-ключ SipOut в настройках блока «Нумерация»."
        return True, "OK"

    async def open_session(
        self,
        raw_settings: Mapping[str, str],
        on_progress: ProgressCallback,
    ) -> tuple[SipoutSession, str]:
        config = build_sipout_config(raw_settings)
        client = SipoutApiClient(
            config,
            transport=self._transport,
            rate_limit_wait_cap=self._rate_limit_wait_cap,
        )
        await client.start()
        try:
            await on_progress("40%", None, "Загрузка справочника городов и регионов SipOut…")
            data = await client.get_readonly("did", "get_cities")
            cities, cities_by_id, regions = _parse_cities_payload(data)
            ru_cities_count = sum(1 for c in cities if _is_russian_city(c))
            def_cities_count = sum(
                1
                for c in cities
                if _is_russian_city(c)
                and (c.name.upper().startswith("DEF") or "мобильн" in c.name.lower())
            )
            details = (
                f"городов/категорий: {len(cities)} "
                f"(РФ: {ru_cities_count}, DEF: {def_cities_count}); "
                f"регионов: {len(regions)}"
            )
            return (
                SipoutSession(
                    client=client,
                    config=config,
                    cities=cities,
                    cities_by_id=cities_by_id,
                    regions=regions,
                ),
                details,
            )
        except Exception:
            await client.close()
            raise

    async def fetch_free_numbers(
        self,
        session: SipoutSession,
        on_progress: ProgressCallback,
    ) -> ProviderFetchResult:
        items_by_number: dict[str, RawNumberItem] = {}
        seen_city_ids: set[str] = set()
        type_counts: Counter[str] = Counter()
        skipped_non_ru = 0
        used_city_fallback = False
        mask_shards_total = 0

        def _collect(rows: list[Mapping[str, Any]]) -> int:
            nonlocal skipped_non_ru
            before = len(items_by_number)
            for row in rows:
                item = _parse_sipout_free_number(row)
                if item is None:
                    skipped_non_ru += 1
                    continue
                if item.full_number not in items_by_number:
                    type_counts[_classify_number_type(item.full_number)] += 1
                items_by_number[item.full_number] = item
                cid = str(row.get("city_id") or "").strip()
                if cid:
                    seen_city_ids.add(cid)
            return len(items_by_number) - before

        await on_progress("15%", 0, "Запрос списка свободных номеров SipOut (did->free_list)…")
        data = await session.client.get_readonly("did", "free_list", timeout=120.0)
        rows, reported_cnt = _extract_list_and_cnt(data, action_label="did->free_list")
        _collect(rows)

        # Defensive fallback: if SipOut ever caps unfiltered `free_list` (reported_cnt > len(rows)),
        # iterate Russian cities concurrently and shard capped cities via suffix mask `*0`..`*9`.
        ru_cities = [c for c in session.cities if _is_russian_city(c)]
        if reported_cnt > len(rows) and ru_cities:
            used_city_fallback = True
            sem = asyncio.Semaphore(self._free_concurrency)
            completed_cities = 0
            total_cities = len(ru_cities)

            async def _get_city_free(
                city_id: str,
                *,
                mask: str | None = None,
            ) -> tuple[list[Mapping[str, Any]], int]:
                params: dict[str, Any] = {"city_id": city_id}
                if mask is not None:
                    params["mask"] = mask
                async with sem:
                    payload = await session.client.get_readonly("did", "free_list", params)
                return _extract_list_and_cnt(payload, action_label="did->free_list")

            async def _subdivide_city_by_suffix(city_id: str, suffix: str, depth: int) -> None:
                nonlocal mask_shards_total
                if depth >= _MAX_MASK_DEPTH:
                    return
                child_suffixes = [f"{d}{suffix}" for d in "0123456789"]

                async def _fetch_child(child_suf: str) -> None:
                    nonlocal mask_shards_total
                    mask_shards_total += 1
                    c_rows, c_cnt = await _get_city_free(city_id, mask=f"*{child_suf}")
                    if not c_rows:
                        return
                    matched_suffix = sum(
                        1 for r in c_rows if str(r.get("did") or "").strip().endswith(child_suf)
                    )
                    _collect(c_rows)
                    if matched_suffix != len(c_rows):
                        return
                    if c_cnt > len(c_rows) and (depth + 1) < _MAX_MASK_DEPTH:
                        await _subdivide_city_by_suffix(city_id, child_suf, depth + 1)

                child_tasks = [asyncio.create_task(_fetch_child(cs)) for cs in child_suffixes]
                try:
                    await asyncio.gather(*child_tasks)
                except Exception:
                    for t in child_tasks:
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(*child_tasks, return_exceptions=True)
                    raise

            async def _process_city(city: SipoutCity) -> None:
                nonlocal completed_cities
                c_rows, c_cnt = await _get_city_free(city.city_id)
                _collect(c_rows)
                if c_cnt > len(c_rows):
                    await _subdivide_city_by_suffix(city.city_id, "", 0)
                completed_cities += 1
                pct = min(
                    99 if completed_cities < total_cities else 100,
                    int(round((completed_cities / max(1, total_cities)) * 100)),
                )
                shard_note = f", шардов по маске: {mask_shards_total}" if mask_shards_total else ""
                await on_progress(
                    f"{pct}% ({completed_cities}/{total_cities})",
                    len(items_by_number),
                    f"Свободные SipOut: получено {len(items_by_number)} "
                    f"(городов: {completed_cities}/{total_cities}{shard_note})",
                )

            tasks = [asyncio.create_task(_process_city(city)) for city in ru_cities]
            try:
                await asyncio.gather(*tasks)
            except Exception:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

        items = list(items_by_number.values())
        with_purchase = sum(1 for i in items if i.purchase_price is not None)
        with_rent = sum(1 for i in items if i.monthly_fee is not None)

        parts = [
            f"всего уникальных: {len(items)}",
            f"с ценой покупки: {with_purchase}",
            f"с абонплатой: {with_rent}",
        ]
        if seen_city_ids:
            parts.append(f"городов/категорий: {len(seen_city_ids)}")
        if type_counts:
            breakdown = ", ".join(f"{k}={v}" for k, v in type_counts.most_common())
            parts.append(f"по типам: {breakdown}")
        if used_city_fallback:
            parts.append(f"добор по городам: {len(ru_cities)}")
        if mask_shards_total > 0:
            parts.append(f"шардов по маске: {mask_shards_total}")
        if skipped_non_ru > 0:
            parts.append(f"пропущено (не РФ): {skipped_non_ru}")

        details = "Метод: GET did->free_list; " + "; ".join(parts)
        return ProviderFetchResult(items=items, details=details)

    async def fetch_purchased_numbers(
        self,
        session: SipoutSession,
        on_progress: ProgressCallback,
    ) -> ProviderFetchResult:
        await on_progress("20%", 0, "Запрос подключённых номеров SipOut (did->connected_list)…")
        data = await session.client.get_readonly("did", "connected_list")
        rows, reported_cnt = _extract_list_and_cnt(data, action_label="did->connected_list")

        items_by_number: dict[str, RawNumberItem] = {}
        status_counts: Counter[str] = Counter()
        skipped_invalid = 0

        for row in rows:
            item = _parse_sipout_connected_number(row)
            if item is None:
                skipped_invalid += 1
                continue
            items_by_number[item.full_number] = item
            status_val = str(row.get("status") or "").strip()
            if status_val:
                status_counts[status_val] += 1

        items = list(items_by_number.values())
        total_note = f"{len(items)}/{reported_cnt}" if reported_cnt > 0 else f"{len(items)}"
        parts = [
            f"всего уникальных: {total_note}",
            "с ценой покупки: 0",
            "с абонплатой: 0",
        ]
        if status_counts:
            statuses_note = ", ".join(f"{k}={v}" for k, v in status_counts.most_common())
            parts.append(f"статусы: {statuses_note}")
        if skipped_invalid > 0:
            parts.append(f"пропущено: {skipped_invalid}")

        details = "Метод: GET did->connected_list; " + "; ".join(parts)
        return ProviderFetchResult(items=items, details=details)

    async def close_session(self, session: SipoutSession) -> None:
        await session.client.close()


async def check_sipout_connection(
    raw_settings: dict[str, str],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ConnectionTestResult:
    """Strictly read-only auth & DID API capability probe for SipOut settings modal."""
    try:
        config = build_sipout_config(raw_settings)
    except SipoutConfigError as exc:
        return ConnectionTestResult(ok=False, message=str(exc))

    try:
        async with SipoutApiClient(
            config,
            timeout=20.0,
            transport=transport,
            rate_limit_wait_cap=0.0,
        ) as client:
            cities_data = await client.get_readonly("did", "get_cities")
            cities, _cities_by_id, regions = _parse_cities_payload(cities_data)
            ru_cities_count = sum(1 for c in cities if _is_russian_city(c))

            # Lightweight probe of `free_list` restricted to one city + suffix mask `*00`
            # so connection check finishes in milliseconds without transferring the full showcase.
            probe_city = _pick_probe_city(cities)
            free_probe_params: dict[str, Any] = {"mask": "*00"}
            if probe_city is not None:
                free_probe_params["city_id"] = probe_city.city_id

            free_status: str
            free_sample_count: int | None = None
            try:
                free_data = await client.get_readonly("did", "free_list", free_probe_params)
                free_rows, free_cnt = _extract_list_and_cnt(free_data, action_label="did->free_list")
                free_sample_count = free_cnt if free_cnt >= len(free_rows) else len(free_rows)
                city_label = probe_city.name if (probe_city and probe_city.name) else "РФ"
                free_status = f"доступна (проба {city_label}, маска *00: {free_sample_count} шт.)"
            except SipoutApiError as exc:
                free_status = f"ошибка ({exc.err_code or f'HTTP {exc.status_code}' if exc.status_code else 'API'})"

            connected_total: int | str = "недоступно"
            try:
                conn_data = await client.get_readonly("did", "connected_list")
                conn_rows, conn_cnt = _extract_list_and_cnt(
                    conn_data,
                    action_label="did->connected_list",
                )
                connected_total = conn_cnt if conn_cnt > 0 else len(conn_rows)
            except SipoutApiError as exc:
                connected_total = f"ошибка ({exc.err_code or f'HTTP {exc.status_code}' if exc.status_code else 'API'})"

            return ConnectionTestResult(
                ok=True,
                message=(
                    f"Подключение к SipOut API успешно. "
                    f"Справочник: городов/категорий {len(cities)} (РФ: {ru_cities_count}), регионов {len(regions)}. "
                    f"Витрина свободных: {free_status}; подключённых номеров: {connected_total}."
                ),
                details={
                    "cities_count": len(cities),
                    "ru_cities_count": ru_cities_count,
                    "regions_count": len(regions),
                    "free_probe_city": probe_city.city_id if probe_city else None,
                    "free_sample_count": free_sample_count,
                    "connected_total": connected_total,
                },
            )
    except (SipoutConfigError, SipoutApiError) as exc:
        return ConnectionTestResult(ok=False, message=str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.exception("Unexpected error during SipOut connection check")
        safe_exc = _redact_secret(str(exc), config.api_key)
        return ConnectionTestResult(
            ok=False,
            message=f"Неожиданная ошибка при проверке SipOut API: {safe_exc}",
        )
