from __future__ import annotations

import asyncio
import logging
import math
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

logger = logging.getLogger("oss.numbering.mcn")

MCN_PROVIDER_ID = "mcn"
MCN_PROVIDER_LABEL = "MCN Telecom"
MCN_SHOP_DEFAULT_URL = "https://shop.mcn.ru"
MCN_VPBX_DEFAULT_URL = "https://vpbx.mcn.ru"
MCN_DOCS_URL = "https://apidocs.mcn.ru/"

_DEFAULT_RU_COUNTRY_CODE = 643

# Strict runtime allowlists of read-only HTTP GET paths for MCN Telecom APIs.
# Mutating methods (`POST`, `PUT`, `PATCH`, `DELETE`) and paths outside these sets are forbidden.
_ALLOWED_SHOP_GET_PATHS: frozenset[str] = frozenset(
    {
        "/api/protected/showcase/countries",
        "/api/protected/showcase/cities",
        "/api/protected/showcase/numbers",
        "/api/protected/showcase/info",
    }
)
_ALLOWED_VPBX_GET_PATHS: frozenset[str] = frozenset(
    {
        "/api/protected/vpbx/settings",
        "/api/protected/phone/composite-dids",
    }
)

_SHOP_ADAPTIVE_LIMITS: tuple[int, ...] = (2_000, 1_000, 500, 200, 100, 50, 25)
_SHOP_PAGINATION_CONCURRENCY = 2
_VPBX_ADAPTIVE_LIMITS: tuple[int, ...] = (200, 100, 50)
_CANDIDATE_SILENT_CAPS: frozenset[int] = frozenset({25, 50, 100, 200, 250, 500})
_MAX_PAGES_SAFETY = 5_000
_MAX_TAIL_DRIFT_PAGES = 5


class McnConfigError(RuntimeError):
    """Raised when MCN Telecom API connection settings are missing or invalid."""


class McnApiError(RuntimeError):
    """Raised when MCN Telecom API returns an HTTP error or invalid payload."""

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


def normalize_mcn_base_url(
    raw_url: str | None,
    *,
    default_url: str,
    label: str = "MCN Telecom API",
) -> str:
    """Normalize an MCN Telecom service base URL into `https://{host[:port]}` without `/api/protected`."""
    parsed, netloc = validate_https_public_url(
        raw_url,
        default_url=default_url,
        label=label,
        credentials_hint="Укажите API-токен MCN Telecom в отдельном поле настроек, а не внутри URL.",
        error_cls=McnConfigError,
    )

    path = parsed.path.rstrip("/")
    for suffix in (
        "/api/openapi/protected-json",
        "/api/protected/swagger",
        "/api/protected",
        "/swagger",
        "/docs",
    ):
        if path.lower().endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")

    return urlunsplit(("https", netloc, path, "", "")).rstrip("/")


async def _validate_resolved_host_ssrf(base_url: str, label: str) -> None:
    await validate_url_ssrf(base_url, label=label, error_cls=McnConfigError)


@dataclass(frozen=True, slots=True)
class McnConfig:
    shop_api_url: str
    vpbx_api_url: str
    api_token: str
    verify_ssl: bool = True


