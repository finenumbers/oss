from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Awaitable, Callable, Mapping, Protocol, TypeVar
from urllib.parse import SplitResult, quote, quote_plus, urlsplit

import httpx

_NON_DIGITS_RE = re.compile(r"\D+")
_WHITESPACE_RE = re.compile(r"\s+")
_PRICE_TOKEN_RE = re.compile(r"^([+-]?(?:\d+(?:[.,]\d+)*|[.,]\d+))(?:([eE][+-]?\d+))?")
_KEY_QUERY_PARAM_RE = re.compile(
    r"(?i)([?&](?:key|api_key|token|access_token|password)=)[^&\s'\"<>]+"
)
_DECIMAL_QUANT = Decimal("0.01")
_RU_10_DIGIT_PREFIXES = ("3", "4", "8", "9")
_DEFAULT_CONNECT_TIMEOUT = 15.0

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

_T = TypeVar("_T")

ProgressCallback = Callable[[str, int | None, str | None], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class RawNumberItem:
    """Provider-agnostic phone number record before enrichment against Tariffs/Masks/Mintsifry."""

    full_number: str
    purchase_price: Decimal | None = None
    monthly_fee: Decimal | None = None


@dataclass(frozen=True, slots=True)
class ProviderFetchResult:
    """Result returned by a numbering provider for a free or purchased batch."""

    items: list[RawNumberItem]
    details: str


class NumberingProvider(Protocol):
    """Common adapter interface implemented by every external numbering API source."""

    id: str
    label: str

    def is_configured(self, raw_settings: Mapping[str, str]) -> tuple[bool, str]:
        """Return `(ready, reason)` indicating whether the source is enabled and has credentials."""
        ...

    async def open_session(
        self,
        raw_settings: Mapping[str, str],
        on_progress: ProgressCallback,
    ) -> tuple[Any, str]:
        """Authenticate and load reference data (projects/tariffs). Returns `(session, details)`."""
        ...

    async def fetch_free_numbers(
        self,
        session: Any,
        on_progress: ProgressCallback,
    ) -> ProviderFetchResult:
        """Fetch all available-to-purchase numbers with purchase and recurring prices."""
        ...

    async def fetch_purchased_numbers(
        self,
        session: Any,
        on_progress: ProgressCallback,
    ) -> ProviderFetchResult:
        """Fetch all purchased/routed numbers with purchase and recurring prices."""
        ...

    async def close_session(self, session: Any) -> None:
        """Release underlying HTTP client resources."""
        ...


def first_non_none(*values: _T | None) -> _T | None:
    """Return the first argument that is not None (preserves falsy values like Decimal('0.00'))."""
    for val in values:
        if val is not None:
            return val
    return None


def make_request_timeout(
    timeout: float | None,
    *,
    connect: float = _DEFAULT_CONNECT_TIMEOUT,
) -> httpx.Timeout | httpx._client.UseClientDefault:
    """Build per-request httpx timeout without clobbering the client's connect timeout."""
    if timeout is None:
        return httpx.USE_CLIENT_DEFAULT
    return httpx.Timeout(timeout, connect=min(connect, float(timeout)))


def redact_secrets(text: str, *secrets: str) -> str:
    """Mask sensitive query params and raw/URL-encoded occurrences of provided secrets."""
    cleaned = _KEY_QUERY_PARAM_RE.sub(r"\1***", text)
    for secret in secrets:
        if not secret:
            continue
        variants = {secret, quote(secret, safe=""), quote_plus(secret)}
        for variant in sorted((v for v in variants if v), key=len, reverse=True):
            cleaned = cleaned.replace(variant, "***")
    return cleaned


def _is_allowed_public_ip_obj(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_allowed_public_ip_obj(ip.ipv4_mapped)
        if ip.sixtofour is not None and not _is_allowed_public_ip_obj(ip.sixtofour):
            return False
        if ip.teredo is not None:
            server_ip, client_ip = ip.teredo
            if not _is_allowed_public_ip_obj(server_ip) or not _is_allowed_public_ip_obj(client_ip):
                return False
        if ip in _NAT64_NETWORK_V6 or ip in _SITE_LOCAL_NETWORK_V6:
            return False
    else:
        if ip in _ZERO_NETWORK_V4 or ip in _CGNAT_NETWORK_V4:
            return False

    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
    ):
        return False
    return bool(ip.is_global)


def assert_allowed_public_ip(
    ip_str: str | ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    host_label: str | None = None,
    label: str = "API",
    error_cls: type[Exception] = ValueError,
) -> None:
    """Ensure IP address is strictly global/public (blocks RFC1918, loopback, link-local, 6to4, Teredo, etc.)."""
    if isinstance(ip_str, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address = ip_str
        shown_label = host_label or str(ip_obj)
    else:
        raw = str(ip_str).strip().split("%", 1)[0]
        shown_label = host_label or raw
        try:
            ip_obj = ipaddress.ip_address(raw)
        except ValueError as exc:
            raise error_cls(f"Некорректный IP-адрес {label} ({shown_label}).") from exc

    if not _is_allowed_public_ip_obj(ip_obj):
        raise error_cls(
            f"Адрес {label} ({shown_label}) указывает на запрещённый сетевой диапазон "
            "(приватный / loopback / link-local / metadata / служебный адрес)."
        )


def validate_https_public_url(
    raw_url: str | None,
    *,
    default_url: str,
    label: str,
    credentials_hint: str | None = None,
    forbid_query_key: bool = False,
    error_cls: type[Exception] = ValueError,
) -> tuple[SplitResult, str]:
    """Validate and parse an external provider API URL: strictly HTTPS and public non-SSRF host."""
    cleaned = (raw_url or "").strip() or default_url
    if "://" not in cleaned:
        cleaned = f"https://{cleaned}"

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme == "http":
        raise error_cls(
            f"Недопустимый протокол URL {label}: требуется защищённый HTTPS (http:// запрещён)."
        )
    if scheme != "https" or not parsed.hostname:
        raise error_cls(
            f"Некорректный URL {label}: ожидается HTTPS-адрес вида {default_url}"
        )
    if parsed.username or parsed.password:
        raise error_cls(
            credentials_hint
            or f"Укажите учётные данные {label} в отдельном поле настроек, а не внутри URL."
        )
    if forbid_query_key and parsed.query and "key=" in parsed.query.lower():
        raise error_cls(
            f"Не передавайте параметр key= внутри URL {label} — укажите его в поле «API-ключ»."
        )

    try:
        port = parsed.port
    except ValueError as exc:
        raise error_cls(f"Некорректный порт в URL {label}.") from exc

    host_lower = parsed.hostname.lower().rstrip(".")
    if (
        not host_lower
        or host_lower in _FORBIDDEN_SSRF_HOSTNAMES
        or host_lower.endswith(".localhost")
    ):
        raise error_cls(
            f"Недопустимый хост {label} ({parsed.hostname}): локальные и служебные адреса запрещены."
        )
    try:
        ip_obj = ipaddress.ip_address(host_lower)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        assert_allowed_public_ip(
            ip_obj,
            host_label=parsed.hostname,
            label=label,
            error_cls=error_cls,
        )

    netloc = parsed.hostname
    if ":" in netloc and not netloc.startswith("["):
        netloc = f"[{netloc}]"
    if port is not None:
        netloc = f"{netloc}:{port}"

    return parsed, netloc


async def validate_resolved_host_ssrf(
    host: str,
    port: int = 443,
    *,
    label: str,
    error_cls: type[Exception] = ValueError,
) -> None:
    """Resolve `host` via DNS (fail-closed) and verify every returned IP is strictly global/public."""
    clean_host = (host or "").strip()
    if not clean_host:
        raise error_cls(f"Не указан хост {label}.")

    host_lower = clean_host.lower().rstrip(".")
    if (
        not host_lower
        or host_lower in _FORBIDDEN_SSRF_HOSTNAMES
        or host_lower.endswith(".localhost")
    ):
        raise error_cls(
            f"Недопустимый хост {label} ({clean_host}): локальные и служебные адреса запрещены."
        )

    try:
        ip_obj = ipaddress.ip_address(host_lower)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        assert_allowed_public_ip(ip_obj, host_label=clean_host, label=label, error_cls=error_cls)
        return

    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(clean_host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise error_cls(
            f"Не удалось разрешить DNS-имя {label} ({clean_host}): {exc}"
        ) from None

    checked_any = False
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(raw_ip)
        except ValueError:
            continue
        checked_any = True
        assert_allowed_public_ip(
            resolved_ip,
            host_label=f"{clean_host} -> {raw_ip}",
            label=label,
            error_cls=error_cls,
        )

    if not checked_any:
        raise error_cls(
            f"DNS не вернул допустимых IP-адресов для {label} ({clean_host})."
        )


async def validate_url_ssrf(
    url: str,
    *,
    label: str,
    error_cls: type[Exception] = ValueError,
) -> None:
    """Convenience wrapper extracting host and port from a validated HTTPS URL for DNS SSRF checks."""
    parsed = urlsplit(url)
    host = parsed.hostname
    if not host:
        raise error_cls(f"Не указан хост {label}.")
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    await validate_resolved_host_ssrf(host, port, label=label, error_cls=error_cls)


def normalize_ru_phone(raw_code: Any = None, raw_number: Any = None) -> str | None:
    """Normalize provider code+number or full number into canonical 11-digit `7XXXXXXXXXX` when Russian."""
    raw_code_str = str(raw_code or "").strip()
    raw_num_str = str(raw_number or "").strip()

    has_plus_code = raw_code_str.startswith("+")
    has_plus_num = raw_num_str.startswith("+")

    code_digits = _NON_DIGITS_RE.sub("", raw_code_str)
    num_digits = _NON_DIGITS_RE.sub("", raw_num_str)

    if code_digits and num_digits:
        if has_plus_num:
            if not num_digits.startswith("7"):
                return num_digits
            combined = num_digits
        elif has_plus_code and not code_digits.startswith("7"):
            if num_digits.startswith(code_digits):
                return num_digits
            return f"{code_digits}{num_digits}"
        elif len(num_digits) == 11 and num_digits[0] in ("7", "8"):
            combined = num_digits
        elif len(num_digits) == 10 and (
            num_digits.startswith(code_digits)
            or (
                len(code_digits) >= 4
                and code_digits[0] in ("7", "8")
                and num_digits.startswith(code_digits[1:])
            )
        ):
            combined = num_digits
        else:
            combined = f"{code_digits}{num_digits}"
    else:
        combined = num_digits or code_digits
        explicit_plus = has_plus_num if num_digits else has_plus_code
        if combined and explicit_plus and not combined.startswith("7"):
            return combined

    if not combined:
        return None
    if len(combined) == 10 and combined[0] in _RU_10_DIGIT_PREFIXES:
        return f"7{combined}"
    if len(combined) == 11 and combined.startswith("8"):
        return f"7{combined[1:]}"
    if len(combined) == 11 and combined.startswith("7"):
        return combined
    return combined


def to_decimal_price(value: Any) -> Decimal | None:
    """Parse non-negative numeric or string price into Decimal quantized to 0.01, returning None if invalid."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        if not value.is_finite() or value < 0:
            return None
        q = value.quantize(_DECIMAL_QUANT, rounding=ROUND_HALF_UP)
        return Decimal("0.00") if q == 0 else q
    if isinstance(value, (int, float)):
        try:
            dec = Decimal(str(value))
            if not dec.is_finite() or dec < 0:
                return None
            q = dec.quantize(_DECIMAL_QUANT, rounding=ROUND_HALF_UP)
            return Decimal("0.00") if q == 0 else q
        except InvalidOperation:
            return None

    text = str(value).strip()
    if not text:
        return None
    cleaned = _WHITESPACE_RE.sub("", text)
    m = _PRICE_TOKEN_RE.match(cleaned)
    if not m:
        return None

    num_part = m.group(1)
    exp_part = m.group(2) or ""

    has_comma = "," in num_part
    has_dot = "." in num_part
    if has_comma and has_dot:
        if num_part.rfind(",") < num_part.rfind("."):
            num_part = num_part.replace(",", "")
        else:
            num_part = num_part.replace(".", "").replace(",", ".")
    elif has_comma:
        if num_part.count(",") > 1:
            num_part = num_part.replace(",", "")
        else:
            num_part = num_part.replace(",", ".")
    elif has_dot and num_part.count(".") > 1:
        num_part = num_part.replace(".", "")

    try:
        dec = Decimal(f"{num_part}{exp_part}")
        if not dec.is_finite() or dec < 0:
            return None
        q = dec.quantize(_DECIMAL_QUANT, rounding=ROUND_HALF_UP)
        return Decimal("0.00") if q == 0 else q
    except InvalidOperation:
        return None
