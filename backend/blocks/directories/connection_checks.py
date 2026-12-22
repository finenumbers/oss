from __future__ import annotations

import os
import ssl
from typing import Mapping

import httpx

from app.core.block_contract import ConnectionTestResult
from blocks.directories.grchc_collector import GEOIP_BASE_URL, GEOIP_USER_AGENT

DADATA_STATUS_URL = "https://suggestions.dadata.ru/suggestions/api/4_1/rs/status/address"
DADATA_BALANCE_URL = "https://dadata.ru/api/v2/profile/balance"


def _is_valid_ascii_header_token(value: str) -> bool:
    if not value:
        return False
    return all(33 <= ord(ch) <= 126 for ch in value)


def _is_ssl_error(exc: BaseException) -> bool:
    cur: BaseException | None = exc
    while cur is not None:
        if isinstance(cur, ssl.SSLError):
            return True
        if "CERTIFICATE_VERIFY_FAILED" in str(cur) or "SSL" in type(cur).__name__.upper():
            return True
        cur = cur.__cause__ or cur.__context__
    return False


async def check_geoip_noc_connection(
    effective: Mapping[str, str],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ConnectionTestResult:
    """Strictly read-only auth & connectivity check against geoip.noc.gov.ru (no ZIP download)."""
    login = (effective.get("geoip_noc_login") or "").strip()
    password = effective.get("geoip_noc_password") or ""
    if not login or not password:
        return ConnectionTestResult(
            ok=False,
            message="Укажите логин и пароль от личного кабинета geoip.noc.gov.ru.",
        )

    proxy = os.getenv("OSS_GEOIP_PROXY_URL", "").strip() or None
    headers = {
        "User-Agent": GEOIP_USER_AGENT,
        "Accept": "application/json, */*",
    }
    timeout = httpx.Timeout(connect=10.0, read=15.0, write=10.0, pool=10.0)

    try:
        async with httpx.AsyncClient(
            proxy=proxy,
            headers=headers,
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
        ) as client:
            login_resp = await client.post(
                f"{GEOIP_BASE_URL}/api/auth/login",
                json={"login": login, "password": password},
            )
            if 300 <= login_resp.status_code < 400:
                return ConnectionTestResult(
                    ok=False,
                    message=f"Сервер geoip.noc.gov.ru вернул неожиданный редирект (HTTP {login_resp.status_code}).",
                )
            if login_resp.status_code in (401, 403):
                return ConnectionTestResult(
                    ok=False,
                    message=f"Ошибка авторизации на geoip.noc.gov.ru: неверный логин или пароль (HTTP {login_resp.status_code}).",
                )
            if login_resp.status_code != 200:
                return ConnectionTestResult(
                    ok=False,
                    message=f"Сервер geoip.noc.gov.ru отклонил вход (HTTP {login_resp.status_code}).",
                )

            try:
                files_resp = await client.get(f"{GEOIP_BASE_URL}/api/files")
                if 300 <= files_resp.status_code < 400:
                    return ConnectionTestResult(
                        ok=False,
                        message=f"Сервер geoip.noc.gov.ru вернул неожиданный редирект при запросе /api/files (HTTP {files_resp.status_code}).",
                    )
                if files_resp.status_code != 200:
                    return ConnectionTestResult(
                        ok=False,
                        message=f"Вход выполнен, но не удалось получить список файлов (HTTP {files_resp.status_code}).",
                    )

                try:
                    meta = files_resp.json()
                except ValueError:
                    return ConnectionTestResult(
                        ok=False,
                        message="Сервер geoip.noc.gov.ru вернул некорректный ответ (не JSON) вместо списка файлов.",
                    )

                if not isinstance(meta, dict) or not isinstance(meta.get("city"), dict) or not isinstance(meta.get("asn"), dict):
                    return ConnectionTestResult(
                        ok=False,
                        message="Ответ geoip.noc.gov.ru не содержит ожидаемых разделов city/asn.",
                    )

                details: dict[str, str] = {}
                release_hint = ""
                city_date = str((meta["city"].get("csv") or {}).get("filedate") or "").strip()
                asn_date = str((meta["asn"].get("csv") or {}).get("filedate") or "").strip()
                if city_date:
                    details["city_filedate"] = city_date
                if asn_date:
                    details["asn_filedate"] = asn_date
                if city_date or asn_date:
                    release_hint = f" (актуальная выгрузка: {city_date or asn_date})"

                return ConnectionTestResult(
                    ok=True,
                    message=f"Подключение и авторизация на geoip.noc.gov.ru успешны{release_hint}.",
                    details=details,
                )
            finally:
                try:
                    await client.post(f"{GEOIP_BASE_URL}/api/auth/logout")
                except Exception:  # noqa: BLE001
                    pass
    except httpx.TimeoutException:
        return ConnectionTestResult(
            ok=False,
            message="Таймаут подключения к geoip.noc.gov.ru.",
        )
    except httpx.RequestError as exc:
        if _is_ssl_error(exc):
            return ConnectionTestResult(
                ok=False,
                message="Ошибка проверки TLS/SSL-сертификата при подключении к geoip.noc.gov.ru.",
            )
        return ConnectionTestResult(
            ok=False,
            message=f"Не удалось подключиться к geoip.noc.gov.ru ({type(exc).__name__}).",
        )


async def check_dadata_api_connection(
    effective: Mapping[str, str],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ConnectionTestResult:
    """Strictly read-only connectivity & key check against DaData API (zero quota/balance spent)."""
    api_key = (effective.get("dadata_api_key") or "").strip()
    secret_key = (effective.get("dadata_secret_key") or "").strip()
    if not api_key:
        return ConnectionTestResult(
            ok=False,
            message="Укажите API-ключ (Token) из личного кабинета DaData.",
        )
    if not _is_valid_ascii_header_token(api_key):
        return ConnectionTestResult(
            ok=False,
            message="API-ключ (Token) DaData содержит недопустимые символы (допускаются только ASCII-символы без пробелов).",
        )
    if secret_key and not _is_valid_ascii_header_token(secret_key):
        return ConnectionTestResult(
            ok=False,
            message="Секретный ключ (X-Secret) DaData содержит недопустимые символы (допускаются только ASCII-символы без пробелов).",
        )

    timeout = httpx.Timeout(connect=10.0, read=15.0, write=10.0, pool=10.0)
    token_headers = {
        "Accept": "application/json",
        "Authorization": f"Token {api_key}",
        "User-Agent": "Finenumbers-OSS/0.1 (DaData-ReadOnlyCheck)",
    }

    try:
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
        ) as client:
            status_resp = await client.get(DADATA_STATUS_URL, headers=token_headers)
            if 300 <= status_resp.status_code < 400:
                return ConnectionTestResult(
                    ok=False,
                    message=f"DaData API вернул неожиданный редирект (HTTP {status_resp.status_code}).",
                )
            if status_resp.status_code == 401:
                return ConnectionTestResult(
                    ok=False,
                    message="API-ключ (Token) отклонён DaData (HTTP 401 — неверный формат или ключ).",
                )
            if status_resp.status_code == 403:
                return ConnectionTestResult(
                    ok=False,
                    message="Доступ к DaData API запрещён (HTTP 403 — неверный ключ, не подтверждена почта или ограничение по IP/тарифу).",
                )
            if status_resp.status_code != 200:
                return ConnectionTestResult(
                    ok=False,
                    message=f"DaData API вернул неожиданный статус HTTP {status_resp.status_code}.",
                )

            try:
                status_body = status_resp.json()
            except ValueError:
                return ConnectionTestResult(
                    ok=False,
                    message="DaData API вернул некорректный ответ (не JSON) при проверке API-ключа.",
                )
            if not isinstance(status_body, dict) or not status_body.get("state"):
                return ConnectionTestResult(
                    ok=False,
                    message="Ответ DaData API не содержит ожидаемого поля state.",
                )

            details: dict[str, str | float | bool] = {
                "token_ok": True,
                "state": str(status_body["state"]),
            }

            if not secret_key:
                return ConnectionTestResult(
                    ok=True,
                    message="Подключение к DaData API успешно, API-ключ (Token) действителен.",
                    details=details,
                )

            # When X-Secret is also provided, verify both keys via free read-only balance endpoint.
            balance_headers = {**token_headers, "X-Secret": secret_key}
            balance_resp = await client.get(DADATA_BALANCE_URL, headers=balance_headers)
            if 300 <= balance_resp.status_code < 400:
                return ConnectionTestResult(
                    ok=False,
                    message=f"DaData API вернул неожиданный редирект при проверке X-Secret (HTTP {balance_resp.status_code}).",
                    details=details,
                )
            if balance_resp.status_code in (401, 403):
                return ConnectionTestResult(
                    ok=False,
                    message=(
                        f"API-ключ (Token) действителен, но секретный ключ (X-Secret) отклонён DaData "
                        f"(HTTP {balance_resp.status_code})."
                    ),
                    details=details,
                )
            if balance_resp.status_code != 200:
                return ConnectionTestResult(
                    ok=False,
                    message=(
                        f"API-ключ (Token) действителен, но проверка X-Secret завершилась ошибкой "
                        f"(HTTP {balance_resp.status_code})."
                    ),
                    details=details,
                )

            try:
                bal_body = balance_resp.json()
            except ValueError:
                return ConnectionTestResult(
                    ok=False,
                    message="DaData API вернул некорректный ответ (не JSON) при проверке X-Secret.",
                    details=details,
                )
            if not isinstance(bal_body, dict) or bal_body.get("balance") is None:
                return ConnectionTestResult(
                    ok=False,
                    message="Ответ DaData API не содержит ожидаемого поля balance.",
                    details=details,
                )

            try:
                bal_val = float(bal_body["balance"])
            except (TypeError, ValueError):
                return ConnectionTestResult(
                    ok=False,
                    message="DaData API вернул некорректное значение баланса.",
                    details=details,
                )

            details["secret_ok"] = True
            details["balance"] = bal_val
            balance_hint = f" (баланс: {bal_val:.2f} ₽)"

            return ConnectionTestResult(
                ok=True,
                message=f"Подключение к DaData API успешно, API-ключ и секретный ключ действительны{balance_hint}.",
                details=details,
            )
    except httpx.TimeoutException:
        return ConnectionTestResult(
            ok=False,
            message="Таймаут подключения к DaData API.",
        )
    except httpx.RequestError as exc:
        if _is_ssl_error(exc):
            return ConnectionTestResult(
                ok=False,
                message="Ошибка проверки TLS/SSL-сертификата при подключении к DaData API.",
            )
        return ConnectionTestResult(
            ok=False,
            message=f"Не удалось подключиться к DaData API ({type(exc).__name__}).",
        )