def _clean_bearer_token(raw_token: str | None) -> str:
    token = (raw_token or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return token


def build_mcn_config(raw_settings: Mapping[str, str]) -> McnConfig:
    shop_api_url = normalize_mcn_base_url(
        raw_settings.get("mcn_shop_api_url"),
        default_url=MCN_SHOP_DEFAULT_URL,
        label="витрины MCN Telecom",
    )
    vpbx_api_url = normalize_mcn_base_url(
        raw_settings.get("mcn_vpbx_api_url"),
        default_url=MCN_VPBX_DEFAULT_URL,
        label="ВАТС MCN Telecom",
    )
    api_token = _clean_bearer_token(raw_settings.get("mcn_api_token"))
    verify_ssl = _parse_bool(raw_settings.get("mcn_verify_ssl"), default=True)

    if not api_token:
        raise McnConfigError("Не указан API-токен (Bearer) для MCN Telecom.")

    return McnConfig(
        shop_api_url=shop_api_url,
        vpbx_api_url=vpbx_api_url,
        api_token=api_token,
        verify_ssl=verify_ssl,
    )


def _extract_error_message(resp: httpx.Response, *secrets: str) -> str:
    try:
        body = resp.json()
        if isinstance(body, Mapping):
            msg = body.get("message") or body.get("error") or body.get("detail")
            if isinstance(msg, list):
                msg = "; ".join(str(x) for x in msg if x)
            if isinstance(msg, str) and msg.strip():
                return redact_secrets(msg.strip(), *secrets)
    except Exception:  # noqa: BLE001
        pass
    snippet = (resp.text or "").strip().replace("\n", " ")
    return redact_secrets(snippet[:200], *secrets) if snippet else f"HTTP {resp.status_code}"


def _format_http_error(service_label: str, path: str, resp: httpx.Response, *secrets: str) -> str:
    detail = _extract_error_message(resp, *secrets)
    if resp.status_code == 401:
        return (
            f"Ошибка авторизации MCN Telecom ({service_label}, HTTP 401): "
            "проверьте актуальность API-токена (Bearer) в настройках блока."
        )
    if resp.status_code == 403:
        return (
            f"Доступ к MCN Telecom ({service_label}, HTTP 403) отклонён: "
            "проверьте права API-токена и белый список IP-адресов в ЛК MCN Telecom."
        )
    return f"MCN Telecom ({service_label} {path}) вернул HTTP {resp.status_code}: {detail}"


class McnApiClient:
    """Strictly read-only HTTP GET client for MCN Telecom Shop & VPBX protected APIs."""

    def __init__(
        self,
        config: McnConfig,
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

    async def __aenter__(self) -> McnApiClient:
        await self.start()
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.close()

    async def start(self) -> None:
        if self._client is not None:
            return
        if self._transport is None:
            await _validate_resolved_host_ssrf(self.config.shop_api_url, "витрины MCN Telecom")
            await _validate_resolved_host_ssrf(self.config.vpbx_api_url, "ВАТС MCN Telecom")
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(self._timeout, connect=15.0),
            verify=self.config.verify_ssl,
            follow_redirects=False,
            headers={
                "Accept": "application/json",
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
            raise RuntimeError("McnApiClient is not started")
        return self._client

    async def _get(
        self,
        *,
        service: str,
        base_url: str,
        allowlist: frozenset[str],
        path: str,
        params: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        clean_path = (path or "").strip()
        if clean_path not in allowlist:
            raise McnApiError(
                f"Запрещённый путь MCN Telecom API ({service}: {clean_path!r}): "
                "взаимодействие с API источников нумерации разрешено строго в режиме чтения (GET по белому списку)."
            )

        client = self._require_client()
        url = f"{base_url}{clean_path}"
        query_params = {k: v for k, v in (params or {}).items() if v is not None}
        last_exc: Exception | None = None

        for attempt in range(3):
            try:
                resp = await client.get(
                    url,
                    params=query_params or None,
                    timeout=make_request_timeout(timeout),
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < 2:
                    await asyncio.sleep(0.75 * (attempt + 1))
                    continue
                safe_exc = redact_secrets(str(exc), self.config.api_token)
                raise McnApiError(
                    f"Сетевая ошибка MCN Telecom ({service} {clean_path}): {safe_exc}"
                ) from None
            except httpx.HTTPError as exc:
                safe_exc = redact_secrets(str(exc), self.config.api_token)
                raise McnApiError(
                    f"Ошибка HTTP MCN Telecom ({service} {clean_path}): {safe_exc}"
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
                raise McnApiError(
                    f"MCN Telecom ({service} {clean_path}) вернул HTTP {resp.status_code}: редиректы запрещены.",
                    status_code=resp.status_code,
                )

            if resp.status_code >= 400:
                raise McnApiError(
                    _format_http_error(service, clean_path, resp, self.config.api_token),
                    status_code=resp.status_code,
                )

            try:
                return resp.json()
            except ValueError:
                raise McnApiError(
                    f"Некорректный JSON-ответ от MCN Telecom ({service} {clean_path}).",
                    status_code=resp.status_code,
                ) from None

        safe_last = redact_secrets(str(last_exc), self.config.api_token)
        raise McnApiError(
            f"Не удалось выполнить GET {service} {clean_path}: {safe_last}"
        ) from None

    async def shop_get(
        self,
        path: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        return await self._get(
            service="Витрина",
            base_url=self.config.shop_api_url,
            allowlist=_ALLOWED_SHOP_GET_PATHS,
            path=path,
            params=params,
            timeout=timeout,
        )

    async def vpbx_get(
        self,
        path: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        return await self._get(
            service="ВАТС",
            base_url=self.config.vpbx_api_url,
            allowlist=_ALLOWED_VPBX_GET_PATHS,
            path=path,
            params=params,
            timeout=timeout,
        )


def _resolve_ru_country_code(payload: Any) -> tuple[int, str]:
    """Extract Russian `country_code` from `/api/protected/showcase/countries` response."""
    countries: list[Mapping[str, Any]] = []
    default_code = 0

    if isinstance(payload, Mapping):
        default_code = _safe_int(payload.get("defaultCountryCode"), 0)
        raw_list = payload.get("countries")
        if isinstance(raw_list, list):
            countries = [c for c in raw_list if isinstance(c, Mapping)]
    elif isinstance(payload, list):
        countries = [c for c in payload if isinstance(c, Mapping)]

    # 1. Exact ISO alpha-3 RUS
    for c in countries:
        if str(c.get("country_alpha_3") or "").strip().upper() == "RUS":
            code = _safe_int(c.get("country_code"), 0)
            if code > 0:
                title = str(c.get("country_rus") or c.get("country_title") or "Россия").strip()
                return code, title

    # 2. Exact ISO numeric 643
    for c in countries:
        code = _safe_int(c.get("country_code"), 0)
        if code == _DEFAULT_RU_COUNTRY_CODE:
            title = str(c.get("country_rus") or c.get("country_title") or "Россия").strip()
            return code, title

    # 3. Name match (Russia / Россия) — avoids confusing Russia with Kazakhstan (+7)
    for c in countries:
        rus_name = str(c.get("country_rus") or c.get("country_rus_full") or "").lower()
        en_name = str(c.get("country_title") or "").lower()
        if "росси" in rus_name or "russia" in en_name:
            code = _safe_int(c.get("country_code"), 0)
            if code > 0:
                title = str(c.get("country_rus") or c.get("country_title") or "Россия").strip()
                return code, title

    if default_code > 0:
        return default_code, "по умолчанию"
    return _DEFAULT_RU_COUNTRY_CODE, "по умолчанию"


def _parse_showcase_item(row: Mapping[str, Any]) -> tuple[RawNumberItem | None, bool]:
    """Parse `MappedNumberResponseDto` into `RawNumberItem`. Returns `(item, has_positive_setup_fee)`."""
    raw_phone: Any = row.get("number")
    if raw_phone is None or str(raw_phone).strip() == "":
        raw_phone = row.get("voip_number")

    full_number: str | None = None
    if raw_phone is not None and str(raw_phone).strip() != "":
        full_number = normalize_ru_phone(None, raw_phone)
    else:
        ndc = row.get("ndc") or row.get("common_ndc")
        sub = row.get("number_subscriber") or row.get("common_number_subscriber")
        if ndc is not None and sub is not None:
            full_number = normalize_ru_phone(ndc, sub)

    if not full_number or not (len(full_number) == 11 and full_number.startswith("7")):
        return None, False

    default_tariff = row.get("default_tariff")
    tariff_map: Mapping[str, Any] = default_tariff if isinstance(default_tariff, Mapping) else {}

    setup_fee = to_decimal_price(tariff_map.get("price_setup"))
    has_positive_setup = setup_fee is not None and setup_fee > 0

    purchase_price = to_decimal_price(row.get("price"))
    if purchase_price is None:
        purchase_price = setup_fee

    monthly_fee = to_decimal_price(tariff_map.get("price_per_period"))
    if monthly_fee is None:
        monthly_fee = to_decimal_price(tariff_map.get("cost_per_period"))

    return (
        RawNumberItem(
            full_number=full_number,
            purchase_price=purchase_price,
            monthly_fee=monthly_fee,
        ),
        has_positive_setup,
    )


def _is_active_composite_did(row: Mapping[str, Any]) -> tuple[bool, str]:
    """Keep strictly active purchased DIDs (`enabled=True` and empty `disabledAt`)."""
    enabled_raw = row.get("enabled")
    disabled_at = str(row.get("disabledAt") or "").strip()
    if enabled_raw is not True:
        return False, "disabled"
    if disabled_at:
        return False, "disabled_at"
    return True, "active"


def _parse_composite_did(row: Mapping[str, Any]) -> RawNumberItem | None:
    raw_phone = str(row.get("did") or row.get("didFormatted") or "").strip()
    if not raw_phone:
        return None
    full_number = normalize_ru_phone(None, raw_phone)
    if not full_number:
        return None
    # MCN VPBX `/api/protected/phone/composite-dids` does not return pricing fields.
    return RawNumberItem(
        full_number=full_number,
        purchase_price=None,
        monthly_fee=None,
    )


@dataclass(slots=True)
class McnSession:
    client: McnApiClient
    account_id: int | None
    vpbx_total: int | None
    ru_country_code: int
    ru_country_name: str


def _extract_vpbx_account_id(payload: Any) -> tuple[int | None, int | None]:
    if not isinstance(payload, Mapping):
        return None, None
    total = payload.get("totalCount")
    total_int = _safe_int(total, 0) if total is not None else None
    rows = payload.get("data")
    account_id: int | None = None
    if isinstance(rows, list):
        for r in rows:
            if isinstance(r, Mapping) and r.get("accountId") is not None:
                cand = _safe_int(r.get("accountId"), 0)
                if cand > 0:
                    account_id = cand
                    break
        if total_int is None:
            total_int = len(rows)
    return account_id, total_int


class McnProvider:
    """NumberingProvider adapter for MCN Telecom (Shop showcase + VPBX composite-dids)."""

    id = MCN_PROVIDER_ID
    label = MCN_PROVIDER_LABEL

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        rate_limit_wait_cap: float = 65.0,
        shop_concurrency: int = _SHOP_PAGINATION_CONCURRENCY,
    ) -> None:
        self._transport = transport
        self._rate_limit_wait_cap = rate_limit_wait_cap
        self._shop_concurrency = max(1, int(shop_concurrency))

    def is_configured(self, raw_settings: Mapping[str, str]) -> tuple[bool, str]:
        enabled = _parse_bool(raw_settings.get("mcn_enabled"), default=True)
        if not enabled:
            return False, "Источник MCN Telecom отключён в настройках блока."
        token = _clean_bearer_token(raw_settings.get("mcn_api_token"))
        if not token:
            return False, "Не задан API-токен (Bearer) MCN Telecom в настройках блока «Нумерация»."
        return True, "OK"

    async def open_session(
        self,
        raw_settings: Mapping[str, str],
        on_progress: ProgressCallback,
    ) -> tuple[McnSession, str]:
        config = build_mcn_config(raw_settings)
        client = McnApiClient(
            config,
            transport=self._transport,
            rate_limit_wait_cap=self._rate_limit_wait_cap,
        )
        await client.start()
        try:
            await on_progress("30%", None, "Проверка API-токена в ВАТС MCN Telecom…")
            account_id: int | None = None
            vpbx_total: int | None = None

            try:
                settings_payload = await client.vpbx_get(
                    "/api/protected/vpbx/settings",
                    {"limit": 1, "offset": 0},
                )
                account_id, vpbx_total = _extract_vpbx_account_id(settings_payload)
            except McnApiError as exc:
                # Some accounts may not have a Virtual PBX instance (404), while still having DIDs.
                if exc.status_code == 404:
                    dids_probe = await client.vpbx_get(
                        "/api/protected/phone/composite-dids",
                        {
                            "limit": 1,
                            "offset": 0,
                            "type": "common",
                            "isShowAllConnectedContractPhones": "true",
                        },
                    )
                    account_id, _ = _extract_vpbx_account_id(dids_probe)
                    vpbx_total = 0
                else:
                    raise

            await on_progress("70%", None, "Определение кода России в витрине MCN Telecom…")
            countries_payload = await client.shop_get("/api/protected/showcase/countries")
            ru_code, ru_name = _resolve_ru_country_code(countries_payload)

            parts: list[str] = []
            if account_id is not None:
                parts.append(f"ЛС (accountId): {account_id}")
            if vpbx_total is not None:
                parts.append(f"ВАТС: {vpbx_total}")
            parts.append(f"страна витрины: {ru_name} (countryCode={ru_code})")

            return (
                McnSession(
                    client=client,
                    account_id=account_id,
                    vpbx_total=vpbx_total,
                    ru_country_code=ru_code,
                    ru_country_name=ru_name,
                ),
                "; ".join(parts),
            )
        except BaseException:
            await client.close()
            raise

    async def fetch_free_numbers(
        self,
        session: McnSession,
        on_progress: ProgressCallback,
    ) -> ProviderFetchResult:
        items_by_number: dict[str, RawNumberItem] = {}
        skipped_non_ru = 0
        positive_setup_count = 0

        def _parse_rows(rows: list[Mapping[str, Any]]) -> tuple[list[RawNumberItem], int, int]:
            parsed: list[RawNumberItem] = []
            page_skipped = 0
            page_pos_setup = 0
            for r in rows:
                item, has_pos_setup = _parse_showcase_item(r)
                if item is None:
                    page_skipped += 1
                    continue
                if has_pos_setup:
                    page_pos_setup += 1
                parsed.append(item)
            return parsed, page_skipped, page_pos_setup

        def _merge_parsed(parsed: list[RawNumberItem], page_skipped: int, page_pos_setup: int) -> int:
            nonlocal skipped_non_ru, positive_setup_count
            skipped_non_ru += page_skipped
            positive_setup_count += page_pos_setup
            before = len(items_by_number)
            for item in parsed:
                items_by_number[item.full_number] = item
            return len(items_by_number) - before

        # Step 1: Adaptive page size discovery on page 1
        chosen_limit = _SHOP_ADAPTIVE_LIMITS[-1]
        first_payload: Any = None
        for candidate_limit in _SHOP_ADAPTIVE_LIMITS:
            try:
                first_payload = await session.client.shop_get(
                    "/api/protected/showcase/numbers",
                    {
                        "countryCode": session.ru_country_code,
                        "limitPerPage": candidate_limit,
                        "pageNumber": 1,
                    },
                )
                chosen_limit = candidate_limit
                break
            except McnApiError as exc:
                if exc.status_code in (400, 422) and candidate_limit != _SHOP_ADAPTIVE_LIMITS[-1]:
                    logger.info(
                        "MCN showcase/numbers rejected limitPerPage=%d (HTTP %s); retrying smaller limit",
                        candidate_limit,
                        exc.status_code,
                    )
                    continue
                raise

        if not isinstance(first_payload, Mapping):
            raise McnApiError("Неожиданный формат ответа /api/protected/showcase/numbers.")

        raw_first = first_payload.get("numbers")
        first_rows = [r for r in raw_first if isinstance(r, Mapping)] if isinstance(raw_first, list) else []
        total_numbers = _safe_int(first_payload.get("totalNumbers"), 0)

        first_parsed, first_skipped, first_pos_setup = _parse_rows(first_rows)
        _merge_parsed(first_parsed, first_skipped, first_pos_setup)
        loaded_raw = len(first_rows)

        # If the server silently capped page 1 below requested limit while more items remain, align limitPerPage.
        eff_limit = chosen_limit
        if 0 < len(first_rows) < chosen_limit and total_numbers > len(first_rows):
            eff_limit = len(first_rows)

        total_pages = (
            min(_MAX_PAGES_SAFETY, max(1, math.ceil(total_numbers / max(1, eff_limit))))
            if total_numbers > 0
            else 0
        )

        if on_progress is not None:
            if total_numbers > 0:
                pct = min(
                    100 if loaded_raw >= total_numbers else 99,
                    int(round((loaded_raw / max(1, total_numbers)) * 100)),
                )
                await on_progress(
                    f"{pct}% (стр. 1/{total_pages})",
                    loaded_raw,
                    f"Свободные MCN Telecom: получено {loaded_raw} из {total_numbers} (по {eff_limit}/стр.)",
                )
            else:
                await on_progress(
                    "стр. 1",
                    loaded_raw,
                    f"Свободные MCN Telecom: получено {loaded_raw}",
                )

        # Step 2A: Known total_pages -> polite concurrent GET pagination preserving deterministic page order
        if first_rows and total_numbers > 0 and loaded_raw < total_numbers and total_pages > 1:
            pages_parsed: dict[int, tuple[list[RawNumberItem], int, int, int]] = {}
            completed_pages = 1
            sem = asyncio.Semaphore(self._shop_concurrency)

            async def _fetch_page(page_num: int) -> None:
                nonlocal loaded_raw, completed_pages
                async with sem:
                    payload = await session.client.shop_get(
                        "/api/protected/showcase/numbers",
                        {
                            "countryCode": session.ru_country_code,
                            "limitPerPage": eff_limit,
                            "pageNumber": page_num,
                        },
                    )
                if not isinstance(payload, Mapping):
                    raise McnApiError(
                        f"Неожиданный формат ответа /api/protected/showcase/numbers (стр. {page_num})."
                    )
                raw_data = payload.get("numbers")
                rows = [r for r in raw_data if isinstance(r, Mapping)] if isinstance(raw_data, list) else []
                parsed, page_skipped, page_pos_setup = _parse_rows(rows)
                pages_parsed[page_num] = (parsed, page_skipped, page_pos_setup, len(rows))
                loaded_raw += len(rows)
                completed_pages += 1

                if on_progress is not None:
                    pct = min(99, int(round((loaded_raw / max(1, total_numbers)) * 100)))
                    await on_progress(
                        f"{pct}% (стр. {completed_pages}/{total_pages})",
                        loaded_raw,
                        f"Свободные MCN Telecom: получено {loaded_raw} из {total_numbers} (по {eff_limit}/стр.)",
                    )

            tasks = [asyncio.create_task(_fetch_page(p)) for p in range(2, total_pages + 1)]
            try:
                await asyncio.gather(*tasks)
            except BaseException:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

            for p in range(2, total_pages + 1):
                parsed, page_skipped, page_pos_setup, _raw_cnt = pages_parsed.get(p, ([], 0, 0, 0))
                _merge_parsed(parsed, page_skipped, page_pos_setup)

            # Handle small upward drift in totalNumbers during sync if the final page was completely full
            last_raw_cnt = pages_parsed.get(total_pages, ([], 0, 0, 0))[3]
            if last_raw_cnt >= eff_limit:
                extra_page = total_pages + 1
                extra_fetched = 0
                stale_pages = 0
                while extra_page <= _MAX_PAGES_SAFETY and extra_fetched < _MAX_TAIL_DRIFT_PAGES:
                    payload = await session.client.shop_get(
                        "/api/protected/showcase/numbers",
                        {
                            "countryCode": session.ru_country_code,
                            "limitPerPage": eff_limit,
                            "pageNumber": extra_page,
                        },
                    )
                    if not isinstance(payload, Mapping):
                        raise McnApiError(
                            f"Неожиданный формат ответа /api/protected/showcase/numbers (стр. {extra_page})."
                        )
                    raw_data = payload.get("numbers")
                    rows = [r for r in raw_data if isinstance(r, Mapping)] if isinstance(raw_data, list) else []
                    if not rows:
                        break
                    parsed, page_skipped, page_pos_setup = _parse_rows(rows)
                    added = _merge_parsed(parsed, page_skipped, page_pos_setup)
                    loaded_raw += len(rows)
                    extra_fetched += 1
                    if added == 0:
                        stale_pages += 1
                        if stale_pages >= 2:
                            break
                    else:
                        stale_pages = 0
                    if len(rows) < eff_limit:
                        break
                    extra_page += 1

        # Step 2B: Unknown totalNumbers -> sequential GET pagination with silent-cap & stale-page guard
        elif first_rows and total_numbers <= 0 and (
            len(first_rows) >= eff_limit
            or (0 < len(first_rows) < eff_limit and len(first_rows) in _CANDIDATE_SILENT_CAPS)
        ):
            probe_silent_cap = 0 < len(first_rows) < eff_limit and len(first_rows) in _CANDIDATE_SILENT_CAPS
            page_num = 2
            stale_pages = 0
            while page_num <= _MAX_PAGES_SAFETY:
                payload = await session.client.shop_get(
                    "/api/protected/showcase/numbers",
                    {
                        "countryCode": session.ru_country_code,
                        "limitPerPage": eff_limit,
                        "pageNumber": page_num,
                    },
                )
                if not isinstance(payload, Mapping):
                    raise McnApiError(
                        f"Неожиданный формат ответа /api/protected/showcase/numbers (стр. {page_num})."
                    )
                raw_data = payload.get("numbers")
                rows = [r for r in raw_data if isinstance(r, Mapping)] if isinstance(raw_data, list) else []
                if not rows:
                    break
                if probe_silent_cap:
                    eff_limit = len(first_rows)
                    probe_silent_cap = False

                parsed, page_skipped, page_pos_setup = _parse_rows(rows)
                added = _merge_parsed(parsed, page_skipped, page_pos_setup)
                loaded_raw += len(rows)

                if added == 0:
                    stale_pages += 1
                    if stale_pages >= 2:
                        logger.warning(
                            "MCN showcase/numbers returned 2 consecutive pages with 0 new numbers (page=%d); stopping.",
                            page_num,
                        )
                        break
                else:
                    stale_pages = 0

                if on_progress is not None:
                    await on_progress(
                        f"стр. {page_num}",
                        loaded_raw,
                        f"Свободные MCN Telecom: получено {loaded_raw}",
                    )

                if len(rows) < eff_limit:
                    break
                page_num += 1

        items = list(items_by_number.values())
        with_purchase = sum(1 for i in items if i.purchase_price is not None)
        with_rent = sum(1 for i in items if i.monthly_fee is not None)
        total_note = f"{len(items)}/{total_numbers}" if total_numbers > 0 else f"{len(items)}"
        extra_parts = [
            f"всего уникальных: {len(items)}",
            f"с ценой покупки: {with_purchase}",
            f"с абонплатой: {with_rent}",
        ]
        if positive_setup_count > 0:
            extra_parts.append(f"с price_setup>0: {positive_setup_count}")
        if skipped_non_ru > 0:
            extra_parts.append(f"пропущено (не РФ): {skipped_non_ru}")

        details = (
            f"Метод: GET showcase/numbers (countryCode={session.ru_country_code}, "
            f"{eff_limit}/стр., {total_note}); " + ", ".join(extra_parts)
        )
        return ProviderFetchResult(items=items, details=details)

    async def fetch_purchased_numbers(
        self,
        session: McnSession,
        on_progress: ProgressCallback,
    ) -> ProviderFetchResult:
        items_by_number: dict[str, RawNumberItem] = {}
        status_counts: Counter[str] = Counter()
        skipped_counts: Counter[str] = Counter()

        def _collect(rows: list[Mapping[str, Any]]) -> int:
            before = len(items_by_number)
            for r in rows:
                keep, status_label = _is_active_composite_did(r)
                if not keep:
                    skipped_counts[status_label] += 1
                    continue
                item = _parse_composite_did(r)
                if item is None:
                    skipped_counts["empty_did"] += 1
                    continue
                status_counts[status_label] += 1
                items_by_number[item.full_number] = item
            return len(items_by_number) - before

        base_params: dict[str, Any] = {
            "type": "common",
            "isShowAllConnectedContractPhones": "true",
        }

        # Step 1: Adaptive limit discovery on offset=0
        chosen_limit = _VPBX_ADAPTIVE_LIMITS[-1]
        first_payload: Any = None
        for candidate_limit in _VPBX_ADAPTIVE_LIMITS:
            try:
                first_payload = await session.client.vpbx_get(
                    "/api/protected/phone/composite-dids",
                    {**base_params, "limit": candidate_limit, "offset": 0},
                )
                chosen_limit = candidate_limit
                break
            except McnApiError as exc:
                if exc.status_code in (400, 422) and candidate_limit != _VPBX_ADAPTIVE_LIMITS[-1]:
                    logger.info(
                        "MCN phone/composite-dids rejected limit=%d (HTTP %s); retrying smaller limit",
                        candidate_limit,
                        exc.status_code,
                    )
                    continue
                raise

        if not isinstance(first_payload, Mapping):
            raise McnApiError("Неожиданный формат ответа /api/protected/phone/composite-dids.")

        raw_first = first_payload.get("data")
        first_rows = [r for r in raw_first if isinstance(r, Mapping)] if isinstance(raw_first, list) else []
        total_count = _safe_int(first_payload.get("totalCount"), 0)
        resp_limit = _safe_int(first_payload.get("limit"), 0)
        eff_limit = resp_limit if 0 < resp_limit < chosen_limit else chosen_limit
        if 0 < len(first_rows) < eff_limit and total_count > len(first_rows):
            eff_limit = len(first_rows)

        _collect(first_rows)
        offset = len(first_rows)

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
                    f"Купленные MCN Telecom: получено {offset} из {total_count}",
                )
            else:
                await on_progress(
                    "стр. 1",
                    offset,
                    f"Купленные MCN Telecom: получено {offset}",
                )

        # Step 2: Offset pagination with silent-cap & stale-page guard
        page_num = 2
        stale_pages = 0
        probe_silent_cap = (
            total_count <= 0
            and 0 < len(first_rows) < eff_limit
            and len(first_rows) in _CANDIDATE_SILENT_CAPS
        )
        while (
            first_rows
            and page_num <= _MAX_PAGES_SAFETY
            and (
                (total_count > 0 and offset < total_count)
                or (total_count <= 0 and (len(first_rows) >= eff_limit or probe_silent_cap))
            )
        ):
            payload = await session.client.vpbx_get(
                "/api/protected/phone/composite-dids",
                {**base_params, "limit": eff_limit, "offset": offset},
            )
            if not isinstance(payload, Mapping):
                raise McnApiError(
                    f"Неожиданный формат ответа /api/protected/phone/composite-dids (стр. {page_num})."
                )
            raw_data = payload.get("data")
            rows = [r for r in raw_data if isinstance(r, Mapping)] if isinstance(raw_data, list) else []
            if not rows:
                break
            if probe_silent_cap:
                eff_limit = len(first_rows)
                probe_silent_cap = False

            added = _collect(rows)
            offset += len(rows)

            if total_count <= 0:
                if added == 0:
                    stale_pages += 1
                    if stale_pages >= 2:
                        logger.warning(
                            "MCN phone/composite-dids returned 2 consecutive pages with 0 new numbers (page=%d); stopping.",
                            page_num,
                        )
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
                        f"Купленные MCN Telecom: получено {offset} из {total_count}",
                    )
                else:
                    await on_progress(
                        f"стр. {page_num}",
                        offset,
                        f"Купленные MCN Telecom: получено {offset}",
                    )

            if total_count > 0 and offset >= total_count:
                break
            if len(rows) < eff_limit and total_count <= 0:
                break
            page_num += 1

        items = list(items_by_number.values())
        status_parts = [f"{k}={v}" for k, v in status_counts.most_common(6)]
        if skipped_counts:
            skipped_str = ", ".join(f"{k}={v}" for k, v in skipped_counts.most_common(4))
            status_parts.append(f"пропущено: {skipped_str}")
        status_summary = ", ".join(status_parts) if status_parts else "нет записей"

        details = (
            f"Метод: GET phone/composite-dids; статусы: {status_summary}; "
            f"всего активных: {len(items)} (API MCN не отдаёт цены для купленных номеров)"
        )
        return ProviderFetchResult(items=items, details=details)

    async def close_session(self, session: McnSession) -> None:
        await session.client.close()


async def check_mcn_connection(
    raw_settings: dict[str, str],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ConnectionTestResult:
    """Strictly read-only auth & API capability probe for MCN Telecom settings modal."""
    try:
        config = build_mcn_config(raw_settings)
    except McnConfigError as exc:
        return ConnectionTestResult(ok=False, message=str(exc))

    try:
        async with McnApiClient(
            config,
            timeout=20.0,
            transport=transport,
            rate_limit_wait_cap=0.0,
        ) as client:
            account_id: int | None = None
            vpbx_total: int | None = None
            vpbx_settings_ok = False

            try:
                vpbx_payload = await client.vpbx_get(
                    "/api/protected/vpbx/settings",
                    {"limit": 1, "offset": 0},
                )
                account_id, vpbx_total = _extract_vpbx_account_id(vpbx_payload)
                vpbx_settings_ok = True
            except McnApiError as exc:
                if exc.status_code != 404:
                    raise

            purchased_total: int | str = "недоступно"
            purchased_ok = False
            try:
                dids_payload = await client.vpbx_get(
                    "/api/protected/phone/composite-dids",
                    {
                        "limit": 1,
                        "offset": 0,
                        "type": "common",
                        "isShowAllConnectedContractPhones": "true",
                    },
                )
                dids_account_id, dids_total = _extract_vpbx_account_id(dids_payload)
                if account_id is None and dids_account_id is not None:
                    account_id = dids_account_id
                purchased_total = dids_total if dids_total is not None else 0
                purchased_ok = True
            except McnApiError as exc:
                if not vpbx_settings_ok:
                    raise
                purchased_total = f"ошибка (HTTP {exc.status_code or '?'})"

            ru_code: int | None = None
            free_total: int | str = "недоступно"
            free_ok = False
            try:
                countries_payload = await client.shop_get("/api/protected/showcase/countries")
                ru_code, _ = _resolve_ru_country_code(countries_payload)
                numbers_payload = await client.shop_get(
                    "/api/protected/showcase/numbers",
                    {
                        "countryCode": ru_code,
                        "limitPerPage": 1,
                        "pageNumber": 1,
                    },
                )
                if isinstance(numbers_payload, Mapping):
                    free_total = _safe_int(
                        numbers_payload.get("totalNumbers"),
                        len(numbers_payload.get("numbers") or []),
                    )
                    free_ok = True
            except McnApiError as exc:
                free_total = f"ошибка (HTTP {exc.status_code or '?'})"

            acct_parts: list[str] = []
            if account_id is not None:
                acct_parts.append(f"ЛС (accountId): {account_id}")
            if vpbx_total is not None:
                acct_parts.append(f"ВАТС: {vpbx_total}")
            acct_text = f" {'; '.join(acct_parts)}." if acct_parts else ""

            if not free_ok and not purchased_ok:
                return ConnectionTestResult(
                    ok=False,
                    message=(
                        f"Авторизация в MCN Telecom выполнена, но оба метода нумерации недоступны.{acct_text} "
                        f"Свободных номеров (РФ): {free_total}; подключённых: {purchased_total}."
                    ),
                    details={
                        "account_id": account_id,
                        "vpbx_total": vpbx_total,
                        "ru_country_code": ru_code,
                        "free_total": free_total,
                        "purchased_total": purchased_total,
                    },
                )

            return ConnectionTestResult(
                ok=True,
                message=(
                    f"Подключение к MCN Telecom API успешно.{acct_text} "
                    f"Свободных номеров (РФ): {free_total}; подключённых (всего в договоре): {purchased_total}."
                ),
                details={
                    "account_id": account_id,
                    "vpbx_total": vpbx_total,
                    "ru_country_code": ru_code,
                    "free_total": free_total,
                    "purchased_total": purchased_total,
                },
            )
    except (McnConfigError, McnApiError) as exc:
        return ConnectionTestResult(ok=False, message=str(exc))
    except Exception as exc:  # noqa: BLE001
        safe_exc = redact_secrets(str(exc), config.api_token)
        logger.error("Unexpected error during MCN Telecom connection check: %s", safe_exc)
        return ConnectionTestResult(
            ok=False,
            message=f"Неожиданная ошибка при проверке MCN Telecom API: {safe_exc}",
        )
