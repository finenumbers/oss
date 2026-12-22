from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import logging
import secrets
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary

import asyncpg
from fastapi import HTTPException, Request, Response
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import settings

logger = logging.getLogger("oss.auth")

SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
MAX_PASSWORD_LENGTH = 256
MIN_USERNAME_LENGTH = 2
MAX_USERNAME_LENGTH = 64
MAX_IP_ADDRESS_LENGTH = 64
MAX_FORWARDED_HOPS = 32
DEFAULT_RATE_LIMIT_MAX_KEYS = 10_000
DEFAULT_RATE_LIMIT_SWEEP_INTERVAL_SECONDS = 60.0
UNSAFE_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# Dummy hash used on missing-user login attempts to equalize response timing.
_DUMMY_SCRYPT_SALT = b"finenumbers_oss_dummy_salt_01"
_DUMMY_PASSWORD_HASH: str | None = None
_SCRYPT_SEMAPHORES: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()


def _get_scrypt_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _SCRYPT_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(max(1, int(settings.oss_scrypt_max_concurrency)))
        _SCRYPT_SEMAPHORES[loop] = sem
    return sem


class AuthValidationError(ValueError):
    """Raised when username or password fails validation rules."""


class AuthSetupAlreadyCompletedError(RuntimeError):
    """Raised when initial single-user setup is attempted after a user already exists."""


class AuthInvalidCredentialsError(RuntimeError):
    """Raised when login credentials or current password are incorrect."""


@dataclass(frozen=True, slots=True)
class Actor:
    """Authenticated user identity attached to API requests."""

    subject: str
    roles: tuple[str, ...] = ("admin",)
    session_token_hash: str | None = None


class LoginRateLimiter:
    """In-memory per-IP sliding-window rate limiter with bounded memory."""

    def __init__(
        self,
        *,
        max_attempts: int = 10,
        window_seconds: float = 300.0,
        max_keys: int = DEFAULT_RATE_LIMIT_MAX_KEYS,
        sweep_interval_seconds: float = DEFAULT_RATE_LIMIT_SWEEP_INTERVAL_SECONDS,
    ) -> None:
        self.max_attempts = max(1, int(max_attempts))
        self.window_seconds = float(window_seconds)
        self.max_keys = max(1, int(max_keys))
        self.sweep_interval_seconds = max(0.0, float(sweep_interval_seconds))
        self._failures: dict[str, deque[float]] = {}
        self._last_sweep: float = time.monotonic()

    def _prune(self, key: str, now: float) -> deque[float] | None:
        bucket = self._failures.get(key)
        if bucket is None:
            return None
        cutoff = now - self.window_seconds
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if not bucket:
            self._failures.pop(key, None)
            return None
        return bucket

    def _sweep_expired(self, now: float, *, force: bool = False) -> None:
        if not force and (now - self._last_sweep) < self.sweep_interval_seconds:
            return
        self._last_sweep = now
        cutoff = now - self.window_seconds
        expired_keys: list[str] = []
        for k, bucket in self._failures.items():
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            if not bucket:
                expired_keys.append(k)
        for k in expired_keys:
            self._failures.pop(k, None)

    def _evict_if_full(self, now: float) -> None:
        if len(self._failures) < self.max_keys:
            return
        self._sweep_expired(now, force=True)
        while len(self._failures) >= self.max_keys:
            # Prefer evicting oldest non-locked key so an attacker cannot flush locked IPs.
            victim: str | None = None
            for k, bucket in self._failures.items():
                if len(bucket) < self.max_attempts:
                    victim = k
                    break
            if victim is None:
                victim = next(iter(self._failures))
            self._failures.pop(victim, None)

    def check(self, key: str) -> int | None:
        """Return Retry-After seconds if rate-limited, else None."""
        now = time.monotonic()
        self._sweep_expired(now)
        bucket = self._prune(key, now)
        if bucket is not None and len(bucket) >= self.max_attempts:
            retry_after = max(1, int(self.window_seconds - (now - bucket[0])) + 1)
            return retry_after
        return None

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        self._sweep_expired(now)
        bucket = self._prune(key, now)
        if bucket is None:
            self._evict_if_full(now)
            bucket = deque(maxlen=self.max_attempts)
            self._failures[key] = bucket
        else:
            # Refresh LRU order for active keys.
            del self._failures[key]
            self._failures[key] = bucket
        bucket.append(now)

    def reset(self, key: str) -> None:
        self._failures.pop(key, None)


