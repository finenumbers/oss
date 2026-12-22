from __future__ import annotations

import asyncio
import errno
import hmac
import ipaddress
import json
import logging
import os
import signal
import socket
import threading
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Sequence

import asyncpg
from pyftpdlib.authorizers import AuthenticationFailed, DummyAuthorizer
from pyftpdlib.filesystems import AbstractedFS
from pyftpdlib.handlers import FTPHandler
from pyftpdlib.servers import FTPServer

from app.config import settings
from app.core.settings_store import get_group_settings_raw
from app.db import Database, WORKER_COMMAND_CHANNEL
from blocks.rtu_cdr.ftp_config import (
    FtpRuntimeConfig,
    parse_ftp_runtime_settings,
    resolve_ipv4_for_pasv,
)
from blocks.rtu_cdr.ingest import (
    archive_incoming_file,
    compute_file_sha256,
    is_temporary_upload_name,
)

logger = logging.getLogger("oss.ftp_receiver")

# Permissions granted to CDR upload users:
# e=CWD, l=LIST/NLST/STAT/SIZE, m=MKD, f=RNFR/RNTO, w=STOR, a=APPE
# Explicitly NO read/download ('r') and NO delete ('d').
FTP_UPLOAD_PERMS = "elmfwa"

_BRUTE_FORCE_WINDOW_SECONDS = 300.0
_BRUTE_FORCE_MAX_FAILURES = 5
_BRUTE_FORCE_BAN_SECONDS = 600.0
_BRUTE_FORCE_MAX_ENTRIES = 10_000
_BRUTE_FORCE_SWEEP_INTERVAL_SECONDS = 60.0
_INTERNAL_IPS_CACHE_TTL_SECONDS = 60.0

_internal_ips_lock = threading.Lock()
_internal_ips_cached: frozenset[str] | None = None
_internal_ips_expires_at: float = 0.0


def clear_internal_selfcheck_ips_cache() -> None:
    """Clear the cached internal self-check IP set (primarily for tests)."""
    global _internal_ips_cached, _internal_ips_expires_at
    with _internal_ips_lock:
        _internal_ips_cached = None
        _internal_ips_expires_at = 0.0


def resolve_internal_selfcheck_ips() -> frozenset[str]:
    """Return cached internal loopback + backend container IPs (TTL 60s to avoid DNS inside ioloop)."""
    global _internal_ips_cached, _internal_ips_expires_at
    now = time.monotonic()
    with _internal_ips_lock:
        if _internal_ips_cached is not None and now < _internal_ips_expires_at:
            return _internal_ips_cached

    ips: set[str] = {"127.0.0.1", "::1"}
    for host_name in ("backend", "localhost"):
        try:
            for _fam, _st, _pr, _cn, sockaddr in socket.getaddrinfo(host_name, None):
                addr = str(sockaddr[0]).split("%", 1)[0]
                if addr:
                    ips.add(addr)
        except OSError:
            pass
    result = frozenset(ips)
    with _internal_ips_lock:
        _internal_ips_cached = result
        _internal_ips_expires_at = time.monotonic() + _INTERNAL_IPS_CACHE_TTL_SECONDS
    return result


class _SizeLimitedFile:
    """File proxy enforcing a strict streaming byte cap during FTP STOR/APPE uploads."""

    def __init__(self, fp: Any, max_bytes: int, *, initial_size: int = 0) -> None:
        self._fp = fp
        self._max_bytes = max_bytes
        self._written = max(0, initial_size)

    def write(self, data: bytes | bytearray | memoryview) -> int:
        chunk_len = len(data)
        if self._max_bytes > 0 and self._written + chunk_len > self._max_bytes:
            raise OSError(
                errno.EFBIG,
                f"Uploaded CDR file exceeds limit ({self._max_bytes} bytes)",
            )
        written = self._fp.write(data)
        self._written += chunk_len
        return written

    def __getattr__(self, name: str) -> Any:
        return getattr(self._fp, name)


