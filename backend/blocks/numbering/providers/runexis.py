from __future__ import annotations

import asyncio
import base64
import csv
import io
import ipaddress
import logging
import math
import socket
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Mapping
from urllib.parse import unquote, urlsplit, urlunsplit

import httpx

from app.core.block_contract import ConnectionTestResult
from blocks.numbering.providers.base import (
    ProgressCallback,
    ProviderFetchResult,
    RawNumberItem,
    normalize_ru_phone,
    to_decimal_price,
)

logger = logging.getLogger("oss.numbering.runexis")

RUNEXIS_PROVIDER_ID = "runexis"
RUNEXIS_PROVIDER_LABEL = "Runexis"
RUNEXIS_DEFAULT_URL = "https://didapi.runexis.ru"
RUNEXIS_API_PREFIX = "/api/v1"

_ADAPTIVE_PAGE_LIMITS: tuple[int, ...] = (500, 100, 30)
_MAX_PAGES_SAFETY = 5_000
_TOKEN_REFRESH_MARGIN_SECONDS = 60.0

_EXCLUDED_PURCHASED_STATUSES: frozenset[str] = frozenset(
    {
        "free",
        "available",
        "refused",
        "deleted",
        "sump",
        "свободен",
        "свободный",
        "отказ",
        "удален",
        "удалён",
        "отстойник",
    }
)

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


class RunexisConfigError(RuntimeError):
    """Raised when Runexis DID API connection settings are missing or invalid."""


class RunexisApiError(RuntimeError):
    """Raised when Runexis DID API returns an HTTP error or invalid payload."""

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
        raise RunexisConfigError(
            f"Адрес Runexis API ({host_label}) указывает на запрещённый сетевой диапазон "
            "(loopback / link-local / metadata / служебный адрес)."
        )