@lru_cache(maxsize=16)
def _parse_trusted_proxy_networks(
    raw: str,
) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for item in raw.split(","):
        token = item.strip()
        if not token:
            continue
        try:
            networks.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            logger.warning("Ignoring invalid CIDR in OSS_TRUSTED_PROXIES: %r", token)
    return tuple(networks)


def _normalize_ip_address(
    raw: str | None,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not raw:
        return None
    candidate = raw.strip()
    if not candidate or len(candidate) > MAX_IP_ADDRESS_LENGTH:
        return None
    try:
        ip = ipaddress.ip_address(candidate)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _get_forwarded_values(request: Request, header_name: str) -> list[str]:
    """Read all RFC 9110 header instances and split comma-separated token lists."""
    values: list[str] = []
    for raw in request.headers.getlist(header_name):
        for part in raw.split(","):
            token = part.strip()
            if token:
                values.append(token)
    return values


def is_trusted_proxy(host: str | None) -> bool:
    ip = _normalize_ip_address(host)
    if ip is None:
        return False
    networks = _parse_trusted_proxy_networks(settings.oss_trusted_proxies or "")
    return any(ip in net for net in networks)


def extract_client_ip(request: Request) -> str:
    peer_raw = request.client.host if (request.client and request.client.host) else None
    peer_ip = _normalize_ip_address(peer_raw)
    peer_str = (
        str(peer_ip)
        if peer_ip is not None
        else ((peer_raw or "").strip()[:MAX_IP_ADDRESS_LENGTH] or "unknown")
    )

    if not is_trusted_proxy(peer_raw):
        return peer_str

    hops = _get_forwarded_values(request, "X-Forwarded-For")
    if hops:
        if len(hops) > MAX_FORWARDED_HOPS:
            hops = hops[-MAX_FORWARDED_HOPS:]
        last_valid_trusted: str | None = None
        for hop in reversed(hops):
            hop_ip = _normalize_ip_address(hop)
            if hop_ip is None:
                # Stop trusting anything left of a malformed hop.
                break
            hop_str = str(hop_ip)
            if is_trusted_proxy(hop_str):
                last_valid_trusted = hop_str
                continue
            return hop_str
        if last_valid_trusted is not None:
            return last_valid_trusted

    for raw_real_ip in reversed(_get_forwarded_values(request, "X-Real-IP")):
        real_ip = _normalize_ip_address(raw_real_ip)
        if real_ip is not None:
            return str(real_ip)

    return peer_str


def validate_username(raw: str) -> str:
    cleaned = raw.strip()
    if len(cleaned) < MIN_USERNAME_LENGTH or len(cleaned) > MAX_USERNAME_LENGTH:
        raise AuthValidationError(
            f"Логин должен содержать от {MIN_USERNAME_LENGTH} до {MAX_USERNAME_LENGTH} символов."
        )
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise AuthValidationError("Логин не должен содержать пробелы или управляющие символы.")
    return cleaned


def validate_password(raw: str) -> str:
    min_len = max(1, int(settings.oss_auth_min_password_length))
    if len(raw) < min_len:
        raise AuthValidationError(f"Пароль должен содержать не менее {min_len} символов.")
    if len(raw) > MAX_PASSWORD_LENGTH:
        raise AuthValidationError(f"Пароль не должен превышать {MAX_PASSWORD_LENGTH} символов.")
    return raw


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    salt_b64 = base64.urlsafe_b64encode(salt).decode("ascii")
    dk_b64 = base64.urlsafe_b64encode(dk).decode("ascii")
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt_b64}${dk_b64}"


def _get_dummy_hash() -> str:
    global _DUMMY_PASSWORD_HASH
    if _DUMMY_PASSWORD_HASH is None:
        dk = hashlib.scrypt(
            b"dummy-password-for-constant-time-check",
            salt=_DUMMY_SCRYPT_SALT,
            n=SCRYPT_N,
            r=SCRYPT_R,
            p=SCRYPT_P,
            dklen=SCRYPT_DKLEN,
        )
        salt_b64 = base64.urlsafe_b64encode(_DUMMY_SCRYPT_SALT).decode("ascii")
        dk_b64 = base64.urlsafe_b64encode(dk).decode("ascii")
        _DUMMY_PASSWORD_HASH = f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt_b64}${dk_b64}"
    return _DUMMY_PASSWORD_HASH