def _make_size_limited_fs_class(max_file_bytes: int) -> type[AbstractedFS]:
    class _SizeLimitedAbstractedFS(AbstractedFS):
        def open(self, filename: str, mode: str) -> Any:
            fp = super().open(filename, mode)
            if max_file_bytes > 0 and any(flag in mode for flag in ("w", "a", "+")):
                initial = 0
                if "a" in mode:
                    with suppress(OSError):
                        initial = int(fp.tell())
                return _SizeLimitedFile(fp, max_file_bytes, initial_size=initial)
            return fp

    return _SizeLimitedAbstractedFS


def ip_matches_networks(
    remote_ip: str,
    networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...],
) -> bool:
    if not networks:
        return True
    try:
        addr = ipaddress.ip_address(remote_ip)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return any(addr in net for net in networks)


class BruteForceGuard:
    """Thread-safe bounded per-IP failed-login tracker with periodic stale-entry cleanup."""

    def __init__(
        self,
        *,
        max_failures: int = _BRUTE_FORCE_MAX_FAILURES,
        window_seconds: float = _BRUTE_FORCE_WINDOW_SECONDS,
        ban_seconds: float = _BRUTE_FORCE_BAN_SECONDS,
        max_entries: int = _BRUTE_FORCE_MAX_ENTRIES,
        sweep_interval_seconds: float = _BRUTE_FORCE_SWEEP_INTERVAL_SECONDS,
    ) -> None:
        self._max_failures = max(1, int(max_failures))
        self._window = float(window_seconds)
        self._ban = float(ban_seconds)
        self._max_entries = max(16, int(max_entries))
        self._sweep_interval = max(0.0, float(sweep_interval_seconds))
        self._lock = threading.Lock()
        self._failures: dict[str, deque[float]] = {}
        self._banned_until: dict[str, float] = {}
        self._last_sweep: float = time.monotonic()

    def _sweep_expired_locked(self, now: float, *, force: bool = False) -> None:
        if not force and (now - self._last_sweep) < self._sweep_interval:
            return
        self._last_sweep = now
        expired_bans = [ip for ip, until in self._banned_until.items() if until <= now]
        for ip in expired_bans:
            self._banned_until.pop(ip, None)

        cutoff = now - self._window
        expired_failures: list[str] = []
        for ip, dq in self._failures.items():
            while dq and dq[0] < cutoff:
                dq.popleft()
            if not dq:
                expired_failures.append(ip)
        for ip in expired_failures:
            self._failures.pop(ip, None)

    def _enforce_cap_locked(self, now: float) -> None:
        if len(self._failures) < self._max_entries and len(self._banned_until) < self._max_entries:
            return
        self._sweep_expired_locked(now, force=True)
        while len(self._failures) >= self._max_entries:
            self._failures.pop(next(iter(self._failures)), None)
        while len(self._banned_until) >= self._max_entries:
            oldest_ip = min(self._banned_until, key=self._banned_until.__getitem__)
            self._banned_until.pop(oldest_ip, None)

    def is_banned(self, ip: str) -> bool:
        now = time.monotonic()
        with self._lock:
            self._sweep_expired_locked(now)
            until = self._banned_until.get(ip)
            if until is None:
                return False
            if until <= now:
                self._banned_until.pop(ip, None)
                return False
            return True

    def record_failure(self, ip: str) -> bool:
        now = time.monotonic()
        with self._lock:
            self._sweep_expired_locked(now)
            dq = self._failures.get(ip)
            if dq is None:
                self._enforce_cap_locked(now)
                dq = deque()
                self._failures[ip] = dq
            cutoff = now - self._window
            while dq and dq[0] < cutoff:
                dq.popleft()
            dq.append(now)
            if len(dq) >= self._max_failures:
                self._enforce_cap_locked(now)
                self._banned_until[ip] = now + self._ban
                self._failures.pop(ip, None)
                return True
            return False

    def record_success(self, ip: str) -> None:
        with self._lock:
            self._failures.pop(ip, None)
            self._banned_until.pop(ip, None)


RegisterReceivedFileFn = Callable[..., Awaitable[int]]


@dataclass(frozen=True, slots=True)
class FtpAccountSpec:
    """Static wiring descriptor for one FTP receiver account (e.g. `rtu_cdr`, `smg_cdr`)."""

    account_id: str
    group_id: str
    worker_block_id: str
    register_file_fn: RegisterReceivedFileFn
    spool_subdir: str = ""
    welcome_label: str = "CDR"


