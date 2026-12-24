from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlunsplit

import httpx

from app.core.block_contract import ConnectionTestResult
from blocks.numbering.providers.base import (
    ProgressCallback,
    ProviderFetchResult,
    RawNumberItem,
    make_request_timeout,
    normalize_ru_phone,
    redact_secrets,
    to_decimal_price,
    validate_https_public_url,
    validate_url_ssrf,
)

logger = logging.getLogger("oss.numbering.uis")

UIS_PROVIDER_ID = "uis"
UIS_PROVIDER_LABEL = "UIS"
UIS_DEFAULT_URL = "https://dataapi.uiscom.ru/v2.0"
UIS_DOCS_URL = "https://www.uiscom.ru/academiya/spravochnyj-centr/dokumentatsiya-api/data_api/"

# Strict runtime allowlist of read-only UIS JSON-RPC 2.0 methods.
# Mutating methods (`enable.*`, `disable.*`, `create.*`, `update.*`, `set.*`) are forbidden.
_ALLOWED_READONLY_METHODS: frozenset[str] = frozenset(
    {
        "get.account",
        "get.available_virtual_numbers",
        "get.virtual_numbers",
        "get.available_ct_phone_prefixes",
    }
)

_ADAPTIVE_PAGE_LIMITS: tuple[int, ...] = (10_000, 5_000, 1_000, 500)
_MAX_OFFSET = 100_000
_MAX_PAGES_SAFETY = 5_000
_AVAILABLE_CATEGORIES: tuple[str, ...] = ("usual", "bronze", "silver", "gold")

# Owned/purchased numbers in `cleaning` (post-disconnect quarantine) are excluded.
_EXCLUDED_PURCHASED_STATUSES: frozenset[str] = frozenset({"cleaning"})


class UisConfigError(RuntimeError):
    """Raised when UIS Data API connection settings are missing or invalid."""


class UisApiError(RuntimeError):
    """Raised when UIS Data API returns a JSON-RPC/HTTP error or invalid payload."""

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        mnemonic: str | None = None,
        status_code: int | None = None,
        limits: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.mnemonic = mnemonic
        self.status_code = status_code
        self.limits = dict(limits) if isinstance(limits, Mapping) else None


def _parse_bool(raw: str | None, *, default: bool = True) -> bool:
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def normalize_uis_api_url(raw_url: str | None) -> str:
    """Normalize UIS Data API URL into `https://{host[:port]}/v2.0` (preserving explicit version path)."""
    parsed, netloc = validate_https_public_url(
        raw_url,
        default_url=UIS_DEFAULT_URL,
        label="UIS Data API",
        credentials_hint="Укажите API-ключ UIS (access_token) в отдельном поле настроек, а не внутри URL.",
        error_cls=UisConfigError,
    )

    path = parsed.path.rstrip("/")
    if not path:
        path = "/v2.0"

    return urlunsplit(("https", netloc, path, "", ""))


async def _validate_resolved_host_ssrf(api_url: str) -> None:
    await validate_url_ssrf(api_url, label="UIS Data API", error_cls=UisConfigError)


@dataclass(frozen=True, slots=True)
class UisConfig:
    api_url: str
    access_token: str
    verify_ssl: bool = True