def verify_password(password: str, stored_hash: str) -> bool:
    if len(password) > MAX_PASSWORD_LENGTH:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
        salt = base64.urlsafe_b64decode(parts[4].encode("ascii"))
        expected_dk = base64.urlsafe_b64decode(parts[5].encode("ascii"))
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected_dk),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(derived, expected_dk)


async def hash_password_async(password: str) -> str:
    """Offload CPU-heavy scrypt hashing off the asyncio event loop with bounded concurrency."""
    async with _get_scrypt_semaphore():
        return await asyncio.to_thread(hash_password, password)


async def _get_dummy_hash_async() -> str:
    if _DUMMY_PASSWORD_HASH is not None:
        return _DUMMY_PASSWORD_HASH
    async with _get_scrypt_semaphore():
        return await asyncio.to_thread(_get_dummy_hash)


async def verify_password_async(password: str, stored_hash: str) -> bool:
    """Offload CPU-heavy scrypt verification off the asyncio event loop with bounded concurrency."""
    async with _get_scrypt_semaphore():
        return await asyncio.to_thread(verify_password, password, stored_hash)


def hash_session_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def session_ttl_seconds() -> int:
    return max(60, int(settings.oss_session_ttl_days) * 86400)


def is_https_request(request: Request) -> bool:
    """Detect effective client scheme, honoring X-Forwarded-Proto only from trusted proxies."""
    peer_raw = request.client.host if (request.client and request.client.host) else None
    if is_trusted_proxy(peer_raw):
        forwarded_protos = _get_forwarded_values(request, "X-Forwarded-Proto")
        if forwarded_protos:
            proto = forwarded_protos[-1].lower()
            if proto == "https":
                return True
            if proto == "http":
                return False
    return request.url.scheme.lower() == "https"


def should_use_secure_cookie(request: Request) -> bool:
    mode = (settings.oss_cookie_secure or "auto").strip().lower()
    if mode in ("1", "true", "yes", "on"):
        return True
    if mode in ("0", "false", "no", "off"):
        return False
    return is_https_request(request)


def _clear_pending_refresh_cookie(request: Request) -> None:
    if hasattr(request, "state") and hasattr(request.state, "_session_refresh_cookie_header"):
        request.state._session_refresh_cookie_header = None


def set_session_cookie(response: Response, request: Request, raw_token: str) -> None:
    _clear_pending_refresh_cookie(request)
    response.set_cookie(
        key=settings.oss_session_cookie_name,
        value=raw_token,
        max_age=session_ttl_seconds(),
        httponly=True,
        samesite="lax",
        secure=should_use_secure_cookie(request),
        path="/",
    )


def build_session_cookie_header(request: Request, raw_token: str) -> bytes:
    tmp = Response()
    tmp.set_cookie(
        key=settings.oss_session_cookie_name,
        value=raw_token,
        max_age=session_ttl_seconds(),
        httponly=True,
        samesite="lax",
        secure=should_use_secure_cookie(request),
        path="/",
    )
    header_val = tmp.headers.get("set-cookie")
    assert header_val is not None
    return header_val.encode("latin-1")


def clear_session_cookie(response: Response, request: Request) -> None:
    _clear_pending_refresh_cookie(request)
    response.delete_cookie(
        key=settings.oss_session_cookie_name,
        httponly=True,
        samesite="lax",
        secure=should_use_secure_cookie(request),
        path="/",
    )


def _normalize_origin_tuple(
    url_value: str,
    *,
    allow_path: bool = False,
) -> tuple[str, str, int] | None:
    cleaned = url_value.strip()
    if not cleaned or any(ord(ch) < 32 for ch in cleaned):
        return None
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if not allow_path and (parsed.path or parsed.query or parsed.fragment):
        return None
    host = parsed.hostname.lower()
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return (scheme, host, port)