@dataclass(frozen=True, slots=True)
class FtpAccountBinding:
    """Live runtime binding for one FTP receiver account."""

    spec: FtpAccountSpec
    config: FtpRuntimeConfig
    spool_dir: Path
    ftp_root: Path
    incoming_dir: Path
    pasv_ipv4: str | None


class MultiAccountFtpStore:
    """Thread-safe holder of multiple isolated FTP receiver accounts synchronized from PostgreSQL."""

    def __init__(self, base_spool_dir: Path, default_passive_host: str = "") -> None:
        self._lock = threading.RLock()
        self._base_spool_dir = base_spool_dir
        self._default_pasv_ipv4 = resolve_ipv4_for_pasv(default_passive_host)
        self._bindings: dict[str, FtpAccountBinding] = {}

    @staticmethod
    def _ensure_dirs(ftp_root: Path, incoming_dir: Path, upload_dir: str) -> None:
        ftp_root.mkdir(parents=True, exist_ok=True)
        incoming_dir.mkdir(parents=True, exist_ok=True)
        rel = upload_dir.lstrip("/")
        if rel:
            resolved_root = ftp_root.resolve()
            target = (resolved_root / rel).resolve()
            if target.is_relative_to(resolved_root):
                target.mkdir(parents=True, exist_ok=True)

    def resolve_spool_dir(self, spec: FtpAccountSpec) -> Path:
        if spec.spool_subdir:
            return self._base_spool_dir / spec.spool_subdir
        return self._base_spool_dir

    def update_account(self, spec: FtpAccountSpec, cfg: FtpRuntimeConfig) -> FtpAccountBinding:
        spool_dir = self.resolve_spool_dir(spec)
        ftp_root = spool_dir / "ftp_root"
        incoming_dir = spool_dir / "incoming"
        pasv_ipv4 = resolve_ipv4_for_pasv(cfg.passive_host)
        binding = FtpAccountBinding(
            spec=spec,
            config=cfg,
            spool_dir=spool_dir,
            ftp_root=ftp_root,
            incoming_dir=incoming_dir,
            pasv_ipv4=pasv_ipv4,
        )
        with self._lock:
            self._ensure_dirs(ftp_root, incoming_dir, cfg.upload_dir)
            self._bindings[spec.account_id] = binding
        return binding

    def get(self, account_id: str) -> FtpAccountBinding | None:
        with self._lock:
            return self._bindings.get(account_id)

    def all_bindings(self) -> tuple[FtpAccountBinding, ...]:
        with self._lock:
            return tuple(self._bindings.values())

    def get_pasv_ipv4(self) -> str | None:
        with self._lock:
            for binding in self._bindings.values():
                if binding.config.enabled and binding.pasv_ipv4:
                    return binding.pasv_ipv4
            for binding in self._bindings.values():
                if binding.pasv_ipv4:
                    return binding.pasv_ipv4
            return self._default_pasv_ipv4

    def is_ip_potentially_allowed(self, remote_ip: str) -> bool:
        with self._lock:
            enabled = [b for b in self._bindings.values() if b.config.enabled]
            if not enabled:
                return True
            for binding in enabled:
                if not binding.config.allowed_networks:
                    return True
                if ip_matches_networks(remote_ip, binding.config.allowed_networks):
                    return True
            return False

    def resolve_by_credentials(self, username: str, password: str) -> FtpAccountBinding | None:
        u_bytes = username.encode("utf-8")
        p_bytes = password.encode("utf-8")
        matched: list[FtpAccountBinding] = []
        with self._lock:
            for binding in self._bindings.values():
                cfg = binding.config
                if not cfg.enabled or not cfg.login or not cfg.password:
                    continue
                user_ok = hmac.compare_digest(u_bytes, cfg.login.encode("utf-8"))
                pass_ok = hmac.compare_digest(p_bytes, cfg.password.encode("utf-8"))
                if user_ok and pass_ok:
                    matched.append(binding)
        if len(matched) == 1:
            return matched[0]
        if len(matched) > 1:
            logger.error(
                "Ambiguous duplicate FTP credentials across enabled accounts (%s); rejecting login",
                ", ".join(b.spec.account_id for b in matched),
            )
        return None

    def resolve_by_username(self, username: str) -> FtpAccountBinding | None:
        u_bytes = username.encode("utf-8")
        matched: list[FtpAccountBinding] = []
        with self._lock:
            for binding in self._bindings.values():
                cfg = binding.config
                if not cfg.enabled or not cfg.login:
                    continue
                if hmac.compare_digest(u_bytes, cfg.login.encode("utf-8")):
                    matched.append(binding)
        if len(matched) == 1:
            return matched[0]
        if len(matched) > 1:
            logger.error(
                "Ambiguous duplicate FTP login %r across enabled accounts (%s)",
                username,
                ", ".join(b.spec.account_id for b in matched),
            )
        return None