def build_uis_config(raw_settings: Mapping[str, str]) -> UisConfig:
    api_url = normalize_uis_api_url(raw_settings.get("uis_api_url"))
    access_token = (raw_settings.get("uis_access_token") or "").strip()
    verify_ssl = _parse_bool(raw_settings.get("uis_verify_ssl"), default=True)

    if not access_token:
        raise UisConfigError("Не указан API-ключ (access_token) для UIS Data API.")

    return UisConfig(
        api_url=api_url,
        access_token=access_token,
        verify_ssl=verify_ssl,
    )


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _format_uis_rpc_error(
    method: str,
    code: int | None,
    message: str,
    mnemonic: str | None,
    field: str | None,
) -> str:
    mn = (mnemonic or "").strip().lower()
    if code == -32001 or mn in ("access_token_invalid", "access_token_expired", "access_token_blocked", "auth_error"):
        return (
            f"Ошибка авторизации UIS Data API ({mn or code}): "
            "проверьте актуальность и активность API-ключа (access_token)."
        )
    if code == -32003 or mn in ("ip_not_whitelisted", "forbidden"):
        if mn == "ip_not_whitelisted":
            return (
                "Доступ к UIS Data API отклонён (ip_not_whitelisted): "
                "добавьте внешний IP-адрес сервера в белый список в ЛК UIS "
                "(Администратор → Аккаунт → Правила и настройки безопасности → API)."
            )
        return (
            f"Недостаточно прав у API-ключа UIS для метода {method} ({mn or code}): "
            "проверьте право «Управление номерами: просмотр» в ЛК UIS."
        )
    if code == -32008 or mn in ("method_component_disabled", "parameter_component_disabled"):
        return f"Компонент API отключён для аккаунта UIS ({method}: {message or mn})."
    if code == -32009 or mn == "account_inactive":
        return "Аккаунт UIS неактивен (account_inactive)."
    if code == -32029 or mn == "limit_exceeded":
        return f"Превышен лимит запросов UIS Data API ({method}: {message or mn})."

    parts = [f"UIS Data API ({method}) вернул ошибку"]
    if code is not None:
        parts.append(f"code={code}")
    if mnemonic:
        parts.append(f"mnemonic={mnemonic}")
    if field:
        parts.append(f"field={field}")
    if message:
        parts.append(message)
    return ": ".join(parts[:1]) + " (" + ", ".join(parts[1:]) + ")" if len(parts) > 1 else parts[0]


def _format_limits_brief(limits: Mapping[str, Any] | None) -> str:
    if not isinstance(limits, Mapping) or not limits:
        return ""
    parts: list[str] = []
    if limits.get("minute_remaining") is not None and limits.get("minute_limit") is not None:
        parts.append(f"мин: {limits['minute_remaining']}/{limits['minute_limit']}")
    if limits.get("day_remaining") is not None and limits.get("day_limit") is not None:
        parts.append(f"сут: {limits['day_remaining']}/{limits['day_limit']}")
    return ", ".join(parts)