def _is_safe_host_header(raw_host: str) -> bool:
    if not raw_host or len(raw_host) > 255:
        return False
    return not any(
        ch.isspace() or ord(ch) < 32 or ch in "@/?#\\"
        for ch in raw_host
    )


def _expected_request_origin(request: Request) -> tuple[str, str, int] | None:
    peer_raw = request.client.host if (request.client and request.client.host) else None
    trusted = is_trusted_proxy(peer_raw)
    scheme = "https" if is_https_request(request) else "http"

    host_header = ""
    if trusted:
        xf_hosts = _get_forwarded_values(request, "X-Forwarded-Host")
        if xf_hosts:
            host_header = xf_hosts[-1]

    if not host_header:
        host_headers = [h.strip() for h in request.headers.getlist("Host") if h.strip()]
        if len(host_headers) > 1:
            return None
        if host_headers:
            host_header = host_headers[0]

    if not host_header:
        host_header = request.url.netloc

    if not _is_safe_host_header(host_header):
        return None
    return _normalize_origin_tuple(f"{scheme}://{host_header}", allow_path=False)


def verify_same_origin(request: Request) -> None:
    """Validate Sec-Fetch-Site / Origin / Referer against the effective request origin."""
    sec_fetch_sites = [v.lower() for v in _get_forwarded_values(request, "Sec-Fetch-Site")]
    if any(site in ("cross-site", "same-site") for site in sec_fetch_sites):
        raise HTTPException(status_code=403, detail="Межсайтовый запрос запрещён.")

    origins = request.headers.getlist("Origin")
    if origins:
        if len(origins) > 1:
            raise HTTPException(status_code=403, detail="Недопустимый источник запроса (Origin).")
        origin_clean = origins[0].strip()
        if not origin_clean or origin_clean.lower() == "null":
            raise HTTPException(status_code=403, detail="Недопустимый источник запроса (Origin).")
        got = _normalize_origin_tuple(origin_clean, allow_path=False)
        expected = _expected_request_origin(request)
        if got is None or expected is None or got != expected:
            raise HTTPException(status_code=403, detail="Недопустимый источник запроса (Origin).")
        return

    referers = [r.strip() for r in request.headers.getlist("Referer") if r.strip()]
    if referers:
        if len(referers) > 1:
            raise HTTPException(status_code=403, detail="Недопустимый источник запроса (Referer).")
        got = _normalize_origin_tuple(referers[0], allow_path=True)
        expected = _expected_request_origin(request)
        if got is None or expected is None or got != expected:
            raise HTTPException(status_code=403, detail="Недопустимый источник запроса (Referer).")
        return


class SameOriginProtectionMiddleware:
    """Pure ASGI middleware enforcing verify_same_origin on all unsafe /api/* HTTP methods."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            method = (scope.get("method") or "").upper()
            path = scope.get("path") or ""
            if method in UNSAFE_HTTP_METHODS and (path == "/api" or path.startswith("/api/")):
                request = Request(scope)
                try:
                    verify_same_origin(request)
                except HTTPException as exc:
                    response = JSONResponse(
                        status_code=exc.status_code,
                        content={"detail": exc.detail},
                    )
                    await response(scope, receive, send)
                    return
        await self.app(scope, receive, send)


class SessionCookieRefreshMiddleware:
    """Pure ASGI middleware that applies sliding Set-Cookie headers to every HTTP response type."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        state = scope.setdefault("state", {})
        state["_session_refresh_middleware_active"] = True
        state.pop("_session_refresh_cookie_header", None)

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                cookie_header: bytes | None = state.pop("_session_refresh_cookie_header", None)
                if cookie_header is not None:
                    cookie_prefix = f"{settings.oss_session_cookie_name}=".encode("latin-1")
                    headers = list(message.get("headers", []))
                    already_set = any(
                        k.lower() == b"set-cookie" and v.startswith(cookie_prefix)
                        for k, v in headers
                    )
                    if not already_set:
                        headers.append((b"set-cookie", cookie_header))
                        message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_wrapper)