class MultiAccountFtpAuthorizer(DummyAuthorizer):
    """Dynamic DB-backed multi-account authorizer with constant-time auth and per-account chroot/IP rules."""

    def __init__(
        self,
        store: MultiAccountFtpStore,
        *,
        internal_ips_provider: Callable[[], frozenset[str]] | None = None,
    ) -> None:
        super().__init__()
        self._store = store
        self._get_internal_ips = internal_ips_provider or resolve_internal_selfcheck_ips

    def validate_authentication(self, username: str, password: str, handler: Any) -> None:
        if username.strip().lower() == "anonymous":
            raise AuthenticationFailed("Anonymous access is forbidden.")

        bindings = self._store.all_bindings()
        if not any(b.config.enabled for b in bindings):
            raise AuthenticationFailed("FTP upload receiver is disabled.")

        matched = self._store.resolve_by_credentials(username, password)
        if matched is None:
            raise AuthenticationFailed("Invalid credentials.")

        remote_ip = getattr(handler, "remote_ip", "") or ""
        if (
            remote_ip
            and remote_ip not in self._get_internal_ips()
            and matched.config.allowed_networks
            and not ip_matches_networks(remote_ip, matched.config.allowed_networks)
        ):
            raise AuthenticationFailed("Client IP is not allowed for this FTP account.")

        handler._oss_account_id = matched.spec.account_id

    def has_user(self, username: str) -> bool:
        return self._store.resolve_by_username(username) is not None

    def get_home_dir(self, username: str) -> str:
        binding = self._store.resolve_by_username(username)
        if binding is None:
            raise KeyError(f"Unknown FTP user: {username!r}")
        return str(binding.ftp_root.resolve())

    def get_perms(self, username: str) -> str:
        return FTP_UPLOAD_PERMS

    def has_perm(self, username: str, perm: str, path: str | None = None) -> bool:
        return perm in FTP_UPLOAD_PERMS

    def get_msg_login(self, username: str) -> str:
        binding = self._store.resolve_by_username(username)
        label = binding.spec.welcome_label if binding is not None else "CDR"
        return f"Finenumbers OSS {label} FTP ready."

    def get_msg_quit(self, username: str) -> str:
        return "Goodbye."

    def impersonate_user(self, username: str, password: str) -> None:
        return None

    def terminate_impersonation(self, username: str) -> None:
        return None


OnAccountFileCallback = Callable[[str, Path, str, str | None], None]