class UisApiClient:
    """Strictly read-only JSON-RPC 2.0 client for UIS Data API (`https://dataapi.uiscom.ru/v2.0`)."""

    def __init__(
        self,
        config: UisConfig,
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
        self._req_seq = 0
        self.last_limits: dict[str, Any] | None = None
        self._limits_recorded_at: float | None = None

    async def __aenter__(self) -> UisApiClient:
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
                "Content-Type": "application/json; charset=UTF-8",
            },
            transport=self._transport,
        )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _require_client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("UisApiClient is not started")
        return self._client

    def _update_limits(self, limits: Any) -> None:
        if isinstance(limits, Mapping) and limits:
            self.last_limits = dict(limits)
            self._limits_recorded_at = time.monotonic()

    def _mark_minute_window_waited(self) -> None:
        if self.last_limits is None:
            return
        updated = dict(self.last_limits)
        min_limit = _safe_int(updated.get("minute_limit"), 0)
        updated["minute_remaining"] = min_limit if min_limit > 1 else 2
        updated["minute_reset"] = 0
        self.last_limits = updated
        self._limits_recorded_at = time.monotonic()

    async def _sleep_if_minute_exhausted(self) -> None:
        if not self.last_limits or self._rate_limit_wait_cap <= 0:
            return
        min_rem = self.last_limits.get("minute_remaining")
        min_reset = self.last_limits.get("minute_reset")
        if min_rem is not None and _safe_int(min_rem, 10) <= 1:
            elapsed = (
                max(0.0, time.monotonic() - self._limits_recorded_at)
                if self._limits_recorded_at is not None
                else 0.0
            )
            raw_wait = float(_safe_int(min_reset, 5)) + 0.5 - elapsed
            if raw_wait > 0:
                wait_sec = min(raw_wait, self._rate_limit_wait_cap)
                logger.info(
                    "UIS minute limit nearly exhausted (%s left); waiting %.1fs",
                    min_rem,
                    wait_sec,
                )
                await asyncio.sleep(wait_sec)
            self._mark_minute_window_waited()

    async def rpc_call(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Execute a strictly read-only JSON-RPC 2.0 call against UIS Data API."""
        method_clean = (method or "").strip()
        if method_clean not in _ALLOWED_READONLY_METHODS:
            raise UisApiError(
                f"Запрещённый метод UIS Data API ({method_clean!r}): "
                "взаимодействие с API источников нумерации разрешено строго в режиме чтения "
                f"(разрешённые методы: {', '.join(sorted(_ALLOWED_READONLY_METHODS))})."
            )

        client = self._require_client()
        last_exc: Exception | None = None

        for attempt in range(3):
            await self._sleep_if_minute_exhausted()
            self._req_seq += 1
            rpc_params: dict[str, Any] = {"access_token": self.config.access_token}
            if params:
                for k, v in params.items():
                    if k != "access_token" and v is not None:
                        rpc_params[k] = v

            payload = {
                "jsonrpc": "2.0",
                "id": f"oss-{self._req_seq}",
                "method": method_clean,
                "params": rpc_params,
            }

            try:
                resp = await client.post(
                    self.config.api_url,
                    json=payload,
                    timeout=make_request_timeout(timeout),
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < 2:
                    await asyncio.sleep(0.75 * (attempt + 1))
                    continue
                safe_exc = redact_secrets(str(exc), self.config.access_token)
                raise UisApiError(
                    f"Сетевая ошибка UIS Data API ({method_clean}): {safe_exc}"
                ) from None
            except httpx.HTTPError as exc:
                safe_exc = redact_secrets(str(exc), self.config.access_token)
                raise UisApiError(
                    f"Ошибка HTTP UIS Data API ({method_clean}): {safe_exc}"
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
                raise UisApiError(
                    f"UIS Data API ({method_clean}) вернул HTTP {resp.status_code}: редиректы запрещены.",
                    status_code=resp.status_code,
                )

            if resp.status_code >= 400:
                snippet = redact_secrets(
                    (resp.text or "").strip().replace("\n", " ")[:200],
                    self.config.access_token,
                )
                raise UisApiError(
                    f"UIS Data API ({method_clean}) вернул HTTP {resp.status_code}: {snippet or 'ошибка сервера'}",
                    status_code=resp.status_code,
                )

            try:
                body = resp.json()
            except ValueError:
                raise UisApiError(
                    f"Некорректный JSON-ответ от UIS Data API ({method_clean}).",
                    status_code=resp.status_code,
                ) from None

            if not isinstance(body, Mapping):
                raise UisApiError(
                    f"Неожиданный формат ответа от UIS Data API ({method_clean}).",
                    status_code=resp.status_code,
                )

            err_obj = body.get("error")
            if isinstance(err_obj, Mapping):
                err_code = _safe_int(err_obj.get("code"), 0) or None
                err_msg = redact_secrets(
                    str(err_obj.get("message") or "").strip(),
                    self.config.access_token,
                )
                err_data = err_obj.get("data") if isinstance(err_obj.get("data"), Mapping) else {}
                mnemonic = str(err_data.get("mnemonic") or "").strip() or None
                field = str(err_data.get("field") or "").strip() or None
                err_meta = err_data.get("metadata") if isinstance(err_data.get("metadata"), Mapping) else {}
                err_limits = err_meta.get("limits") if isinstance(err_meta.get("limits"), Mapping) else None
                self._update_limits(err_limits)

                if (
                    (err_code == -32029 or (mnemonic or "").lower() == "limit_exceeded")
                    and attempt < 2
                    and self._rate_limit_wait_cap > 0
                ):
                    day_rem = err_limits.get("day_remaining") if err_limits else None
                    if day_rem is not None and _safe_int(day_rem, 1) <= 0:
                        raise UisApiError(
                            "Исчерпан суточный лимит запросов UIS Data API (day_remaining=0).",
                            code=err_code,
                            mnemonic=mnemonic,
                            limits=err_limits,
                        )
                    reset_sec = _safe_int(err_limits.get("minute_reset") if err_limits else None, 5)
                    wait_sec = min(max(1.0, float(reset_sec) + 1.0), self._rate_limit_wait_cap)
                    logger.warning("UIS rate limit hit (-32029) on %s; waiting %.1fs", method_clean, wait_sec)
                    await asyncio.sleep(wait_sec)
                    self._mark_minute_window_waited()
                    continue

                raise UisApiError(
                    redact_secrets(
                        _format_uis_rpc_error(method_clean, err_code, err_msg, mnemonic, field),
                        self.config.access_token,
                    ),
                    code=err_code,
                    mnemonic=mnemonic,
                    limits=err_limits,
                )

            result = body.get("result")
            if not isinstance(result, Mapping):
                raise UisApiError(f"Ответ UIS Data API ({method_clean}) не содержит поля result.")

            metadata = result.get("metadata")
            if isinstance(metadata, Mapping):
                self._update_limits(metadata.get("limits"))
                api_ver = metadata.get("api_version")
                if isinstance(api_ver, Mapping) and api_ver.get("current_version_deprecated"):
                    logger.warning(
                        "UIS Data API version %s is deprecated; latest is %s",
                        api_ver.get("current_version"),
                        api_ver.get("latest_version"),
                    )

            return dict(result)

        safe_last = redact_secrets(str(last_exc), self.config.access_token)
        raise UisApiError(f"Не удалось выполнить запрос {method_clean}: {safe_last}") from None

    async def get_account(self) -> dict[str, Any]:
        result = await self.rpc_call("get.account")
        data = result.get("data")
        if isinstance(data, list) and data and isinstance(data[0], Mapping):
            return dict(data[0])
        if isinstance(data, Mapping):
            return dict(data)
        return {}


def _parse_available_item(row: Mapping[str, Any]) -> RawNumberItem | None:
    raw_phone = str(row.get("phone_number") or "").strip()
    if not raw_phone:
        return None
    full_number = normalize_ru_phone(None, raw_phone)
    if not full_number:
        return None
    purchase_price = to_decimal_price(row.get("onetime_payment"))
    # Strictly use monthly_charge as recurring monthly fee (do not substitute min_charge).
    monthly_fee = to_decimal_price(row.get("monthly_charge"))
    return RawNumberItem(
        full_number=full_number,
        purchase_price=purchase_price,
        monthly_fee=monthly_fee,
    )


def _extract_purchased_status(row: Mapping[str, Any]) -> tuple[bool, str]:
    raw_status = str(row.get("status") or "").strip()
    label = raw_status or "unknown"
    key = raw_status.lower()
    if key in _EXCLUDED_PURCHASED_STATUSES:
        return False, label
    return True, label


def _parse_purchased_item(row: Mapping[str, Any]) -> RawNumberItem | None:
    raw_phone = str(row.get("virtual_phone_number") or row.get("phone_number") or "").strip()
    if not raw_phone:
        return None
    full_number = normalize_ru_phone(None, raw_phone)
    if not full_number:
        return None
    # UIS get.virtual_numbers does not return purchase/monthly pricing fields.
    return RawNumberItem(
        full_number=full_number,
        purchase_price=None,
        monthly_fee=None,
    )


@dataclass(slots=True)
class UisSession:
    client: UisApiClient
    account_name: str
    app_id: int | None
    balance: Any


async def _fetch_first_page_adaptive(
    client: UisApiClient,
    method: str,
    *,
    base_params: Mapping[str, Any] | None = None,
) -> tuple[list[Mapping[str, Any]], int, int]:
    """Fetch page 1 (`offset=0`) with adaptive limit discovery. Returns `(rows, total_items, chosen_limit)`."""
    chosen_limit = _ADAPTIVE_PAGE_LIMITS[-1]
    result: dict[str, Any] | None = None

    for candidate_limit in _ADAPTIVE_PAGE_LIMITS:
        params = dict(base_params or {})
        params["limit"] = candidate_limit
        params["offset"] = 0
        try:
            result = await client.rpc_call(method, params)
            chosen_limit = candidate_limit
            break
        except UisApiError as exc:
            if exc.code == -32602 and candidate_limit != _ADAPTIVE_PAGE_LIMITS[-1]:
                logger.info(
                    "UIS %s rejected limit=%d (code=%s, mnemonic=%s); retrying smaller limit",
                    method,
                    candidate_limit,
                    exc.code,
                    exc.mnemonic,
                )
                continue
            raise

    assert result is not None
    raw_data = result.get("data")
    rows = [r for r in raw_data if isinstance(r, Mapping)] if isinstance(raw_data, list) else []
    meta = result.get("metadata") if isinstance(result.get("metadata"), Mapping) else {}
    total_items = _safe_int(meta.get("total_items"), 0)
    eff_limit = chosen_limit
    if 0 < len(rows) < chosen_limit and total_items > len(rows):
        eff_limit = len(rows)
    return rows, total_items, eff_limit


async def _fetch_offset_pages(
    client: UisApiClient,
    method: str,
    *,
    eff_limit: int,
    start_offset: int,
    total_items: int,
    base_params: Mapping[str, Any] | None,
    on_rows: Any,
    on_progress: ProgressCallback | None,
    stage_label: str,
    initial_loaded: int,
) -> tuple[int, bool]:
    """Fetch remaining pages using `offset` up to `_MAX_OFFSET`. Returns `(loaded_count, hit_offset_cap)`."""
    loaded = initial_loaded
    offset = start_offset
    page_num = (start_offset // max(1, eff_limit)) + 1
    hit_cap = False

    while page_num <= _MAX_PAGES_SAFETY:
        if offset > _MAX_OFFSET:
            hit_cap = True
            break
        params = dict(base_params or {})
        params["limit"] = eff_limit
        params["offset"] = offset
        result = await client.rpc_call(method, params)
        raw_data = result.get("data")
        rows = [r for r in raw_data if isinstance(r, Mapping)] if isinstance(raw_data, list) else []
        if not rows:
            break
        on_rows(rows)
        loaded += len(rows)

        if on_progress is not None:
            if total_items > 0:
                pct = min(99, int(round((loaded / max(1, total_items)) * 100)))
                total_pages = max(1, math.ceil(total_items / max(1, eff_limit)))
                await on_progress(
                    f"{pct}% (стр. {page_num}/{total_pages})",
                    loaded,
                    f"{stage_label}: получено {loaded} из {total_items} (по {eff_limit}/стр.)",
                )
            else:
                await on_progress(
                    f"стр. {page_num}",
                    loaded,
                    f"{stage_label}: получено {loaded}",
                )

        if total_items > 0 and loaded >= total_items:
            break
        if total_items <= 0 and len(rows) < eff_limit:
            break
        offset += len(rows)
        page_num += 1

    return loaded, hit_cap


class UisProvider:
    """NumberingProvider adapter for UIS Data API v2.0 (`https://dataapi.uiscom.ru/v2.0`)."""

    id = UIS_PROVIDER_ID
    label = UIS_PROVIDER_LABEL

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        rate_limit_wait_cap: float = 65.0,
    ) -> None:
        self._transport = transport
        self._rate_limit_wait_cap = rate_limit_wait_cap

    def is_configured(self, raw_settings: Mapping[str, str]) -> tuple[bool, str]:
        enabled = _parse_bool(raw_settings.get("uis_enabled"), default=True)
        if not enabled:
            return False, "Источник UIS отключён в настройках блока."
        token = (raw_settings.get("uis_access_token") or "").strip()
        if not token:
            return False, "Не задан API-ключ (access_token) UIS в настройках блока «Нумерация»."
        return True, "OK"

    async def open_session(
        self,
        raw_settings: Mapping[str, str],
        on_progress: ProgressCallback,
    ) -> tuple[UisSession, str]:
        config = build_uis_config(raw_settings)
        client = UisApiClient(
            config,
            transport=self._transport,
            rate_limit_wait_cap=self._rate_limit_wait_cap,
        )
        await client.start()
        try:
            await on_progress("30%", None, "Проверка API-ключа (get.account)…")
            account = await client.get_account()
            account_name = str(account.get("name") or "").strip() or "Клиент UIS"
            app_id = _safe_int(account.get("app_id"), 0) or None
            balance = account.get("balance")

            parts = [f"Аккаунт: {account_name}"]
            if app_id is not None:
                parts.append(f"app_id={app_id}")
            if balance is not None:
                parts.append(f"баланс: {balance}")
            limits_str = _format_limits_brief(client.last_limits)
            if limits_str:
                parts.append(f"лимиты ({limits_str})")

            return (
                UisSession(
                    client=client,
                    account_name=account_name,
                    app_id=app_id,
                    balance=balance,
                ),
                "; ".join(parts),
            )
        except BaseException:
            await client.close()
            raise

    async def fetch_free_numbers(
        self,
        session: UisSession,
        on_progress: ProgressCallback,
    ) -> ProviderFetchResult:
        items_by_number: dict[str, RawNumberItem] = {}

        def _collect(rows: list[Mapping[str, Any]]) -> None:
            for r in rows:
                item = _parse_available_item(r)
                if item is not None:
                    items_by_number[item.full_number] = item

        # Step 1: Fetch page 1 sorted by phone_number ASC for deterministic offset pagination.
        # Note: live UIS Data API v2.0 rejects `phone_number > cursor` filters with -32602,
        # so we paginate directly by offset (and shard by category if total exceeds _MAX_OFFSET).
        sort_spec = [{"field": "phone_number", "order": "asc"}]
        sort_supported = True
        try:
            first_rows, total_items, eff_limit = await _fetch_first_page_adaptive(
                session.client,
                "get.available_virtual_numbers",
                base_params={"sort": sort_spec},
            )
        except UisApiError as exc:
            if exc.code == -32602:
                sort_supported = False
                first_rows, total_items, eff_limit = await _fetch_first_page_adaptive(
                    session.client,
                    "get.available_virtual_numbers",
                    base_params=None,
                )
            else:
                raise

        _collect(first_rows)
        loaded_raw = len(first_rows)

        if on_progress is not None:
            if total_items > 0:
                pct = min(
                    100 if loaded_raw >= total_items else 99,
                    int(round((loaded_raw / max(1, total_items)) * 100)),
                )
                total_pages = max(1, math.ceil(total_items / max(1, eff_limit)))
                await on_progress(
                    f"{pct}% (стр. 1/{total_pages})",
                    loaded_raw,
                    f"Свободные UIS: получено {loaded_raw} из {total_items} (по {eff_limit}/стр.)",
                )
            else:
                await on_progress(
                    "стр. 1",
                    loaded_raw,
                    f"Свободные UIS: получено {loaded_raw}",
                )

        strategy = "offset"
        need_more = bool(first_rows) and (
            (total_items > 0 and loaded_raw < total_items)
            or (total_items <= 0 and len(first_rows) >= eff_limit)
        )

        # Step 2: Offset pagination (up to _MAX_OFFSET), or category sharding when showcase exceeds limit.
        capped_categories: list[str] = []
        if need_more:
            base_params = {"sort": sort_spec} if sort_supported else None
            use_category_shards = total_items > _MAX_OFFSET + eff_limit
            if not use_category_shards:
                _, hit_cap = await _fetch_offset_pages(
                    session.client,
                    "get.available_virtual_numbers",
                    eff_limit=eff_limit,
                    start_offset=len(first_rows),
                    total_items=total_items,
                    base_params=base_params,
                    on_rows=_collect,
                    on_progress=on_progress,
                    stage_label="Свободные UIS",
                    initial_loaded=loaded_raw,
                )
                if hit_cap:
                    use_category_shards = True

            if use_category_shards:
                # Shard by category to stay under UIS offset<=100,000 limit
                strategy = "category-shards"
                for cat in _AVAILABLE_CATEGORIES:
                    shard_params: dict[str, Any] = {
                        "filter": {"field": "category", "operator": "=", "value": cat},
                    }
                    if sort_supported:
                        shard_params["sort"] = sort_spec
                    shard_res = await session.client.rpc_call(
                        "get.available_virtual_numbers",
                        {**shard_params, "limit": eff_limit, "offset": 0},
                    )
                    raw_shard_data = shard_res.get("data")
                    shard_first = (
                        [r for r in raw_shard_data if isinstance(r, Mapping)]
                        if isinstance(raw_shard_data, list)
                        else []
                    )
                    shard_meta = (
                        shard_res.get("metadata")
                        if isinstance(shard_res.get("metadata"), Mapping)
                        else {}
                    )
                    shard_total = _safe_int(shard_meta.get("total_items"), 0)
                    shard_eff_limit = eff_limit
                    if 0 < len(shard_first) < eff_limit and shard_total > len(shard_first):
                        shard_eff_limit = len(shard_first)
                    _collect(shard_first)
                    if shard_first and (
                        (shard_total > 0 and len(shard_first) < shard_total)
                        or (shard_total <= 0 and len(shard_first) >= shard_eff_limit)
                    ):
                        _, shard_hit_cap = await _fetch_offset_pages(
                            session.client,
                            "get.available_virtual_numbers",
                            eff_limit=shard_eff_limit,
                            start_offset=len(shard_first),
                            total_items=shard_total,
                            base_params=shard_params,
                            on_rows=_collect,
                            on_progress=on_progress,
                            stage_label=f"Свободные UIS ({cat})",
                            initial_loaded=len(shard_first),
                        )
                        if shard_hit_cap:
                            capped_categories.append(cat)
                            logger.warning(
                                "UIS get.available_virtual_numbers category=%s hit offset cap (%d)",
                                cat,
                                _MAX_OFFSET,
                            )

        items = list(items_by_number.values())
        with_purchase = sum(1 for i in items if i.purchase_price is not None)
        with_rent = sum(1 for i in items if i.monthly_fee is not None)
        total_note = f"{len(items)}/{total_items}" if total_items > 0 else f"{len(items)}"
        cap_note = f"; лимит offset для категорий: {', '.join(capped_categories)}" if capped_categories else ""
        details = (
            f"Метод: get.available_virtual_numbers ({strategy}, {total_note}); "
            f"всего уникальных: {len(items)}, с ценой покупки: {with_purchase}, с абонплатой: {with_rent}"
            f"{cap_note}"
        )
        return ProviderFetchResult(items=items, details=details)

    async def fetch_purchased_numbers(
        self,
        session: UisSession,
        on_progress: ProgressCallback,
    ) -> ProviderFetchResult:
        items_by_number: dict[str, RawNumberItem] = {}
        status_counts: Counter[str] = Counter()
        skipped_counts: Counter[str] = Counter()

        def _collect(rows: list[Mapping[str, Any]]) -> None:
            for r in rows:
                keep, status_label = _extract_purchased_status(r)
                if not keep:
                    skipped_counts[status_label] += 1
                    continue
                item = _parse_purchased_item(r)
                if item is not None:
                    status_counts[status_label] += 1
                    items_by_number[item.full_number] = item

        first_rows, total_items, eff_limit = await _fetch_first_page_adaptive(
            session.client,
            "get.virtual_numbers",
            base_params=None,
        )
        _collect(first_rows)
        loaded_raw = len(first_rows)

        if on_progress is not None:
            if total_items > 0:
                pct = min(
                    100 if loaded_raw >= total_items else 99,
                    int(round((loaded_raw / max(1, total_items)) * 100)),
                )
                total_pages = max(1, math.ceil(total_items / max(1, eff_limit)))
                await on_progress(
                    f"{pct}% (стр. 1/{total_pages})",
                    loaded_raw,
                    f"Купленные UIS: получено {loaded_raw} из {total_items}",
                )
            else:
                await on_progress(
                    "стр. 1",
                    loaded_raw,
                    f"Купленные UIS: получено {loaded_raw}",
                )

        purchased_hit_cap = False
        if first_rows and (
            (total_items > 0 and loaded_raw < total_items)
            or (total_items <= 0 and len(first_rows) >= eff_limit)
        ):
            _, purchased_hit_cap = await _fetch_offset_pages(
                session.client,
                "get.virtual_numbers",
                eff_limit=eff_limit,
                start_offset=len(first_rows),
                total_items=total_items,
                base_params=None,
                on_rows=_collect,
                on_progress=on_progress,
                stage_label="Купленные UIS",
                initial_loaded=loaded_raw,
            )
            if purchased_hit_cap:
                logger.warning("UIS get.virtual_numbers hit offset cap (%d)", _MAX_OFFSET)

        items = list(items_by_number.values())
        status_parts = [f"{k}={v}" for k, v in status_counts.most_common(6)]
        if skipped_counts:
            skipped_str = ", ".join(f"{k}={v}" for k, v in skipped_counts.most_common(4))
            status_parts.append(f"пропущено: {skipped_str}")
        status_summary = ", ".join(status_parts) if status_parts else "нет записей"
        cap_note = f"; достигнут лимит offset={_MAX_OFFSET}" if purchased_hit_cap else ""

        details = (
            f"Метод: get.virtual_numbers; статусы: {status_summary}; "
            f"всего: {len(items)} (API UIS не отдаёт цены для купленных номеров){cap_note}"
        )
        return ProviderFetchResult(items=items, details=details)

    async def close_session(self, session: UisSession) -> None:
        await session.client.close()


async def check_uis_connection(
    raw_settings: dict[str, str],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ConnectionTestResult:
    """Strictly read-only auth & API capability probe for UIS Data API settings modal."""
    try:
        config = build_uis_config(raw_settings)
    except UisConfigError as exc:
        return ConnectionTestResult(ok=False, message=str(exc))

    try:
        async with UisApiClient(config, timeout=20.0, transport=transport, rate_limit_wait_cap=0.0) as client:
            account = await client.get_account()
            account_name = str(account.get("name") or "").strip() or "Клиент UIS"
            app_id = _safe_int(account.get("app_id"), 0) or None
            balance = account.get("balance")

            free_total: int | str = "недоступно"
            free_ok = False
            try:
                free_res = await client.rpc_call(
                    "get.available_virtual_numbers",
                    {"limit": 1, "offset": 0},
                )
                free_meta = free_res.get("metadata") if isinstance(free_res.get("metadata"), Mapping) else {}
                free_total = _safe_int(free_meta.get("total_items"), len(free_res.get("data") or []))
                free_ok = True
            except UisApiError as exc:
                free_total = f"ошибка ({exc.mnemonic or exc.code or '?'})"

            purchased_total: int | str = "недоступно"
            purchased_ok = False
            try:
                purch_res = await client.rpc_call(
                    "get.virtual_numbers",
                    {"limit": 1, "offset": 0},
                )
                purch_meta = purch_res.get("metadata") if isinstance(purch_res.get("metadata"), Mapping) else {}
                purchased_total = _safe_int(purch_meta.get("total_items"), len(purch_res.get("data") or []))
                purchased_ok = True
            except UisApiError as exc:
                purchased_total = f"ошибка ({exc.mnemonic or exc.code or '?'})"

            who = f"{account_name} (ID {app_id})" if app_id is not None else account_name
            bal_text = f" Баланс: {balance}." if balance is not None else ""
            limits_str = _format_limits_brief(client.last_limits)
            limits_text = f" Лимиты: {limits_str}." if limits_str else ""

            if not free_ok and not purchased_ok:
                return ConnectionTestResult(
                    ok=False,
                    message=(
                        f"Авторизация в UIS Data API выполнена ({who}), но оба метода нумерации недоступны. "
                        f"Свободных номеров: {free_total}; подключённых: {purchased_total}.{limits_text}"
                    ),
                    details={
                        "account_name": account_name,
                        "app_id": app_id,
                        "balance": balance,
                        "free_total": free_total,
                        "purchased_total": purchased_total,
                        "limits": client.last_limits,
                    },
                )

            return ConnectionTestResult(
                ok=True,
                message=(
                    f"Подключение к UIS Data API успешно. Аккаунт: {who}.{bal_text} "
                    f"Свободных номеров: {free_total}; подключённых: {purchased_total}.{limits_text}"
                ),
                details={
                    "account_name": account_name,
                    "app_id": app_id,
                    "balance": balance,
                    "free_total": free_total,
                    "purchased_total": purchased_total,
                    "limits": client.last_limits,
                },
            )
    except (UisConfigError, UisApiError) as exc:
        return ConnectionTestResult(ok=False, message=str(exc))
    except Exception as exc:  # noqa: BLE001
        safe_exc = redact_secrets(str(exc), config.access_token)
        logger.error("Unexpected error during UIS connection check: %s", safe_exc)
        return ConnectionTestResult(
            ok=False,
            message=f"Неожиданная ошибка при проверке UIS Data API: {safe_exc}",
        )