async def get_auth_user(pool: asyncpg.Pool) -> dict[str, Any] | None:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT id, username, password_hash, created_at, updated_at
            FROM core.auth_users
            WHERE id = 1
            """
        )
    return dict(row) if row is not None else None


async def setup_initial_user(
    pool: asyncpg.Pool,
    *,
    username: str,
    password: str,
) -> dict[str, Any]:
    """Create the single platform user once after first deployment."""
    # Fast-path DB check BEFORE expensive scrypt hashing (prevents unauthenticated CPU/RAM DoS).
    async with pool.acquire() as conn:
        already_exists = bool(
            await conn.fetchval("SELECT EXISTS(SELECT 1 FROM core.auth_users WHERE id = 1)")
        )
    if already_exists:
        raise AuthSetupAlreadyCompletedError(
            "Учётная запись уже создана. Используйте форму входа."
        )

    clean_username = validate_username(username)
    clean_password = validate_password(password)
    pw_hash = await hash_password_async(clean_password)
    now = datetime.now(timezone.utc)

    async with pool.acquire() as conn:
        try:
            row = await conn.fetchrow(
                """
                INSERT INTO core.auth_users (id, username, password_hash, created_at, updated_at)
                VALUES (1, $1, $2, $3, $3)
                RETURNING id, username, created_at, updated_at
                """,
                clean_username,
                pw_hash,
                now,
            )
        except asyncpg.UniqueViolationError as exc:
            raise AuthSetupAlreadyCompletedError(
                "Учётная запись уже создана. Используйте форму входа."
            ) from exc

    assert row is not None
    return dict(row)


async def upsert_single_user(
    pool: asyncpg.Pool,
    *,
    username: str,
    password: str,
) -> tuple[dict[str, Any], bool]:
    """Create or replace the single user (CLI administrative flow) and revoke all sessions."""
    clean_username = validate_username(username)
    clean_password = validate_password(password)
    pw_hash = await hash_password_async(clean_password)
    now = datetime.now(timezone.utc)

    async with pool.acquire() as conn:
        async with conn.transaction():
            existed = (
                await conn.fetchrow("SELECT id FROM core.auth_users WHERE id = 1 FOR UPDATE")
                is not None
            )
            row = await conn.fetchrow(
                """
                INSERT INTO core.auth_users (id, username, password_hash, created_at, updated_at)
                VALUES (1, $1, $2, $3, $3)
                ON CONFLICT (id) DO UPDATE SET
                    username = EXCLUDED.username,
                    password_hash = EXCLUDED.password_hash,
                    updated_at = EXCLUDED.updated_at
                RETURNING id, username, created_at, updated_at
                """,
                clean_username,
                pw_hash,
                now,
            )
            await conn.execute("DELETE FROM core.auth_sessions")

    assert row is not None
    return dict(row), (not existed)


async def authenticate_user(
    pool: asyncpg.Pool,
    *,
    username: str,
    password: str,
) -> dict[str, Any]:
    """Verify credentials against the single platform user."""
    user = await get_auth_user(pool)
    if user is None:
        dummy_hash = await _get_dummy_hash_async()
        await verify_password_async(password, dummy_hash)
        raise AuthInvalidCredentialsError("Неверный логин или пароль.")

    expected_username = str(user["username"])
    username_ok = hmac.compare_digest(username.strip().encode("utf-8"), expected_username.encode("utf-8"))
    password_ok = await verify_password_async(password, str(user["password_hash"]))
    if not (username_ok and password_ok):
        raise AuthInvalidCredentialsError("Неверный логин или пароль.")

    return user


async def create_session(
    pool: asyncpg.Pool,
    user_id: int,
    *,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> tuple[str, datetime]:
    """Issue a new cryptographically random session token and persist its SHA-256 hash."""
    raw_token = secrets.token_urlsafe(32)
    token_hash = hash_session_token(raw_token)
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=session_ttl_seconds())
    ua_trimmed = (user_agent or "")[:512] or None

    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM core.auth_sessions WHERE expires_at <= $1", now)
        await conn.execute(
            """
            INSERT INTO core.auth_sessions (token_hash, user_id, created_at, last_seen_at, expires_at, ip_address, user_agent)
            VALUES ($1, $2, $3, $3, $4, $5, $6)
            """,
            token_hash,
            user_id,
            now,
            expires_at,
            ip_address,
            ua_trimmed,
        )

    return raw_token, expires_at


async def revoke_session_by_raw_token(pool: asyncpg.Pool, raw_token: str | None) -> None:
    if not raw_token:
        return
    token_hash = hash_session_token(raw_token)
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM core.auth_sessions WHERE token_hash = $1", token_hash)


async def revoke_all_sessions(pool: asyncpg.Pool) -> int:
    async with pool.acquire() as conn:
        res = await conn.execute("DELETE FROM core.auth_sessions")
    try:
        return int(res.split()[-1])
    except (ValueError, IndexError):
        return 0


async def change_user_password(
    pool: asyncpg.Pool,
    *,
    current_password: str,
    new_password: str,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> tuple[str, str, datetime]:
    """Verify current password under FOR UPDATE lock, update hash, revoke old sessions, and issue a fresh session."""
    raw_token = secrets.token_urlsafe(32)
    token_hash = hash_session_token(raw_token)
    ua_trimmed = (user_agent or "")[:512] or None

    async with pool.acquire() as conn:
        async with conn.transaction():
            user = await conn.fetchrow(
                """
                SELECT id, username, password_hash
                FROM core.auth_users
                WHERE id = 1
                FOR UPDATE
                """
            )
            if user is None:
                raise AuthInvalidCredentialsError("Учётная запись не найдена.")

            if not await verify_password_async(current_password, str(user["password_hash"])):
                raise AuthInvalidCredentialsError("Текущий пароль указан неверно.")

            clean_new = validate_password(new_password)
            if hmac.compare_digest(current_password.encode("utf-8"), clean_new.encode("utf-8")):
                raise AuthValidationError("Новый пароль должен отличаться от текущего.")

            pw_hash = await hash_password_async(clean_new)
            now = datetime.now(timezone.utc)
            expires_at = now + timedelta(seconds=session_ttl_seconds())

            await conn.execute(
                """
                UPDATE core.auth_users
                SET password_hash = $1, updated_at = $2
                WHERE id = 1
                """,
                pw_hash,
                now,
            )
            await conn.execute("DELETE FROM core.auth_sessions")
            await conn.execute(
                """
                INSERT INTO core.auth_sessions (token_hash, user_id, created_at, last_seen_at, expires_at, ip_address, user_agent)
                VALUES ($1, 1, $2, $2, $3, $4, $5)
                """,
                token_hash,
                now,
                expires_at,
                ip_address,
                ua_trimmed,
            )

    return str(user["username"]), raw_token, expires_at


async def resolve_session_actor(
    request: Request,
    response: Response | None = None,
) -> Actor | None:
    """Validate session cookie against PostgreSQL and slide expiration when active."""
    raw_token = request.cookies.get(settings.oss_session_cookie_name)
    if not raw_token:
        return None

    pool = request.app.state.db.require_pool()
    token_hash = hash_session_token(raw_token)
    now = datetime.now(timezone.utc)

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT s.token_hash, s.last_seen_at, s.expires_at, u.username
            FROM core.auth_sessions s
            JOIN core.auth_users u ON u.id = s.user_id
            WHERE s.token_hash = $1
            """,
            token_hash,
        )
        if row is None:
            return None

        if row["expires_at"] <= now:
            await conn.execute("DELETE FROM core.auth_sessions WHERE token_hash = $1", token_hash)
            return None

        refresh_after = max(60, int(settings.oss_session_refresh_after_seconds))
        elapsed = (now - row["last_seen_at"]).total_seconds()
        if elapsed >= refresh_after:
            new_expires = now + timedelta(seconds=session_ttl_seconds())
            await conn.execute(
                """
                UPDATE core.auth_sessions
                SET last_seen_at = $1, expires_at = $2
                WHERE token_hash = $3
                """,
                now,
                new_expires,
                token_hash,
            )
            if getattr(request.state, "_session_refresh_middleware_active", False):
                request.state._session_refresh_cookie_header = build_session_cookie_header(
                    request, raw_token
                )
            elif response is not None:
                set_session_cookie(response, request, raw_token)

    return Actor(subject=str(row["username"]), roles=("admin",), session_token_hash=token_hash)


async def get_current_actor(request: Request, response: Response) -> Actor:
    """Require an authenticated session cookie on all protected API endpoints."""
    actor = await resolve_session_actor(request, response)
    if actor is None:
        raise HTTPException(status_code=401, detail="Требуется авторизация")
    return actor
