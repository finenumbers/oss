from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Mapping
from urllib.parse import quote, urlunsplit

import httpx

from app.core.block_contract import ConnectionTestResult
from blocks.numbering.providers.base import (
    ProgressCallback,
    ProviderFetchResult,
    RawNumberItem,
    first_non_none,
    make_request_timeout,
    normalize_ru_phone,
    redact_secrets,
    to_decimal_price,
    validate_https_public_url,
    validate_url_ssrf,
)

logger = logging.getLogger("oss.numbering.runexis")

RUNEXIS_PROVIDER_ID = "runexis"
RUNEXIS_PROVIDER_LABEL = "Runexis"
RUNEXIS_DEFAULT_URL = "https://didapi.runexis.ru"
RUNEXIS_API_PREFIX = "/api/v1"

_ADAPTIVE_PAGE_LIMITS: tuple[int, ...] = (10_000, 5_000, 1_000, 500, 100, 30)
_CANDIDATE_SILENT_CAPS: frozenset[int] = frozenset({25, 30, 50, 100, 200, 250, 500})
_PAGINATION_CONCURRENCY = 3
_MAX_PAGES_SAFETY = 5_000
_MAX_TAIL_DRIFT_PAGES = 5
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

# Strict runtime allowlist of read-only Runexis DID API GET endpoints.
_ALLOWED_GET_PATHS: frozenset[str] = frozenset(
    {
        "/me",
        "/tariffs",
        "/numbers/showcase",
        "/numbers/management",
        "/numbers",
    }
)
_TARIFF_DETAIL_PATH_RE = re.compile(r"^/tariffs/[^/?#]+$")


def _is_allowed_get_path(path: str) -> bool:
    if path in _ALLOWED_GET_PATHS:
        return True
    if _TARIFF_DETAIL_PATH_RE.fullmatch(path) and not path.endswith(("/.", "/..")):
        return True
    return False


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


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def normalize_runexis_base_url(raw_url: str | None) -> str:
    """Normalize Runexis API URL into `https://{host[:port]}` without trailing `/api/v1`."""
    parsed, netloc = validate_https_public_url(
        raw_url,
        default_url=RUNEXIS_DEFAULT_URL,
        label="Runexis API",
        credentials_hint="Укажите email и пароль Runexis в отдельных полях настроек, а не внутри URL.",
        error_cls=RunexisConfigError,
    )

    path = parsed.path.rstrip("/")
    for suffix in ("/docs/index.html", "/docs", RUNEXIS_API_PREFIX):
        if path.lower().endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")

    return urlunsplit(("https", netloc, path, "", "")).rstrip("/")


async def _validate_resolved_host_ssrf(base_url: str) -> None:
    await validate_url_ssrf(base_url, label="Runexis API", error_cls=RunexisConfigError)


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