def build_multi_account_ftp_handler_class(
    *,
    store: MultiAccountFtpStore,
    authorizer: MultiAccountFtpAuthorizer,
    pasv_min: int,
    pasv_max: int,
    max_file_bytes: int,
    on_completed_file: OnAccountFileCallback,
    brute_force: BruteForceGuard | None = None,
    internal_ips_provider: Callable[[], frozenset[str]] | None = None,
) -> type[FTPHandler]:
    bf_guard = brute_force or BruteForceGuard()
    get_internal_ips = internal_ips_provider or resolve_internal_selfcheck_ips

    class MultiAccountFtpHandler(FTPHandler):
        banner = "220 Finenumbers OSS CDR FTP Server ready."
        permit_foreign_addresses = False
        timeout = 180

        def __init__(self, conn: Any, server: Any, ioloop: Any = None) -> None:
            self.masquerade_address = store.get_pasv_ipv4()
            self._oss_account_id: str | None = None
            super().__init__(conn, server, ioloop=ioloop)

        def _is_internal_ip(self, ip: str) -> bool:
            return ip in get_internal_ips()

        def on_connect(self) -> None:
            remote_ip = getattr(self, "remote_ip", "") or ""
            if not self._is_internal_ip(remote_ip):
                if bf_guard.is_banned(remote_ip):
                    logger.warning("Rejected banned FTP client IP %s", remote_ip)
                    self.respond("421 Too many failed login attempts. Try again later.")
                    self.close_when_done()
                    return
                if not store.is_ip_potentially_allowed(remote_ip):
                    logger.warning("Rejected non-allowlisted FTP client IP %s", remote_ip)
                    self.respond("421 Client IP is not allowed.")
                    self.close_when_done()
                    return

        def on_login(self, username: str) -> None:
            remote_ip = getattr(self, "remote_ip", "") or ""
            bf_guard.record_success(remote_ip)
            account_id = getattr(self, "_oss_account_id", None)
            if account_id is None:
                binding = store.resolve_by_username(username)
                account_id = binding.spec.account_id if binding is not None else None
                self._oss_account_id = account_id
            logger.info(
                "FTP login accepted for account=%s user=%r from %s",
                account_id,
                username,
                remote_ip,
            )

        def on_login_failed(self, username: str, password: str) -> None:
            remote_ip = getattr(self, "remote_ip", "") or ""
            if not self._is_internal_ip(remote_ip):
                banned = bf_guard.record_failure(remote_ip)
                if banned:
                    logger.warning(
                        "Temporarily banned FTP IP %s after repeated failed logins",
                        remote_ip,
                    )
            logger.warning("FTP login failed for user=%r from %s", username, remote_ip)

        def _finalize_uploaded_file(self, file_path_str: str) -> None:
            path = Path(file_path_str)
            if not path.is_file():
                return
            filename = path.name
            try:
                size = path.stat().st_size
            except OSError:
                return
            # Enforce max_file_bytes BEFORE deferring .tmp uploads so oversized temp files are deleted immediately.
            if max_file_bytes > 0 and size > max_file_bytes:
                logger.error(
                    "Rejected oversized CDR file %s (%d bytes > %d limit)",
                    filename,
                    size,
                    max_file_bytes,
                )
                with suppress(OSError):
                    path.unlink()
                return
            if is_temporary_upload_name(filename):
                logger.debug("Deferring temporary upload file %s until RNTO", filename)
                return
            account_id = getattr(self, "_oss_account_id", None)
            if not account_id:
                username = getattr(self, "username", "") or ""
                binding = store.resolve_by_username(username)
                account_id = binding.spec.account_id if binding is not None else None
            if not account_id:
                logger.error("Cannot route uploaded FTP file %s: no active account", filename)
                return
            remote_ip = getattr(self, "remote_ip", None)
            on_completed_file(account_id, path, filename, remote_ip)

        def on_file_received(self, file: str) -> None:
            self._finalize_uploaded_file(file)

        def on_incomplete_file_received(self, file: str) -> None:
            logger.warning("Removing incomplete FTP upload: %s", file)
            with suppress(OSError):
                os.unlink(file)

        def ftp_RNTO(self, path: str) -> Any:
            rnfr = getattr(self, "_rnfr", None)
            had_rnfr = bool(rnfr and os.path.isfile(rnfr))
            result = super().ftp_RNTO(path)
            if had_rnfr and (rnfr == path or not os.path.exists(rnfr)) and os.path.isfile(path):
                self._finalize_uploaded_file(path)
            return result

    MultiAccountFtpHandler.authorizer = authorizer
    MultiAccountFtpHandler.passive_ports = range(pasv_min, pasv_max + 1)
    if max_file_bytes > 0:
        MultiAccountFtpHandler.abstracted_fs = _make_size_limited_fs_class(max_file_bytes)
    return MultiAccountFtpHandler