def normalize_runexis_base_url(raw_url: str | None) -> str:
    """Normalize Runexis API URL into `https://{host[:port]}` without trailing `/api/v1`."""
    cleaned = (raw_url or "").strip() or RUNEXIS_DEFAULT_URL
    if "://" not in cleaned:
        cleaned = f"https://{cleaned}"

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise RunexisConfigError(
            "Некорректный URL Runexis API: ожидается адрес вида https://didapi.runexis.ru"
        )
    if parsed.username or parsed.password:
        raise RunexisConfigError(
            "Укажите email и пароль Runexis в отдельных полях настроек, а не внутри URL."
        )

    try:
        port = parsed.port
    except ValueError as exc:
        raise RunexisConfigError("Некорректный порт в URL Runexis API.") from exc

    host_lower = parsed.hostname.lower().rstrip(".")
    if not host_lower or host_lower in _FORBIDDEN_SSRF_HOSTNAMES:
        raise RunexisConfigError(
            f"Недопустимый хост Runexis API ({parsed.hostname}): локальные и служебные адреса запрещены."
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
    for suffix in ("/docs/index.html", "/docs", RUNEXIS_API_PREFIX):
        if path.lower().endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")

    return urlunsplit((scheme, netloc, path, "", "")).rstrip("/")


async def _validate_resolved_host_ssrf(base_url: str) -> None:
    parsed = urlsplit(base_url)
    host = parsed.hostname
    if not host:
        raise RunexisConfigError("Не указан хост Runexis API.")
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
class RunexisConfig:
    base_url: str
    email: str
    password: str
    project_id: str | None = None
    verify_ssl: bool = True


def build_runexis_config(raw_settings: Mapping[str, str]) -> RunexisConfig:
    base_url = normalize_runexis_base_url(raw_settings.get("runexis_api_url"))
    email = (raw_settings.get("runexis_email") or "").strip()
    password = (raw_settings.get("runexis_password") or "").strip()
    project_id = (raw_settings.get("runexis_project_id") or "").strip() or None
    verify_ssl = _parse_bool(raw_settings.get("runexis_verify_ssl"), default=True)

    if not email:
        raise RunexisConfigError("Не указан Email для авторизации в Runexis DID API.")
    if not password:
        raise RunexisConfigError("Не указан пароль для авторизации в Runexis DID API.")

    return RunexisConfig(
        base_url=base_url,
        email=email,
        password=password,
        project_id=project_id,
        verify_ssl=verify_ssl,
    )


def _parse_iso_ts(raw: Any) -> float | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _extract_error_message(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        if isinstance(body, dict):
            msg = body.get("message") or body.get("error") or body.get("detail")
            if isinstance(msg, str) and msg.strip():
                return msg.strip()
    except Exception:  # noqa: BLE001
        pass
    snippet = (resp.text or "").strip().replace("\n", " ")
    if len(snippet) > 200:
        snippet = snippet[:200] + "…"
    return snippet or f"HTTP {resp.status_code}"


@dataclass(slots=True)
class TariffPriceMatrix:
    """Fallback `(purchase_price, monthly_fee)` lookup built from `GET /api/v1/tariffs/{id}`."""

    by_city_id_class: dict[tuple[int, int], tuple[Decimal | None, Decimal | None]] = field(
        default_factory=dict
    )
    by_city_name_class: dict[tuple[str, int], tuple[Decimal | None, Decimal | None]] = field(
        default_factory=dict
    )
    by_code_class: dict[tuple[str, int], tuple[Decimal | None, Decimal | None]] = field(
        default_factory=dict
    )
    by_city_id_default: dict[int, tuple[Decimal | None, Decimal | None]] = field(
        default_factory=dict
    )
    by_code_default: dict[str, tuple[Decimal | None, Decimal | None]] = field(default_factory=dict)
    entry_count: int = 0

    def add_entry(self, entry: Mapping[str, Any]) -> None:
        purchase = to_decimal_price(entry.get("purchase_price"))
        rent = to_decimal_price(entry.get("rent_price"))
        if purchase is None and rent is None:
            return
        self.entry_count += 1
        pair = (purchase, rent)

        class_obj = entry.get("class")
        class_id: int | None = None
        if isinstance(class_obj, Mapping) and class_obj.get("id") is not None:
            try:
                class_id = int(class_obj["id"])
            except (TypeError, ValueError):
                class_id = None
        elif entry.get("class_id") is not None:
            try:
                class_id = int(entry["class_id"])
            except (TypeError, ValueError):
                class_id = None

        city_id: int | None = None
        if entry.get("city_id") is not None:
            try:
                city_id = int(entry["city_id"])
            except (TypeError, ValueError):
                city_id = None

        city_name = str(entry.get("city_name") or "").strip().lower() or None
        city_code = str(entry.get("city_code") or "").strip() or None

        if city_id is not None and class_id is not None:
            self.by_city_id_class.setdefault((city_id, class_id), pair)
        if city_name and class_id is not None:
            self.by_city_name_class.setdefault((city_name, class_id), pair)
        if city_code and class_id is not None:
            self.by_code_class.setdefault((city_code, class_id), pair)
        if city_id is not None and (class_id == 0 or city_id not in self.by_city_id_default):
            self.by_city_id_default[city_id] = pair
        if city_code and (class_id == 0 or city_code not in self.by_code_default):
            self.by_code_default[city_code] = pair

    def lookup(
        self,
        *,
        city_id: int | None = None,
        city_name: str | None = None,
        code: str | None = None,
        class_id: int | None = None,
    ) -> tuple[Decimal | None, Decimal | None]:
        clean_name = (city_name or "").strip().lower() or None
        clean_code = (code or "").strip() or None

        if class_id is not None:
            if city_id is not None and (city_id, class_id) in self.by_city_id_class:
                return self.by_city_id_class[(city_id, class_id)]
            if clean_name and (clean_name, class_id) in self.by_city_name_class:
                return self.by_city_name_class[(clean_name, class_id)]
            if clean_code and (clean_code, class_id) in self.by_code_class:
                return self.by_code_class[(clean_code, class_id)]

        if city_id is not None and city_id in self.by_city_id_default:
            return self.by_city_id_default[city_id]
        if clean_code and clean_code in self.by_code_default:
            return self.by_code_default[clean_code]
        return None, None


class RunexisApiClient:
    """Async HTTP client for Runexis DID API (`https://didapi.runexis.ru/api/v1/*`)."""

    def __init__(
        self,
        config: RunexisConfig,
        *,
        timeout: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._access_token: str | None = None
        self._refresh_token: str | None = None
        self._token_expire_ts: float | None = None

    async def __aenter__(self) -> RunexisApiClient:
        await self.start()
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.close()

    async def start(self) -> None:
        if self._client is not None:
            return
        if self._transport is None:
            await _validate_resolved_host_ssrf(self.config.base_url)
        self._client = httpx.AsyncClient(
            base_url=f"{self.config.base_url}{RUNEXIS_API_PREFIX}",
            timeout=httpx.Timeout(self._timeout, connect=15.0),
            verify=self.config.verify_ssl,
            follow_redirects=False,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            transport=self._transport,
        )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _require_client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("RunexisApiClient is not started")
        return self._client

    def _store_token_payload(self, data: Mapping[str, Any]) -> None:
        token = str(data.get("token") or "").strip()
        if not token:
            raise RunexisApiError("Runexis API не вернул JWT-токен при авторизации.")
        self._access_token = token
        refresh = str(data.get("refresh_token") or "").strip()
        if refresh:
            self._refresh_token = refresh
        self._token_expire_ts = _parse_iso_ts(data.get("token_expire"))

    async def login(self) -> dict[str, Any]:
        client = self._require_client()
        try:
            resp = await client.post(
                "/login",
                json={"email": self.config.email, "password": self.config.password},
            )
        except httpx.TimeoutException as exc:
            raise RunexisApiError(
                "Превышено время ожидания ответа от Runexis API при авторизации."
            ) from exc
        except httpx.HTTPError as exc:
            raise RunexisApiError(f"Сетевая ошибка при подключении к Runexis API: {exc}") from exc

        if resp.status_code in (400, 401, 403):
            msg = _extract_error_message(resp)
            raise RunexisApiError(
                f"Ошибка авторизации в Runexis API (HTTP {resp.status_code}): {msg}",
                status_code=resp.status_code,
            )
        if resp.status_code >= 400:
            msg = _extract_error_message(resp)
            raise RunexisApiError(
                f"Runexis API вернул ошибку при входе (HTTP {resp.status_code}): {msg}",
                status_code=resp.status_code,
            )

        body = resp.json()
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, Mapping):
            raise RunexisApiError("Некорректный формат ответа /api/v1/login от Runexis API.")
        self._store_token_payload(data)
        return dict(data)

    async def refresh_access_token(self) -> bool:
        if not self._refresh_token:
            return False
        client = self._require_client()
        try:
            resp = await client.post("/refresh", json={"token": self._refresh_token})
        except httpx.HTTPError:
            return False
        if resp.status_code != 200:
            return False
        try:
            body = resp.json()
            data = body.get("data") if isinstance(body, dict) else None
            if isinstance(data, Mapping) and data.get("token"):
                self._store_token_payload(data)
                return True
        except Exception:  # noqa: BLE001
            return False
        return False

    async def _ensure_token(self) -> str:
        if not self._access_token:
            await self.login()
            assert self._access_token is not None
            return self._access_token

        if (
            self._token_expire_ts is not None
            and time.time() >= self._token_expire_ts - _TOKEN_REFRESH_MARGIN_SECONDS
        ):
            refreshed = await self.refresh_access_token()
            if not refreshed:
                await self.login()

        assert self._access_token is not None
        return self._access_token

    async def request_json(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        client = self._require_client()
        auth_retried = False
        last_exc: Exception | None = None

        for attempt in range(3):
            token = await self._ensure_token()
            headers = {"Authorization": f"Bearer {token}"}
            try:
                resp = await client.request(
                    method,
                    path,
                    params=params,
                    json=json_body,
                    headers=headers,
                    timeout=timeout or self._timeout,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < 2:
                    await asyncio.sleep(0.75 * (attempt + 1))
                    continue
                raise RunexisApiError(f"Сетевая ошибка Runexis API ({method} {path}): {exc}") from exc

            if resp.status_code == 401 and not auth_retried:
                auth_retried = True
                refreshed = await self.refresh_access_token()
                if not refreshed:
                    await self.login()
                continue

            if resp.status_code in (502, 503, 504) and attempt < 2:
                await asyncio.sleep(1.0 * (attempt + 1))
                continue

            if resp.status_code >= 400:
                msg = _extract_error_message(resp)
                raise RunexisApiError(
                    f"Runexis API ({method} {path}) вернул HTTP {resp.status_code}: {msg}",
                    status_code=resp.status_code,
                )

            try:
                body = resp.json()
            except ValueError as exc:
                raise RunexisApiError(
                    f"Некорректный JSON-ответ от Runexis API ({method} {path}).",
                    status_code=resp.status_code,
                ) from exc

            if not isinstance(body, dict):
                raise RunexisApiError(
                    f"Неожиданный формат ответа от Runexis API ({method} {path}).",
                    status_code=resp.status_code,
                )
            return body

        raise RunexisApiError(f"Не удалось выполнить запрос {method} {path}: {last_exc}")

    async def get_me(self) -> dict[str, Any]:
        body = await self.request_json("GET", "/me")
        data = body.get("data")
        return dict(data) if isinstance(data, Mapping) else {}

    async def list_tariffs(self) -> list[dict[str, Any]]:
        all_tariffs: list[dict[str, Any]] = []
        page = 1
        limit = 100
        while page <= 50:
            body = await self.request_json("GET", "/tariffs", params={"page": page, "limit": limit})
            rows = body.get("data")
            if not isinstance(rows, list) or not rows:
                break
            all_tariffs.extend(dict(r) for r in rows if isinstance(r, Mapping))
            meta = body.get("meta") if isinstance(body.get("meta"), Mapping) else {}
            total = int(meta.get("total") or 0)
            if len(rows) < limit or (total > 0 and len(all_tariffs) >= total):
                break
            page += 1
        return all_tariffs

    async def get_tariff_detail(self, tariff_id: str) -> dict[str, Any]:
        body = await self.request_json("GET", f"/tariffs/{tariff_id}")
        data = body.get("data")
        return dict(data) if isinstance(data, Mapping) else {}

    async def request_paginated(
        self,
        path: str,
        *,
        base_params: Mapping[str, Any] | None = None,
        on_page: ProgressCallback | None = None,
        stage_label: str = "",
    ) -> tuple[list[dict[str, Any]], int]:
        """Fetch all pages of a `{data: [...], meta: {total, page, limit}}` endpoint with adaptive limit."""
        collected: list[dict[str, Any]] = []
        page = 1
        chosen_limit: int | None = None
        total_reported = 0

        while page <= _MAX_PAGES_SAFETY:
            body: dict[str, Any] | None = None
            if chosen_limit is None:
                for candidate_limit in _ADAPTIVE_PAGE_LIMITS:
                    params = dict(base_params or {})
                    params["page"] = page
                    params["limit"] = candidate_limit
                    try:
                        body = await self.request_json("GET", path, params=params)
                        chosen_limit = candidate_limit
                        break
                    except RunexisApiError as exc:
                        if exc.status_code in (400, 422) and candidate_limit != _ADAPTIVE_PAGE_LIMITS[-1]:
                            logger.info(
                                "Runexis %s rejected limit=%d (HTTP %s); retrying smaller page size",
                                path,
                                candidate_limit,
                                exc.status_code,
                            )
                            continue
                        raise
            else:
                params = dict(base_params or {})
                params["page"] = page
                params["limit"] = chosen_limit
                body = await self.request_json("GET", path, params=params)

            assert body is not None
            rows = body.get("data")
            if not isinstance(rows, list):
                break
            if not rows:
                break

            collected.extend(dict(r) for r in rows if isinstance(r, Mapping))

            meta = body.get("meta") if isinstance(body.get("meta"), Mapping) else {}
            try:
                meta_total = int(meta.get("total") or 0)
            except (TypeError, ValueError):
                meta_total = 0
            if meta_total > 0:
                total_reported = meta_total

            eff_limit = chosen_limit or len(rows)
            try:
                meta_limit = int(meta.get("limit") or 0)
                if meta_limit > 0:
                    eff_limit = meta_limit
            except (TypeError, ValueError):
                pass

            if on_page is not None:
                if total_reported > 0:
                    pct = min(99, int(round((len(collected) / total_reported) * 100)))
                    total_pages = max(1, math.ceil(total_reported / max(1, eff_limit)))
                    progress = f"{pct}% (стр. {page}/{total_pages})"
                else:
                    progress = f"стр. {page}"
                await on_page(
                    progress,
                    len(collected),
                    f"{stage_label}: получено {len(collected)}"
                    + (f" из {total_reported}" if total_reported > 0 else ""),
                )

            if total_reported > 0 and len(collected) >= total_reported:
                break
            if len(rows) < eff_limit:
                break
            page += 1

        return collected, (total_reported or len(collected))

    async def fetch_showcase_csv_raw(self, project_id: str | None = None) -> str:
        payload: dict[str, Any] = {
            "columns": [
                "code",
                "number",
                "city",
                "class",
                "number_type",
                "purchase_price",
                "rent_price",
            ]
        }
        if project_id:
            payload["project_id"] = project_id

        body = await self.request_json(
            "POST",
            "/numbers/showcase/file",
            json_body=payload,
            timeout=180.0,
        )
        data = body.get("data")
        if not isinstance(data, Mapping):
            raise RunexisApiError("Неожиданный ответ /numbers/showcase/file: отсутствует поле data.")
        content = data.get("content")
        if not isinstance(content, str) or not content.strip():
            raise RunexisApiError("Пустой файл выгрузки в ответе /numbers/showcase/file.")
        return decode_data_uri_csv(content)


def decode_data_uri_csv(content: str) -> str:
    """Decode `data:text/csv;...` (base64, percent-encoded, or plain UTF-8) into CSV text."""
    raw = content.strip()
    if raw.lower().startswith("data:") and "," in raw:
        header, payload = raw.split(",", 1)
        header_lower = header.lower()
        if ";base64" in header_lower:
            decoded_bytes = base64.b64decode(payload)
            text = decoded_bytes.decode("utf-8-sig", errors="replace")
        else:
            # Unquote only if payload looks percent-encoded (e.g. contains %0A, %2C, %3B, %D0)
            if "%0a" in payload.lower() or "%2c" in payload.lower() or "%3b" in payload.lower() or "%d0" in payload.lower():
                text = unquote(payload)
            else:
                text = payload
    else:
        text = raw
    return text.lstrip("\ufeff")


def _detect_csv_delimiter(first_line: str) -> str:
    semis = first_line.count(";")
    commas = first_line.count(",")
    tabs = first_line.count("\t")
    if semis > commas and semis >= tabs:
        return ";"
    if tabs > commas and tabs > semis:
        return "\t"
    return ","


_CSV_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "code": ("code", "region_code", "city_code", "abc", "код", "код города", "префикс"),
    "number": ("number", "phone_number", "full_number", "номер", "телефон"),
    "city": ("city", "city_name", "город"),
    "class": ("class", "class_name", "класс", "категория"),
    "purchase_price": (
        "purchase_price",
        "installation_cost",
        "installationcost",
        "buy_price",
        "price",
        "mera_price",
        "покупка",
        "цена покупки",
        "стоимость подключения",
        "подключение",
    ),
    "rent_price": (
        "rent_price",
        "subscription_fee",
        "subscriptionfee",
        "period_price",
        "monthly_fee",
        "абонплата",
        "абонентская плата",
        "арендная плата",
    ),
}


def _resolve_csv_header_map(headers: list[str]) -> dict[str, int]:
    norm_headers = [h.strip().lstrip("\ufeff").lower() for h in headers]
    resolved: dict[str, int] = {}
    for canonical, aliases in _CSV_HEADER_ALIASES.items():
        for alias in aliases:
            if alias in norm_headers:
                resolved[canonical] = norm_headers.index(alias)
                break
    return resolved


def parse_showcase_csv(
    csv_text: str,
    price_matrix: TariffPriceMatrix | None = None,
) -> list[RawNumberItem]:
    """Parse CSV from `POST /api/v1/numbers/showcase/file` into deduplicated `RawNumberItem`s."""
    lines = [ln for ln in csv_text.splitlines() if ln.strip()]
    if len(lines) < 2:
        return []

    delimiter = _detect_csv_delimiter(lines[0])
    reader = csv.reader(io.StringIO(csv_text), delimiter=delimiter)
    headers = next(reader, None)
    if not headers:
        return []

    col_map = _resolve_csv_header_map(headers)
    if "number" not in col_map:
        return []

    items_by_number: dict[str, RawNumberItem] = {}
    for row in reader:
        if not row:
            continue
        code_val = row[col_map["code"]].strip() if "code" in col_map and col_map["code"] < len(row) else None
        num_val = row[col_map["number"]].strip() if col_map["number"] < len(row) else None
        full_number = normalize_ru_phone(code_val, num_val)
        if not full_number:
            continue

        purchase = (
            to_decimal_price(row[col_map["purchase_price"]])
            if "purchase_price" in col_map and col_map["purchase_price"] < len(row)
            else None
        )
        rent = (
            to_decimal_price(row[col_map["rent_price"]])
            if "rent_price" in col_map and col_map["rent_price"] < len(row)
            else None
        )

        if (purchase is None or rent is None) and price_matrix is not None and price_matrix.entry_count > 0:
            city_val = row[col_map["city"]].strip() if "city" in col_map and col_map["city"] < len(row) else None
            fb_purchase, fb_rent = price_matrix.lookup(city_name=city_val, code=code_val)
            if purchase is None:
                purchase = fb_purchase
            if rent is None:
                rent = fb_rent

        items_by_number[full_number] = RawNumberItem(
            full_number=full_number,
            purchase_price=purchase,
            monthly_fee=rent,
        )

    return list(items_by_number.values())


def _extract_nested_int(obj: Any, key: str = "id") -> int | None:
    if isinstance(obj, Mapping) and obj.get(key) is not None:
        try:
            return int(obj[key])
        except (TypeError, ValueError):
            return None
    return None


def _extract_nested_str(obj: Any, key: str = "name") -> str | None:
    if isinstance(obj, Mapping):
        val = obj.get(key)
        if val is not None:
            cleaned = str(val).strip()
            return cleaned or None
    return None


def _parse_showcase_json_item(
    row: Mapping[str, Any],
    price_matrix: TariffPriceMatrix,
) -> RawNumberItem | None:
    code = str(row.get("code") or row.get("region_code") or "").strip() or None
    number = str(row.get("number") or row.get("phone_number") or "").strip() or None
    full_number = normalize_ru_phone(code, number)
    if not full_number:
        return None

    tariff = row.get("tariff") if isinstance(row.get("tariff"), Mapping) else {}
    purchase = to_decimal_price(tariff.get("purchase_price"))
    if purchase is None:
        purchase = to_decimal_price(row.get("purchase_price"))
    rent = to_decimal_price(tariff.get("rent_price"))
    if rent is None:
        rent = to_decimal_price(row.get("rent_price"))

    if purchase is None or rent is None:
        city_obj = row.get("city")
        city_id = _extract_nested_int(city_obj, "id")
        city_name = _extract_nested_str(city_obj, "name")
        class_id = _extract_nested_int(row.get("class"), "id")
        fb_purchase, fb_rent = price_matrix.lookup(
            city_id=city_id,
            city_name=city_name,
            code=code,
            class_id=class_id,
        )
        if purchase is None:
            purchase = fb_purchase
        if rent is None:
            rent = fb_rent

    if purchase is None:
        purchase = to_decimal_price(row.get("mera_price"))

    return RawNumberItem(
        full_number=full_number,
        purchase_price=purchase,
        monthly_fee=rent,
    )


def _extract_status_tokens(row: Mapping[str, Any]) -> tuple[str, str]:
    """Return `(display_label, lowercase_key)` for a Runexis number status."""
    status_obj = row.get("status")
    if isinstance(status_obj, Mapping):
        mnemonic = str(status_obj.get("mnemonic") or "").strip()
        name = str(status_obj.get("name") or "").strip()
        label = mnemonic or name or "unknown"
        return label, (mnemonic or name).lower()
    if status_obj is not None:
        s = str(status_obj).strip()
        return s or "unknown", s.lower()
    return "unknown", "unknown"


def _is_purchased_status(row: Mapping[str, Any]) -> tuple[bool, str]:
    label, key = _extract_status_tokens(row)
    status_obj = row.get("status")
    name_lower = ""
    if isinstance(status_obj, Mapping):
        name_lower = str(status_obj.get("name") or "").strip().lower()
    if key in _EXCLUDED_PURCHASED_STATUSES or name_lower in _EXCLUDED_PURCHASED_STATUSES:
        return False, label
    return True, label


def _parse_management_json_item(
    row: Mapping[str, Any],
    price_matrix: TariffPriceMatrix,
) -> RawNumberItem | None:
    code = str(row.get("code") or row.get("region_code") or "").strip() or None
    number = str(row.get("number") or row.get("phone_number") or "").strip() or None
    full_number = normalize_ru_phone(code, number)
    if not full_number:
        return None

    tariff = row.get("tariff") if isinstance(row.get("tariff"), Mapping) else {}
    purchase = (
        to_decimal_price(row.get("installationCost"))
        or to_decimal_price(row.get("installation_cost"))
        or to_decimal_price(tariff.get("purchase_price"))
    )
    rent = (
        to_decimal_price(row.get("subscriptionFee"))
        or to_decimal_price(row.get("subscription_fee"))
        or to_decimal_price(tariff.get("rent_price"))
    )

    if purchase is None or rent is None:
        city_obj = row.get("city")
        city_id = _extract_nested_int(city_obj, "id")
        if city_id is None and row.get("city_id") is not None:
            try:
                city_id = int(row["city_id"])
            except (TypeError, ValueError):
                city_id = None
        city_name = _extract_nested_str(city_obj, "name") or (
            str(row.get("city_name") or "").strip() or None
        )
        class_id = _extract_nested_int(row.get("class"), "id")
        fb_purchase, fb_rent = price_matrix.lookup(
            city_id=city_id,
            city_name=city_name,
            code=code,
            class_id=class_id,
        )
        if purchase is None:
            purchase = fb_purchase
        if rent is None:
            rent = fb_rent

    if purchase is None:
        purchase = to_decimal_price(row.get("meraPrice")) or to_decimal_price(row.get("mera_price"))

    return RawNumberItem(
        full_number=full_number,
        purchase_price=purchase,
        monthly_fee=rent,
    )


@dataclass(slots=True)
class RunexisSession:
    client: RunexisApiClient
    user_email: str
    selected_project_ids: list[str]
    project_labels: dict[str, str]
    explicit_project_id: str | None
    price_matrix: TariffPriceMatrix


class RunexisProvider:
    """NumberingProvider adapter for Runexis DID API (`https://didapi.runexis.ru/docs/index.html`)."""

    id = RUNEXIS_PROVIDER_ID
    label = RUNEXIS_PROVIDER_LABEL

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    def is_configured(self, raw_settings: Mapping[str, str]) -> tuple[bool, str]:
        enabled = _parse_bool(raw_settings.get("runexis_enabled"), default=True)
        if not enabled:
            return False, "Источник Runexis отключён в настройках блока."
        email = (raw_settings.get("runexis_email") or "").strip()
        password = (raw_settings.get("runexis_password") or "").strip()
        if not email or not password:
            return False, "Не заданы email и пароль Runexis в настройках блока «Нумерация»."
        return True, "OK"

    async def open_session(
        self,
        raw_settings: Mapping[str, str],
        on_progress: ProgressCallback,
    ) -> tuple[RunexisSession, str]:
        config = build_runexis_config(raw_settings)
        client = RunexisApiClient(config, transport=self._transport)
        await client.start()
        try:
            await on_progress("20%", None, "Авторизация (POST /api/v1/login)…")
            await client.login()

            user_email = config.email
            try:
                me = await client.get_me()
                if me.get("email"):
                    user_email = str(me["email"]).strip()
            except RunexisApiError:
                pass

            await on_progress("50%", None, "Загрузка списка проектов и тарифов…")
            tariffs: list[dict[str, Any]] = []
            try:
                tariffs = await client.list_tariffs()
            except RunexisApiError as exc:
                logger.warning("Runexis GET /tariffs failed (non-fatal): %s", exc)

            project_labels: dict[str, str] = {}
            for t in tariffs:
                pid = str(t.get("project_id") or "").strip()
                if pid:
                    pname = str(t.get("project_name") or t.get("name") or pid).strip()
                    project_labels.setdefault(pid, pname)

            if config.project_id:
                selected_project_ids = [config.project_id]
            else:
                selected_project_ids = list(project_labels.keys())

            price_matrix = TariffPriceMatrix()
            tariff_ids_to_load: list[str] = []
            for t in tariffs:
                tid = str(t.get("id") or "").strip()
                pid = str(t.get("project_id") or "").strip()
                if not tid:
                    continue
                if config.project_id and pid and pid != config.project_id:
                    continue
                if tid not in tariff_ids_to_load:
                    tariff_ids_to_load.append(tid)

            for idx, tid in enumerate(tariff_ids_to_load[:10], start=1):
                pct = 50 + int(round((idx / max(1, min(len(tariff_ids_to_load), 10))) * 45))
                await on_progress(f"{pct}%", None, f"Загрузка матрицы тарифа {idx}/{min(len(tariff_ids_to_load), 10)}…")
                try:
                    detail = await client.get_tariff_detail(tid)
                    entries = detail.get("file_json")
                    if isinstance(entries, list):
                        for entry in entries:
                            if isinstance(entry, Mapping):
                                price_matrix.add_entry(entry)
                except RunexisApiError as exc:
                    logger.warning("Runexis GET /tariffs/%s failed (non-fatal): %s", tid, exc)

            proj_summary = (
                ", ".join(f"{project_labels.get(pid, pid)}" for pid in selected_project_ids[:3])
                if selected_project_ids
                else "без привязки к project_id"
            )
            if len(selected_project_ids) > 3:
                proj_summary += f" (+ ещё {len(selected_project_ids) - 3})"

            details = (
                f"Аккаунт: {user_email}; проекты: {proj_summary}; "
                f"тарифов: {len(tariffs)}, строк в матрице цен: {price_matrix.entry_count}"
            )
            session = RunexisSession(
                client=client,
                user_email=user_email,
                selected_project_ids=selected_project_ids,
                project_labels=project_labels,
                explicit_project_id=config.project_id,
                price_matrix=price_matrix,
            )
            return session, details
        except Exception:
            await client.close()
            raise

    async def fetch_free_numbers(
        self,
        session: RunexisSession,
        on_progress: ProgressCallback,
    ) -> ProviderFetchResult:
        project_targets: list[str | None] = (
            list(session.selected_project_ids) if session.selected_project_ids else [None]
        )
        items_by_number: dict[str, RawNumberItem] = {}
        method_notes: list[str] = []

        for proj_idx, pid in enumerate(project_targets, start=1):
            proj_label = session.project_labels.get(pid, pid) if pid else "общая витрина"
            # Strategy 1: fast single-call CSV export via POST /api/v1/numbers/showcase/file
            csv_ok = False
            try:
                await on_progress(
                    f"CSV ({proj_idx}/{len(project_targets)})",
                    len(items_by_number),
                    f"Запрос CSV-выгрузки витрины ({proj_label})…",
                )
                csv_text = await session.client.fetch_showcase_csv_raw(project_id=pid)
                parsed = parse_showcase_csv(csv_text, price_matrix=session.price_matrix)
                if parsed:
                    for item in parsed:
                        items_by_number[item.full_number] = item
                    csv_ok = True
                    method_notes.append(f"showcase/file CSV ({proj_label}: {len(parsed)})")
                    await on_progress(
                        "100%",
                        len(items_by_number),
                        f"CSV-выгрузка ({proj_label}): получено {len(parsed)} номеров",
                    )
            except RunexisApiError as exc:
                logger.info(
                    "Runexis showcase/file CSV failed for project=%s (%s); falling back to paginated GET /numbers/showcase",
                    pid,
                    exc,
                )

            if csv_ok:
                continue

            # Strategy 2: paginated GET /api/v1/numbers/showcase
            params: dict[str, Any] = {}
            if pid:
                params["project_id"] = pid
            rows, total = await session.client.request_paginated(
                "/numbers/showcase",
                base_params=params,
                on_page=on_progress,
                stage_label=f"Витрина ({proj_label})",
            )
            added = 0
            for raw_row in rows:
                item = _parse_showcase_json_item(raw_row, session.price_matrix)
                if item is not None:
                    items_by_number[item.full_number] = item
                    added += 1
            method_notes.append(f"showcase JSON ({proj_label}: {added}/{total})")

        items = list(items_by_number.values())
        with_purchase = sum(1 for i in items if i.purchase_price is not None)
        with_rent = sum(1 for i in items if i.monthly_fee is not None)
        details = (
            f"Метод: {'; '.join(method_notes)}; "
            f"всего уникальных: {len(items)}, с ценой покупки: {with_purchase}, с абонплатой: {with_rent}"
        )
        return ProviderFetchResult(items=items, details=details)

    async def fetch_purchased_numbers(
        self,
        session: RunexisSession,
        on_progress: ProgressCallback,
    ) -> ProviderFetchResult:
        items_by_number: dict[str, RawNumberItem] = {}
        status_counts: Counter[str] = Counter()
        skipped_counts: Counter[str] = Counter()

        base_params: dict[str, Any] = {}
        if session.explicit_project_id:
            base_params["project_id"] = session.explicit_project_id

        # Strategy 1: GET /api/v1/numbers/management (includes installationCost + subscriptionFee + tariff)
        used_fallback = False
        fallback_reason = ""
        try:
            rows, _total = await session.client.request_paginated(
                "/numbers/management",
                base_params=base_params,
                on_page=on_progress,
                stage_label="Купленные (/numbers/management)",
            )
        except RunexisApiError as exc:
            if exc.status_code in (403, 404, 405):
                used_fallback = True
                fallback_reason = f"HTTP {exc.status_code}"
                logger.info(
                    "Runexis /numbers/management unavailable (%s); falling back to GET /numbers",
                    fallback_reason,
                )
                rows, _total = await session.client.request_paginated(
                    "/numbers",
                    base_params=base_params,
                    on_page=on_progress,
                    stage_label="Купленные (/numbers)",
                )
            else:
                raise

        for raw_row in rows:
            keep, status_label = _is_purchased_status(raw_row)
            if not keep:
                skipped_counts[status_label] += 1
                continue
            status_counts[status_label] += 1
            item = _parse_management_json_item(raw_row, session.price_matrix)
            if item is not None:
                items_by_number[item.full_number] = item

        items = list(items_by_number.values())
        with_purchase = sum(1 for i in items if i.purchase_price is not None)
        with_rent = sum(1 for i in items if i.monthly_fee is not None)

        method_desc = (
            f"/numbers + тарифы (/numbers/management недоступен: {fallback_reason})"
            if used_fallback
            else "/numbers/management"
        )
        status_parts = [f"{k}={v}" for k, v in status_counts.most_common(6)]
        if skipped_counts:
            skipped_str = ", ".join(f"{k}={v}" for k, v in skipped_counts.most_common(4))
            status_parts.append(f"пропущено: {skipped_str}")
        status_summary = ", ".join(status_parts) if status_parts else "нет записей"

        details = (
            f"Метод: {method_desc}; статусы: {status_summary}; "
            f"всего: {len(items)}, с ценой покупки: {with_purchase}, с абонплатой: {with_rent}"
        )
        return ProviderFetchResult(items=items, details=details)

    async def close_session(self, session: RunexisSession) -> None:
        await session.client.close()


async def check_runexis_connection(
    raw_settings: dict[str, str],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ConnectionTestResult:
    """Strictly read-only auth & API capability probe for Runexis DID API settings modal."""
    try:
        config = build_runexis_config(raw_settings)
    except RunexisConfigError as exc:
        return ConnectionTestResult(ok=False, message=str(exc))

    try:
        async with RunexisApiClient(config, timeout=20.0, transport=transport) as client:
            await client.login()
            me = await client.get_me()
            user_email = str(me.get("email") or config.email).strip()
            user_name = str(me.get("name") or "").strip()

            tariffs_info = "недоступны"
            projects: dict[str, str] = {}
            try:
                tariffs = await client.list_tariffs()
                for t in tariffs:
                    pid = str(t.get("project_id") or "").strip()
                    if pid:
                        projects.setdefault(pid, str(t.get("project_name") or t.get("name") or pid).strip())
                tariffs_info = f"{len(tariffs)}"
            except RunexisApiError as exc:
                tariffs_info = f"ошибка HTTP {exc.status_code or '?'}"

            showcase_params: dict[str, Any] = {"page": 1, "limit": 1}
            if config.project_id:
                showcase_params["project_id"] = config.project_id
            elif len(projects) == 1:
                showcase_params["project_id"] = next(iter(projects.keys()))

            showcase_total: int | str = "недоступно"
            try:
                sc_body = await client.request_json("GET", "/numbers/showcase", params=showcase_params)
                sc_meta = sc_body.get("meta") if isinstance(sc_body.get("meta"), Mapping) else {}
                showcase_total = int(sc_meta.get("total") or 0)
            except RunexisApiError as exc:
                showcase_total = f"HTTP {exc.status_code or '?'}"

            purchased_info = "недоступно"
            try:
                mg_body = await client.request_json(
                    "GET",
                    "/numbers/management",
                    params={"page": 1, "limit": 1},
                )
                mg_meta = mg_body.get("meta") if isinstance(mg_body.get("meta"), Mapping) else {}
                purchased_info = f"{int(mg_meta.get('total') or 0)} (/numbers/management)"
            except RunexisApiError as exc:
                if exc.status_code in (403, 404, 405):
                    try:
                        nm_body = await client.request_json(
                            "GET",
                            "/numbers",
                            params={"page": 1, "limit": 1},
                        )
                        nm_meta = nm_body.get("meta") if isinstance(nm_body.get("meta"), Mapping) else {}
                        purchased_info = f"{int(nm_meta.get('total') or 0)} (/numbers, management: HTTP {exc.status_code})"
                    except RunexisApiError as exc2:
                        purchased_info = f"HTTP {exc2.status_code or '?'}"
                else:
                    purchased_info = f"HTTP {exc.status_code or '?'}"

            who = f"{user_name} ({user_email})" if user_name and user_name != user_email else user_email
            proj_text = ""
            if projects:
                proj_list = ", ".join(f"{name} [{pid}]" for pid, name in list(projects.items())[:3])
                if len(projects) > 3:
                    proj_list += f" и ещё {len(projects) - 3}"
                proj_text = f" Проекты: {proj_list}."

            return ConnectionTestResult(
                ok=True,
                message=(
                    f"Подключение к Runexis DID API успешно. Аккаунт: {who}. "
                    f"Тарифов: {tariffs_info}; свободных на витрине: {showcase_total}; "
                    f"купленных/партнёрских: {purchased_info}.{proj_text}"
                ),
                details={
                    "user": user_email,
                    "projects": projects,
                    "showcase_total": showcase_total,
                    "purchased_info": purchased_info,
                },
            )
    except (RunexisConfigError, RunexisApiError) as exc:
        return ConnectionTestResult(ok=False, message=str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.exception("Unexpected error during Runexis connection check")
        return ConnectionTestResult(
            ok=False,
            message=f"Неожиданная ошибка при проверке Runexis API: {exc}",
        )