def _extract_error_message(resp: httpx.Response, *secrets: str) -> str:
    try:
        body = resp.json()
        if isinstance(body, dict):
            msg = body.get("message") or body.get("error") or body.get("detail")
            if isinstance(msg, str) and msg.strip():
                return redact_secrets(msg.strip(), *secrets)
    except Exception:  # noqa: BLE001
        pass
    snippet = (resp.text or "").strip().replace("\n", " ")
    if len(snippet) > 200:
        snippet = snippet[:200] + "…"
    return redact_secrets(snippet, *secrets) if snippet else f"HTTP {resp.status_code}"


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
        rate_limit_wait_cap: float = 65.0,
    ) -> None:
        self.config = config
        self._timeout = timeout
        self._transport = transport
        self._rate_limit_wait_cap = rate_limit_wait_cap
        self._client: httpx.AsyncClient | None = None
        self._access_token: str | None = None
        self._refresh_token: str | None = None
        self._token_expire_ts: float | None = None
        self._auth_lock = asyncio.Lock()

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
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                resp = await client.post(
                    "/login",
                    json={"email": self.config.email, "password": self.config.password},
                )
            except httpx.TimeoutException as exc:
                last_exc = exc
                if attempt < 2:
                    await asyncio.sleep(0.75 * (attempt + 1))
                    continue
                raise RunexisApiError(
                    "Превышено время ожидания ответа от Runexis API при авторизации."
                ) from None
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < 2:
                    await asyncio.sleep(0.75 * (attempt + 1))
                    continue
                safe_exc = redact_secrets(str(exc), self.config.password)
                raise RunexisApiError(
                    f"Сетевая ошибка при подключении к Runexis API: {safe_exc}"
                ) from None
            except httpx.HTTPError as exc:
                safe_exc = redact_secrets(str(exc), self.config.password)
                raise RunexisApiError(
                    f"Сетевая ошибка при подключении к Runexis API: {safe_exc}"
                ) from None

            if resp.status_code == 429:
                if attempt < 2 and self._rate_limit_wait_cap > 0:
                    retry_after = _safe_int(resp.headers.get("Retry-After"), 0)
                    wait_sec = float(retry_after) if retry_after > 0 else 2.0 * (attempt + 1)
                    wait_sec = min(max(0.5, wait_sec), self._rate_limit_wait_cap)
                    await asyncio.sleep(wait_sec)
                    continue
            elif resp.status_code in (502, 503, 504) and attempt < 2:
                await asyncio.sleep(1.0 * (attempt + 1))
                continue

            if 300 <= resp.status_code < 400:
                raise RunexisApiError(
                    f"Runexis API вернул HTTP {resp.status_code} при входе: редиректы запрещены.",
                    status_code=resp.status_code,
                )

            if resp.status_code in (400, 401, 403):
                msg = _extract_error_message(resp, self.config.password)
                raise RunexisApiError(
                    f"Ошибка авторизации в Runexis API (HTTP {resp.status_code}): {msg}",
                    status_code=resp.status_code,
                )
            if resp.status_code >= 400:
                msg = _extract_error_message(resp, self.config.password)
                raise RunexisApiError(
                    f"Runexis API вернул ошибку при входе (HTTP {resp.status_code}): {msg}",
                    status_code=resp.status_code,
                )

            try:
                body = resp.json()
            except ValueError:
                raise RunexisApiError(
                    "Некорректный JSON-ответ от /api/v1/login Runexis API.",
                    status_code=resp.status_code,
                ) from None

            data = body.get("data") if isinstance(body, dict) else None
            if not isinstance(data, Mapping):
                raise RunexisApiError("Некорректный формат ответа /api/v1/login от Runexis API.")
            self._store_token_payload(data)
            return dict(data)

        safe_last = redact_secrets(str(last_exc), self.config.password)
        raise RunexisApiError(
            f"Не удалось выполнить авторизацию в Runexis API: {safe_last}"
        ) from None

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
        if (
            self._access_token
            and (
                self._token_expire_ts is None
                or time.time() < self._token_expire_ts - _TOKEN_REFRESH_MARGIN_SECONDS
            )
        ):
            return self._access_token

        async with self._auth_lock:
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

    async def _reauthenticate_after_401(self, failed_token: str) -> None:
        async with self._auth_lock:
            # Another concurrent request already refreshed the token
            if self._access_token and self._access_token != failed_token:
                return
            refreshed = await self.refresh_access_token()
            if not refreshed:
                await self.login()

    async def request_json(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Strictly read-only JSON request helper (enforces HTTP GET and path allowlist)."""
        method_upper = method.strip().upper()
        clean_path = (path or "").strip()
        if method_upper != "GET":
            raise RunexisApiError(
                f"Запрещённый HTTP-метод {method_upper} для Runexis API ({clean_path}): "
                "взаимодействие с API источников нумерации разрешено строго в режиме чтения (GET)."
            )
        if not _is_allowed_get_path(clean_path):
            raise RunexisApiError(
                f"Запрещённый путь Runexis API ({clean_path!r}): "
                "взаимодействие с API источников нумерации разрешено строго в режиме чтения (GET по белому списку)."
            )

        client = self._require_client()
        auth_retried = False
        last_exc: Exception | None = None
        attempt = 0

        while attempt < 3:
            token = await self._ensure_token()
            headers = {"Authorization": f"Bearer {token}"}
            try:
                resp = await client.request(
                    method_upper,
                    clean_path,
                    params=params,
                    json=json_body,
                    headers=headers,
                    timeout=make_request_timeout(timeout),
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < 2:
                    attempt += 1
                    await asyncio.sleep(0.75 * attempt)
                    continue
                safe_exc = redact_secrets(str(exc), self.config.password, token)
                raise RunexisApiError(
                    f"Сетевая ошибка Runexis API ({method_upper} {clean_path}): {safe_exc}"
                ) from None
            except httpx.HTTPError as exc:
                safe_exc = redact_secrets(str(exc), self.config.password, token)
                raise RunexisApiError(
                    f"Ошибка HTTP Runexis API ({method_upper} {clean_path}): {safe_exc}"
                ) from None

            if resp.status_code == 401 and not auth_retried:
                auth_retried = True
                await self._reauthenticate_after_401(token)
                continue

            if resp.status_code == 429:
                if attempt < 2 and self._rate_limit_wait_cap > 0:
                    attempt += 1
                    retry_after = _safe_int(resp.headers.get("Retry-After"), 0)
                    wait_sec = float(retry_after) if retry_after > 0 else 2.0 * attempt
                    wait_sec = min(max(0.5, wait_sec), self._rate_limit_wait_cap)
                    await asyncio.sleep(wait_sec)
                    continue
            elif resp.status_code in (502, 503, 504) and attempt < 2:
                attempt += 1
                await asyncio.sleep(1.0 * attempt)
                continue

            if 300 <= resp.status_code < 400:
                raise RunexisApiError(
                    f"Runexis API ({method_upper} {clean_path}) вернул HTTP {resp.status_code}: редиректы запрещены.",
                    status_code=resp.status_code,
                )

            if resp.status_code >= 400:
                msg = _extract_error_message(resp, self.config.password, token)
                raise RunexisApiError(
                    f"Runexis API ({method_upper} {clean_path}) вернул HTTP {resp.status_code}: {msg}",
                    status_code=resp.status_code,
                )

            try:
                body = resp.json()
            except ValueError:
                raise RunexisApiError(
                    f"Некорректный JSON-ответ от Runexis API ({method_upper} {clean_path}).",
                    status_code=resp.status_code,
                ) from None

            if not isinstance(body, dict):
                raise RunexisApiError(
                    f"Неожиданный формат ответа от Runexis API ({method_upper} {clean_path}).",
                    status_code=resp.status_code,
                )
            return body

        safe_last = redact_secrets(str(last_exc), self.config.password)
        raise RunexisApiError(
            f"Не удалось выполнить запрос {method_upper} {clean_path}: {safe_last}"
        ) from None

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
            total = _safe_int(meta.get("total"), 0)
            if page == 1 and 0 < len(rows) < limit and total > len(rows):
                limit = len(rows)
            if len(rows) < limit or (total > 0 and len(all_tariffs) >= total):
                break
            page += 1
        return all_tariffs

    async def get_tariff_detail(self, tariff_id: str) -> dict[str, Any]:
        clean_tid = str(tariff_id or "").strip()
        if not clean_tid or clean_tid in (".", ".."):
            raise RunexisApiError(f"Некорректный идентификатор тарифа Runexis: {tariff_id!r}")
        encoded_tid = quote(clean_tid, safe="")
        body = await self.request_json("GET", f"/tariffs/{encoded_tid}")
        data = body.get("data")
        return dict(data) if isinstance(data, Mapping) else {}

    async def request_paginated(
        self,
        path: str,
        *,
        base_params: Mapping[str, Any] | None = None,
        on_page: ProgressCallback | None = None,
        stage_label: str = "",
        concurrency: int = _PAGINATION_CONCURRENCY,
        row_parser: Callable[[Mapping[str, Any]], Any] | None = None,
    ) -> tuple[list[Any], int]:
        """Fetch all pages of a `{data: [...], meta: {total, page, limit}}` endpoint via pure GET."""

        def _convert_rows(raw_rows: list[Any]) -> list[Any]:
            out: list[Any] = []
            for r in raw_rows:
                if not isinstance(r, Mapping):
                    continue
                if row_parser is not None:
                    parsed = row_parser(r)
                    if parsed is not None:
                        out.append(parsed)
                else:
                    out.append(dict(r))
            return out

        # 1. Fetch page 1 with adaptive page size to discover effective limit and total count
        first_body: dict[str, Any] | None = None
        chosen_limit = _ADAPTIVE_PAGE_LIMITS[-1]
        for candidate_limit in _ADAPTIVE_PAGE_LIMITS:
            params = dict(base_params or {})
            params["page"] = 1
            params["limit"] = candidate_limit
            try:
                first_body = await self.request_json("GET", path, params=params)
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

        assert first_body is not None
        first_raw = first_body.get("data")
        if not isinstance(first_raw, list) or not first_raw:
            return [], 0

        meta = first_body.get("meta") if isinstance(first_body.get("meta"), Mapping) else {}
        try:
            total_reported = int(meta.get("total") or 0)
        except (TypeError, ValueError):
            total_reported = 0

        eff_limit = chosen_limit
        meta_limit = _safe_int(meta.get("limit"), 0)
        if meta_limit > 0:
            eff_limit = meta_limit
        if 0 < len(first_raw) < eff_limit and total_reported > len(first_raw):
            eff_limit = len(first_raw)

        first_items = _convert_rows(first_raw)
        loaded_raw_count = len(first_raw)

        if total_reported > 0:
            raw_total_pages = max(1, math.ceil(total_reported / max(1, eff_limit)))
            if raw_total_pages > _MAX_PAGES_SAFETY:
                logger.warning(
                    "Runexis %s total_pages=%d exceeds safety limit %d; truncating",
                    path,
                    raw_total_pages,
                    _MAX_PAGES_SAFETY,
                )
            total_pages = min(_MAX_PAGES_SAFETY, raw_total_pages)
        else:
            total_pages = 0

        if on_page is not None:
            if total_reported > 0:
                pct = min(99 if total_pages > 1 else 100, int(round((loaded_raw_count / total_reported) * 100)))
                progress = f"{pct}% (стр. 1/{total_pages})"
                detail = f"{stage_label}: получено {loaded_raw_count} из {total_reported} (по {eff_limit}/стр.)"
            else:
                progress = "стр. 1"
                detail = f"{stage_label}: получено {loaded_raw_count}"
            await on_page(progress, loaded_raw_count, detail)

        probe_silent_cap = (
            total_reported <= 0
            and 0 < len(first_raw) < eff_limit
            and len(first_raw) in _CANDIDATE_SILENT_CAPS
        )
        if total_reported > 0 and loaded_raw_count >= total_reported:
            return first_items, total_reported
        if total_reported <= 0 and len(first_raw) < eff_limit and not probe_silent_cap:
            return first_items, loaded_raw_count

        def _row_fingerprints(raw_rows: list[Any]) -> list[str]:
            fps: list[str] = []
            for r in raw_rows:
                if not isinstance(r, Mapping):
                    continue
                rid = r.get("id")
                if rid is not None and str(rid).strip():
                    fps.append(f"id:{rid}")
                else:
                    fps.append(f"n:{r.get('code') or ''}:{r.get('number') or r.get('phone_number') or ''}")
            return fps

        # 2. Known total_pages -> polite concurrent GET pagination preserving deterministic page order
        if total_pages > 1:
            pages_items: dict[int, list[Any]] = {1: first_items}
            pages_raw_lens: dict[int, int] = {1: len(first_raw)}
            seen_fps: set[str] = set(_row_fingerprints(first_raw))
            completed_pages = 1
            sem = asyncio.Semaphore(max(1, concurrency))

            async def _fetch_one(page_num: int) -> None:
                nonlocal loaded_raw_count, completed_pages
                async with sem:
                    params = dict(base_params or {})
                    params["page"] = page_num
                    params["limit"] = eff_limit
                    body = await self.request_json("GET", path, params=params)
                rows = body.get("data")
                if isinstance(rows, list) and rows:
                    pages_items[page_num] = _convert_rows(rows)
                    pages_raw_lens[page_num] = len(rows)
                    seen_fps.update(_row_fingerprints(rows))
                    loaded_raw_count += len(rows)
                else:
                    pages_items[page_num] = []
                    pages_raw_lens[page_num] = 0
                completed_pages += 1
                if on_page is not None:
                    pct = min(99, int(round((loaded_raw_count / max(1, total_reported)) * 100)))
                    await on_page(
                        f"{pct}% (стр. {completed_pages}/{total_pages})",
                        loaded_raw_count,
                        f"{stage_label}: получено {loaded_raw_count} из {total_reported} (по {eff_limit}/стр.)",
                    )

            tasks = [asyncio.create_task(_fetch_one(p)) for p in range(2, total_pages + 1)]
            try:
                await asyncio.gather(*tasks)
            except BaseException:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

            collected: list[Any] = []
            for p in range(1, total_pages + 1):
                collected.extend(pages_items.get(p, ()))

            # Handle small upward drift in total during sync if the final page was full
            if pages_raw_lens.get(total_pages, 0) >= eff_limit and total_reported < loaded_raw_count + eff_limit:
                extra_page = total_pages + 1
                extra_fetched = 0
                stale_pages = 0
                while extra_page <= _MAX_PAGES_SAFETY and extra_fetched < _MAX_TAIL_DRIFT_PAGES:
                    params = dict(base_params or {})
                    params["page"] = extra_page
                    params["limit"] = eff_limit
                    body = await self.request_json("GET", path, params=params)
                    rows = body.get("data")
                    if not isinstance(rows, list) or not rows:
                        break
                    fps = _row_fingerprints(rows)
                    new_fps = [fp for fp in fps if fp not in seen_fps]
                    seen_fps.update(new_fps)
                    collected.extend(_convert_rows(rows))
                    loaded_raw_count += len(rows)
                    extra_fetched += 1
                    if not new_fps:
                        stale_pages += 1
                        if stale_pages >= 2:
                            break
                    else:
                        stale_pages = 0
                    if len(rows) < eff_limit:
                        break
                    extra_page += 1

            return collected, max(total_reported, loaded_raw_count)

        # 3. Unknown total -> sequential GET pagination until a short/empty/stale page
        collected_seq: list[Any] = list(first_items)
        seen_seq_fps: set[str] = set(_row_fingerprints(first_raw))
        page = 2
        stale_pages = 0
        while page <= _MAX_PAGES_SAFETY:
            params = dict(base_params or {})
            params["page"] = page
            params["limit"] = eff_limit
            body = await self.request_json("GET", path, params=params)
            rows = body.get("data")
            if not isinstance(rows, list) or not rows:
                break
            if probe_silent_cap:
                eff_limit = len(first_raw)
                probe_silent_cap = False
            fps = _row_fingerprints(rows)
            new_fps = [fp for fp in fps if fp not in seen_seq_fps]
            seen_seq_fps.update(new_fps)
            collected_seq.extend(_convert_rows(rows))
            loaded_raw_count += len(rows)
            if not new_fps:
                stale_pages += 1
                if stale_pages >= 2:
                    logger.warning(
                        "Runexis %s returned 2 consecutive pages with 0 new rows (page=%d); stopping.",
                        path,
                        page,
                    )
                    break
            else:
                stale_pages = 0
            if on_page is not None:
                await on_page(
                    f"стр. {page}",
                    loaded_raw_count,
                    f"{stage_label}: получено {loaded_raw_count}",
                )
            if len(rows) < eff_limit:
                break
            page += 1

        return collected_seq, loaded_raw_count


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
    purchase = first_non_none(
        to_decimal_price(row.get("installationCost")),
        to_decimal_price(row.get("installation_cost")),
        to_decimal_price(tariff.get("purchase_price")),
    )
    rent = first_non_none(
        to_decimal_price(row.get("subscriptionFee")),
        to_decimal_price(row.get("subscription_fee")),
        to_decimal_price(tariff.get("rent_price")),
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
        purchase = first_non_none(
            to_decimal_price(row.get("meraPrice")),
            to_decimal_price(row.get("mera_price")),
        )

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

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        rate_limit_wait_cap: float = 65.0,
    ) -> None:
        self._transport = transport
        self._rate_limit_wait_cap = rate_limit_wait_cap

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
        client = RunexisApiClient(
            config,
            transport=self._transport,
            rate_limit_wait_cap=self._rate_limit_wait_cap,
        )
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
        except BaseException:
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

        for pid in project_targets:
            proj_label = session.project_labels.get(pid, pid) if pid else "общая витрина"
            params: dict[str, Any] = {}
            if pid:
                params["project_id"] = pid
            parsed_items, total = await session.client.request_paginated(
                "/numbers/showcase",
                base_params=params,
                on_page=on_progress,
                stage_label=f"Витрина ({proj_label})",
                concurrency=_PAGINATION_CONCURRENCY,
                row_parser=lambda raw_row: _parse_showcase_json_item(raw_row, session.price_matrix),
            )
            added = 0
            for item in parsed_items:
                items_by_number[item.full_number] = item
                added += 1
            method_notes.append(f"GET /numbers/showcase ({proj_label}: {added}/{total})")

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
        async with RunexisApiClient(
            config,
            timeout=20.0,
            transport=transport,
            rate_limit_wait_cap=0.0,
        ) as client:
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
            showcase_ok = False
            try:
                sc_body = await client.request_json("GET", "/numbers/showcase", params=showcase_params)
                sc_meta = sc_body.get("meta") if isinstance(sc_body.get("meta"), Mapping) else {}
                showcase_total = int(sc_meta.get("total") or 0)
                showcase_ok = True
            except RunexisApiError as exc:
                showcase_total = f"HTTP {exc.status_code or '?'}"

            purchased_params: dict[str, Any] = {"page": 1, "limit": 1}
            if config.project_id:
                purchased_params["project_id"] = config.project_id

            purchased_info = "недоступно"
            purchased_ok = False
            try:
                mg_body = await client.request_json(
                    "GET",
                    "/numbers/management",
                    params=purchased_params,
                )
                mg_meta = mg_body.get("meta") if isinstance(mg_body.get("meta"), Mapping) else {}
                purchased_info = f"{int(mg_meta.get('total') or 0)} (/numbers/management)"
                purchased_ok = True
            except RunexisApiError as exc:
                if exc.status_code in (403, 404, 405):
                    try:
                        nm_body = await client.request_json(
                            "GET",
                            "/numbers",
                            params=purchased_params,
                        )
                        nm_meta = nm_body.get("meta") if isinstance(nm_body.get("meta"), Mapping) else {}
                        purchased_info = f"{int(nm_meta.get('total') or 0)} (/numbers, management: HTTP {exc.status_code})"
                        purchased_ok = True
                    except RunexisApiError as exc2:
                        purchased_info = f"HTTP {exc2.status_code or '?'}"
                else:
                    purchased_info = f"HTTP {exc.status_code or '?'}"

            who = f"{user_name} ({user_email})" if user_name and user_name != user_email else user_email
            proj_text = ""
            if config.project_id:
                proj_label = projects.get(config.project_id, config.project_id)
                proj_text = f" Выбранный проект: {proj_label} [{config.project_id}]."
            elif projects:
                proj_list = ", ".join(f"{name} [{pid}]" for pid, name in list(projects.items())[:3])
                if len(projects) > 3:
                    proj_list += f" и ещё {len(projects) - 3}"
                proj_text = f" Проекты: {proj_list}."

            if not showcase_ok and not purchased_ok:
                return ConnectionTestResult(
                    ok=False,
                    message=(
                        f"Авторизация в Runexis DID API выполнена ({who}), но оба метода нумерации недоступны. "
                        f"Витрина: {showcase_total}; купленных/партнёрских: {purchased_info}.{proj_text}"
                    ),
                    details={
                        "user": user_email,
                        "project_id": config.project_id,
                        "projects": projects,
                        "showcase_total": showcase_total,
                        "purchased_info": purchased_info,
                    },
                )

            return ConnectionTestResult(
                ok=True,
                message=(
                    f"Подключение к Runexis DID API успешно. Аккаунт: {who}. "
                    f"Тарифов: {tariffs_info}; свободных на витрине: {showcase_total}; "
                    f"купленных/партнёрских: {purchased_info}.{proj_text}"
                ),
                details={
                    "user": user_email,
                    "project_id": config.project_id,
                    "projects": projects,
                    "showcase_total": showcase_total,
                    "purchased_info": purchased_info,
                },
            )
    except (RunexisConfigError, RunexisApiError) as exc:
        return ConnectionTestResult(ok=False, message=str(exc))
    except Exception as exc:  # noqa: BLE001
        safe_exc = redact_secrets(str(exc), config.password)
        logger.error("Unexpected error during Runexis connection check: %s", safe_exc)
        return ConnectionTestResult(
            ok=False,
            message=f"Неожиданная ошибка при проверке Runexis API: {safe_exc}",
        )