def create_multi_account_ftp_server(
    *,
    bind_host: str,
    bind_port: int,
    store: MultiAccountFtpStore,
    pasv_min: int,
    pasv_max: int,
    max_file_bytes: int,
    on_completed_file: OnAccountFileCallback,
    brute_force: BruteForceGuard | None = None,
    internal_ips_provider: Callable[[], frozenset[str]] | None = None,
) -> FTPServer:
    authorizer = MultiAccountFtpAuthorizer(
        store,
        internal_ips_provider=internal_ips_provider,
    )
    handler_cls = build_multi_account_ftp_handler_class(
        store=store,
        authorizer=authorizer,
        pasv_min=pasv_min,
        pasv_max=pasv_max,
        max_file_bytes=max_file_bytes,
        on_completed_file=on_completed_file,
        brute_force=brute_force,
        internal_ips_provider=internal_ips_provider,
    )
    server = FTPServer((bind_host, bind_port), handler_cls)
    server.max_cons = 64
    server.max_cons_per_ip = 16
    return server


def default_ftp_account_specs() -> tuple[FtpAccountSpec, ...]:
    """Return built-in FTP receiver accounts served on port 2233 (`rtu_cdr` + `smg_cdr`)."""
    from blocks.rtu_cdr.ftp_config import RTU_CDR_GROUP_ID
    from blocks.rtu_cdr.ingest import register_received_file as register_rtu_file
    from blocks.smg_cdr.config import SMG_CDR_GROUP_ID
    from blocks.smg_cdr.ingest import register_received_file as register_smg_file

    return (
        FtpAccountSpec(
            account_id=RTU_CDR_GROUP_ID,
            group_id=RTU_CDR_GROUP_ID,
            worker_block_id="rtu_cdr_raw",
            register_file_fn=register_rtu_file,
            spool_subdir="",
            welcome_label="RTU CDR",
        ),
        FtpAccountSpec(
            account_id=SMG_CDR_GROUP_ID,
            group_id=SMG_CDR_GROUP_ID,
            worker_block_id="smg_cdr_raw",
            register_file_fn=register_smg_file,
            spool_subdir="smg_cdr",
            welcome_label="SMG CDR",
        ),
    )


class MultiAccountFtpService:
    """Async DB bridge + multi-account pyftpdlib receiver running in `finenumbers-oss-ftp`."""

    def __init__(
        self,
        specs: Sequence[FtpAccountSpec] | None = None,
        *,
        base_spool_dir: Path | str | None = None,
    ) -> None:
        self.db = Database(settings.database_url, command_timeout=30.0, min_size=1, max_size=6)
        self.base_spool_dir = Path(base_spool_dir) if base_spool_dir is not None else Path(settings.oss_ftp_spool_dir)
        self.base_spool_dir.mkdir(parents=True, exist_ok=True)
        self._specs: tuple[FtpAccountSpec, ...] = (
            tuple(specs) if specs is not None else default_ftp_account_specs()
        )
        self._group_ids: frozenset[str] = frozenset(s.group_id for s in self._specs)
        self._store = MultiAccountFtpStore(
            self.base_spool_dir,
            default_passive_host=settings.oss_ftp_public_host,
        )
        self._stop_event = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ftp_server: FTPServer | None = None
        self._ftp_thread: threading.Thread | None = None
        self._ftp_error: BaseException | None = None
        self._inflight_tasks: set[asyncio.Task[None]] = set()
        self._register_semaphore = asyncio.Semaphore(4)

    async def _reload_all_configs(self) -> None:
        pool = self.db.require_pool()
        for spec in self._specs:
            raw = await get_group_settings_raw(pool, spec.group_id)
            try:
                cfg = parse_ftp_runtime_settings(raw)
            except Exception:
                logger.exception(
                    "Invalid %s FTP settings in DB; keeping previous runtime config",
                    spec.group_id,
                )
                continue
            prev = self._store.get(spec.account_id)
            prev_cfg = prev.config if prev is not None else None
            self._store.update_account(spec, cfg)
            if prev_cfg != cfg:
                logger.info(
                    "Loaded %s FTP config: enabled=%s, login_set=%s, upload_dir=%s, allowed_ips=%d, pasv_host=%r",
                    spec.account_id,
                    cfg.enabled,
                    bool(cfg.login),
                    cfg.upload_dir,
                    len(cfg.allowed_networks),
                    cfg.passive_host or "(auto)",
                )

    async def _persist_received_file(
        self,
        binding: FtpAccountBinding,
        archived_path: Path,
        filename: str,
        remote_ip: str | None,
        size_bytes: int,
        sha256: str,
    ) -> None:
        pool = self.db.require_pool()
        file_id = await binding.spec.register_file_fn(
            pool,
            filename=filename,
            spool_path=str(archived_path),
            remote_ip=remote_ip,
            size_bytes=size_bytes,
            sha256=sha256,
        )
        await self.db.enqueue_worker_command_ex(
            binding.spec.worker_block_id,
            "sync_now",
            {},
            deduplicate=True,
        )
        logger.info(
            "Registered FTP CDR file #%d for %s (%s, %d bytes, ip=%s) and notified worker (%s)",
            file_id,
            binding.spec.account_id,
            filename,
            size_bytes,
            remote_ip,
            binding.spec.worker_block_id,
        )

    async def _process_archived_file(
        self,
        binding: FtpAccountBinding,
        archived_path: Path,
        filename: str,
        remote_ip: str | None,
    ) -> None:
        try:
            async with self._register_semaphore:
                sha256, size_bytes = await asyncio.to_thread(compute_file_sha256, archived_path)
                await asyncio.wait_for(
                    self._persist_received_file(
                        binding,
                        archived_path,
                        filename,
                        remote_ip,
                        size_bytes,
                        sha256,
                    ),
                    timeout=20.0,
                )
        except Exception:
            logger.exception(
                "DB registration failed for %s (%s); moving back to incoming/ for worker recovery",
                archived_path,
                binding.spec.account_id,
            )
            with suppress(Exception):
                fallback = binding.incoming_dir / archived_path.name
                archived_path.replace(fallback)

    def _schedule_archived_file(
        self,
        binding: FtpAccountBinding,
        archived_path: Path,
        filename: str,
        remote_ip: str | None,
    ) -> None:
        task = asyncio.create_task(
            self._process_archived_file(binding, archived_path, filename, remote_ip),
            name=f"ftp-register-{binding.spec.account_id}-{filename}",
        )
        self._inflight_tasks.add(task)
        task.add_done_callback(self._inflight_tasks.discard)

    def _handle_completed_file_from_ftp_thread(
        self,
        account_id: str,
        src_path: Path,
        filename: str,
        remote_ip: str | None,
    ) -> None:
        """Fast non-blocking handoff from pyftpdlib ioloop: atomic archive move + async registration."""
        binding = self._store.get(account_id)
        if binding is None:
            logger.error("Uploaded file %s for unknown FTP account %r", src_path, account_id)
            return
        try:
            archived_path = archive_incoming_file(src_path, binding.spool_dir, filename)
        except Exception:
            logger.exception("Failed to archive uploaded CDR file %s (%s)", src_path, account_id)
            return

        loop = self._loop
        if loop is None or loop.is_closed():
            with suppress(Exception):
                fallback = binding.incoming_dir / archived_path.name
                archived_path.replace(fallback)
            return

        try:
            loop.call_soon_threadsafe(
                self._schedule_archived_file,
                binding,
                archived_path,
                filename,
                remote_ip,
            )
        except RuntimeError:
            with suppress(Exception):
                fallback = binding.incoming_dir / archived_path.name
                archived_path.replace(fallback)

    def _on_worker_notify(self, _conn: Any, _pid: int, _channel: str, payload: str) -> None:
        try:
            data = json.loads(payload) if payload else {}
        except json.JSONDecodeError:
            return
        if (
            isinstance(data, dict)
            and data.get("event") == "settings_updated"
            and (data.get("group_id") in self._group_ids or data.get("group_id") is None)
        ):
            if self._loop is not None and not self._loop.is_closed():
                self._loop.create_task(self._reload_all_configs())

    async def _listen_settings(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            conn: asyncpg.Connection | None = None
            try:
                conn = await asyncpg.connect(
                    dsn=settings.database_url,
                    timeout=10.0,
                    command_timeout=10.0,
                )
                await conn.add_listener(WORKER_COMMAND_CHANNEL, self._on_worker_notify)
                backoff = 1.0
                await self._reload_all_configs()
                while not self._stop_event.is_set():
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=30.0)
                        break
                    except asyncio.TimeoutError:
                        await self._reload_all_configs()
                        await asyncio.wait_for(conn.fetchval("SELECT 1"), timeout=5.0)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("FTP settings LISTEN loop error; retrying in %.1fs", backoff)
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                backoff = min(backoff * 2.0, 15.0)
            finally:
                if conn is not None and not conn.is_closed():
                    with suppress(Exception):
                        await conn.remove_listener(WORKER_COMMAND_CHANNEL, self._on_worker_notify)
                    with suppress(Exception):
                        await conn.close()

    async def run(self) -> None:
        logging.basicConfig(
            level=getattr(logging, settings.oss_log_level.upper(), logging.INFO),
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        )
        # Keep pyftpdlib's per-connection chatter at WARNING so periodic healthchecks don't spam logs;
        # all real logins, uploads, failures, and bans are logged by oss.ftp_receiver at INFO/WARNING.
        logging.getLogger("pyftpdlib").setLevel(logging.WARNING)
        self._loop = asyncio.get_running_loop()
        await self.db.connect()
        await self._reload_all_configs()

        self._ftp_server = create_multi_account_ftp_server(
            bind_host=settings.oss_ftp_bind_host,
            bind_port=settings.oss_ftp_port,
            store=self._store,
            pasv_min=settings.oss_ftp_pasv_min,
            pasv_max=settings.oss_ftp_pasv_max,
            max_file_bytes=settings.oss_ftp_max_file_bytes,
            on_completed_file=self._handle_completed_file_from_ftp_thread,
        )

        def _serve_ftp() -> None:
            assert self._ftp_server is not None
            logger.info(
                "Multi-account CDR FTP server listening on %s:%d (PASV %d-%d, accounts=%s)",
                settings.oss_ftp_bind_host,
                settings.oss_ftp_port,
                settings.oss_ftp_pasv_min,
                settings.oss_ftp_pasv_max,
                ",".join(s.account_id for s in self._specs),
            )
            try:
                self._ftp_server.serve_forever(timeout=1.0, blocking=True, handle_exit=False)
            except BaseException as exc:
                self._ftp_error = exc
                logger.exception("FTP server thread crashed unexpectedly; triggering service exit")
                if self._loop is not None and not self._loop.is_closed():
                    with suppress(RuntimeError):
                        self._loop.call_soon_threadsafe(self._stop_event.set)

        self._ftp_thread = threading.Thread(target=_serve_ftp, name="oss-cdr-ftp", daemon=True)
        self._ftp_thread.start()

        listen_task = asyncio.create_task(self._listen_settings(), name="ftp-settings-listen")
        try:
            await self._stop_event.wait()
        finally:
            listen_task.cancel()
            with suppress(asyncio.CancelledError):
                await listen_task
            if self._ftp_server is not None:
                # Schedule close_all() on pyftpdlib's own ioloop thread to avoid cross-thread socket_map races.
                ioloop = getattr(self._ftp_server, "ioloop", None)
                if ioloop is not None and self._ftp_thread is not None and self._ftp_thread.is_alive():
                    with suppress(Exception):
                        ioloop.call_later(0, self._ftp_server.close_all)
                else:
                    with suppress(Exception):
                        self._ftp_server.close_all()
            if self._ftp_thread is not None:
                self._ftp_thread.join(timeout=5.0)
                if self._ftp_thread.is_alive() and self._ftp_server is not None:
                    with suppress(Exception):
                        self._ftp_server.close_all()
                    self._ftp_thread.join(timeout=2.0)
            if self._inflight_tasks:
                pending = list(self._inflight_tasks)
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(
                        asyncio.gather(*pending, return_exceptions=True),
                        timeout=10.0,
                    )
            await self.db.close()
            logger.info("Multi-account CDR FTP server stopped cleanly")
        if self._ftp_error is not None:
            raise self._ftp_error

    def request_stop(self) -> None:
        self._stop_event.set()


def main() -> None:
    svc = MultiAccountFtpService()
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, svc.request_stop)
    try:
        loop.run_until_complete(svc.run())
    finally:
        loop.close()


if __name__ == "__main__":
    main()
