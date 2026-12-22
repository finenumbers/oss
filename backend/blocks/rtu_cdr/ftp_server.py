from __future__ import annotations

import asyncio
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
from pathlib import Path
from typing import Any, Callable

import asyncpg
from pyftpdlib.authorizers import AuthenticationFailed, DummyAuthorizer
from pyftpdlib.handlers import FTPHandler
from pyftpdlib.servers import FTPServer

from app.config import settings
from app.core.settings_store import get_group_settings_raw
from app.db import Database, WORKER_COMMAND_CHANNEL
from blocks.rtu_cdr.ftp_config import (
    FtpRuntimeConfig,
    RTU_CDR_GROUP_ID,
    parse_ftp_runtime_settings,
    resolve_ipv4_for_pasv,
)
from blocks.rtu_cdr.ingest import (
    archive_incoming_file,
    compute_file_sha256,
    is_temporary_upload_name,
    register_received_file,
)

logger = logging.getLogger("oss.rtu_cdr.ftp")

# Permissions granted to the RTU upload user:
# e=CWD, l=LIST/NLST/STAT/SIZE, m=MKD, f=RNFR/RNTO, w=STOR, a=APPE
# Explicitly NO read/download ('r') and NO delete ('d').
FTP_UPLOAD_PERMS = "elmfwa"

_BRUTE_FORCE_WINDOW_SECONDS = 300.0
_BRUTE_FORCE_MAX_FAILURES = 5
_BRUTE_FORCE_BAN_SECONDS = 600.0


def _resolve_internal_selfcheck_ips() -> frozenset[str]:
    ips: set[str] = {"127.0.0.1", "::1"}
    for host_name in ("backend", "localhost"):
        try:
            for _fam, _st, _pr, _cn, sockaddr in socket.getaddrinfo(host_name, None):
                addr = str(sockaddr[0]).split("%", 1)[0]
                if addr:
                    ips.add(addr)
        except OSError:
            pass
    return frozenset(ips)


def _ip_matches_networks(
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
    """Thread-safe per-IP failed-login tracker."""

    def __init__(
        self,
        *,
        max_failures: int = _BRUTE_FORCE_MAX_FAILURES,
        window_seconds: float = _BRUTE_FORCE_WINDOW_SECONDS,
        ban_seconds: float = _BRUTE_FORCE_BAN_SECONDS,
    ) -> None:
        self._max_failures = max_failures
        self._window = window_seconds
        self._ban = ban_seconds
        self._lock = threading.Lock()
        self._failures: dict[str, deque[float]] = {}
        self._banned_until: dict[str, float] = {}

    def is_banned(self, ip: str) -> bool:
        now = time.monotonic()
        with self._lock:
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
            dq = self._failures.setdefault(ip, deque())
            cutoff = now - self._window
            while dq and dq[0] < cutoff:
                dq.popleft()
            dq.append(now)
            if len(dq) >= self._max_failures:
                self._banned_until[ip] = now + self._ban
                dq.clear()
                return True
            return False

    def record_success(self, ip: str) -> None:
        with self._lock:
            self._failures.pop(ip, None)
            self._banned_until.pop(ip, None)


class FtpConfigStore:
    """Thread-safe holder of live FTP receiver settings synchronized from PostgreSQL."""

    def __init__(self, initial: FtpRuntimeConfig, ftp_root: Path) -> None:
        self._lock = threading.RLock()
        self._config = initial
        self._ftp_root = ftp_root
        self._pasv_ipv4: str | None = resolve_ipv4_for_pasv(initial.passive_host)
        self._ensure_upload_dir(initial.upload_dir)

    def _ensure_upload_dir(self, upload_dir: str) -> None:
        self._ftp_root.mkdir(parents=True, exist_ok=True)
        rel = upload_dir.lstrip("/")
        if rel:
            target = (self._ftp_root / rel).resolve()
            if str(target).startswith(str(self._ftp_root.resolve())):
                target.mkdir(parents=True, exist_ok=True)

    @property
    def ftp_root(self) -> Path:
        return self._ftp_root

    def get(self) -> FtpRuntimeConfig:
        with self._lock:
            return self._config

    def get_pasv_ipv4(self) -> str | None:
        with self._lock:
            return self._pasv_ipv4

    def update(self, cfg: FtpRuntimeConfig) -> None:
        pasv_ip = resolve_ipv4_for_pasv(cfg.passive_host)
        with self._lock:
            self._config = cfg
            self._pasv_ipv4 = pasv_ip
            self._ensure_upload_dir(cfg.upload_dir)


class OssFtpAuthorizer(DummyAuthorizer):
    """Dynamic DB-backed authorizer with constant-time credential verification and no anonymous access."""

    def __init__(self, config_store: FtpConfigStore) -> None:
        super().__init__()
        self._store = config_store

    def validate_authentication(self, username: str, password: str, handler: Any) -> None:
        cfg = self._store.get()
        if not cfg.enabled:
            raise AuthenticationFailed("FTP upload receiver is disabled.")
        if not cfg.login or not cfg.password:
            raise AuthenticationFailed("FTP credentials are not configured.")
        if username.strip().lower() == "anonymous":
            raise AuthenticationFailed("Anonymous access is forbidden.")
        user_ok = hmac.compare_digest(username.encode("utf-8"), cfg.login.encode("utf-8"))
        pass_ok = hmac.compare_digest(password.encode("utf-8"), cfg.password.encode("utf-8"))
        if not (user_ok and pass_ok):
            raise AuthenticationFailed("Invalid credentials.")

    def has_user(self, username: str) -> bool:
        cfg = self._store.get()
        return bool(cfg.enabled and cfg.login and hmac.compare_digest(username, cfg.login))

    def get_home_dir(self, username: str) -> str:
        return str(self._store.ftp_root.resolve())

    def get_perms(self, username: str) -> str:
        return FTP_UPLOAD_PERMS

    def has_perm(self, username: str, perm: str, path: str | None = None) -> bool:
        return perm in FTP_UPLOAD_PERMS

    def get_msg_login(self, username: str) -> str:
        return "Finenumbers OSS RTU CDR FTP ready."

    def get_msg_quit(self, username: str) -> str:
        return "Goodbye."

    def impersonate_user(self, username: str, password: str) -> None:
        return None

    def terminate_impersonation(self, username: str) -> None:
        return None


OnFileCallback = Callable[[Path, str, str | None], None]


def build_ftp_handler_class(
    *,
    config_store: FtpConfigStore,
    authorizer: OssFtpAuthorizer,
    spool_dir: Path,
    pasv_min: int,
    pasv_max: int,
    max_file_bytes: int,
    on_completed_file: OnFileCallback,
    brute_force: BruteForceGuard | None = None,
    internal_ips_provider: Callable[[], frozenset[str]] | None = None,
) -> type[FTPHandler]:
    bf_guard = brute_force or BruteForceGuard()
    get_internal_ips = internal_ips_provider or _resolve_internal_selfcheck_ips

    class OssFtpHandler(FTPHandler):
        banner = "220 Finenumbers OSS RTU CDR FTP Server ready."
        permit_foreign_addresses = False
        timeout = 180

        def __init__(self, conn: Any, server: Any, ioloop: Any = None) -> None:
            # Refresh dynamic PASV masquerade_address for each incoming connection
            self.masquerade_address = config_store.get_pasv_ipv4()
            super().__init__(conn, server, ioloop=ioloop)

        def _is_internal_ip(self, ip: str) -> bool:
            return ip in get_internal_ips()

        def on_connect(self) -> None:
            remote_ip = getattr(self, "remote_ip", "") or ""
            cfg = config_store.get()
            if not self._is_internal_ip(remote_ip):
                if bf_guard.is_banned(remote_ip):
                    logger.warning("Rejected banned FTP client IP %s", remote_ip)
                    self.respond("421 Too many failed login attempts. Try again later.")
                    self.close_when_done()
                    return
                if cfg.allowed_networks and not _ip_matches_networks(remote_ip, cfg.allowed_networks):
                    logger.warning("Rejected non-allowlisted FTP client IP %s", remote_ip)
                    self.respond("421 Client IP is not allowed.")
                    self.close_when_done()
                    return

        def on_login(self, username: str) -> None:
            remote_ip = getattr(self, "remote_ip", "") or ""
            bf_guard.record_success(remote_ip)
            logger.info("FTP login accepted for user=%r from %s", username, remote_ip)

        def on_login_failed(self, username: str, password: str) -> None:
            remote_ip = getattr(self, "remote_ip", "") or ""
            if not self._is_internal_ip(remote_ip):
                banned = bf_guard.record_failure(remote_ip)
                if banned:
                    logger.warning("Temporarily banned FTP IP %s after repeated failed logins", remote_ip)
            logger.warning("FTP login failed for user=%r from %s", username, remote_ip)

        def _finalize_uploaded_file(self, file_path_str: str) -> None:
            path = Path(file_path_str)
            if not path.is_file():
                return
            filename = path.name
            if is_temporary_upload_name(filename):
                logger.debug("Deferring temporary upload file %s until RNTO", filename)
                return
            try:
                size = path.stat().st_size
            except OSError:
                return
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
            remote_ip = getattr(self, "remote_ip", None)
            on_completed_file(path, filename, remote_ip)

        def on_file_received(self, file: str) -> None:
            self._finalize_uploaded_file(file)

        def on_incomplete_file_received(self, file: str) -> None:
            logger.warning("Removing incomplete FTP upload: %s", file)
            with suppress(OSError):
                os.unlink(file)

        def ftp_RNTO(self, path: str) -> Any:
            # Handle atomic upload pattern (STOR file.tmp -> RNTO file.csv)
            result = super().ftp_RNTO(path)
            if os.path.isfile(path):
                self._finalize_uploaded_file(path)
            return result

    OssFtpHandler.authorizer = authorizer
    OssFtpHandler.passive_ports = range(pasv_min, pasv_max + 1)
    return OssFtpHandler


def create_ftp_server(
    *,
    bind_host: str,
    bind_port: int,
    config_store: FtpConfigStore,
    spool_dir: Path,
    pasv_min: int,
    pasv_max: int,
    max_file_bytes: int,
    on_completed_file: OnFileCallback,
    brute_force: BruteForceGuard | None = None,
    internal_ips_provider: Callable[[], frozenset[str]] | None = None,
) -> FTPServer:
    authorizer = OssFtpAuthorizer(config_store)
    handler_cls = build_ftp_handler_class(
        config_store=config_store,
        authorizer=authorizer,
        spool_dir=spool_dir,
        pasv_min=pasv_min,
        pasv_max=pasv_max,
        max_file_bytes=max_file_bytes,
        on_completed_file=on_completed_file,
        brute_force=brute_force,
        internal_ips_provider=internal_ips_provider,
    )
    server = FTPServer((bind_host, bind_port), handler_cls)
    server.max_cons = 32
    server.max_cons_per_ip = 8
    return server


class RtuCdrFtpService:
    """Async DB bridge + pyftpdlib FTP receiver running as a standalone service."""

    def __init__(self) -> None:
        self.db = Database(settings.database_url, command_timeout=30.0)
        self.spool_dir = Path(settings.oss_ftp_spool_dir)
        self.ftp_root = self.spool_dir / "ftp_root"
        self.incoming_dir = self.spool_dir / "incoming"
        self.spool_dir.mkdir(parents=True, exist_ok=True)
        self.ftp_root.mkdir(parents=True, exist_ok=True)
        self.incoming_dir.mkdir(parents=True, exist_ok=True)

        self._stop_event = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._config_store: FtpConfigStore | None = None
        self._ftp_server: FTPServer | None = None
        self._ftp_thread: threading.Thread | None = None

    async def _reload_config(self) -> None:
        pool = self.db.require_pool()
        raw = await get_group_settings_raw(pool, RTU_CDR_GROUP_ID)
        try:
            cfg = parse_ftp_runtime_settings(raw)
        except Exception:
            logger.exception("Invalid rtu_cdr FTP settings in DB; keeping previous runtime config")
            return
        prev_cfg = self._config_store.get() if self._config_store is not None else None
        if self._config_store is None:
            self._config_store = FtpConfigStore(cfg, self.ftp_root)
        else:
            self._config_store.update(cfg)
        if prev_cfg != cfg:
            logger.info(
                "Loaded RTU CDR FTP config: enabled=%s, login_set=%s, upload_dir=%s, allowed_ips=%d, pasv_host=%r",
                cfg.enabled,
                bool(cfg.login),
                cfg.upload_dir,
                len(cfg.allowed_networks),
                cfg.passive_host or "(auto)",
            )

    async def _persist_received_file(
        self,
        archived_path: Path,
        filename: str,
        remote_ip: str | None,
        size_bytes: int,
        sha256: str,
    ) -> None:
        pool = self.db.require_pool()
        file_id = await register_received_file(
            pool,
            filename=filename,
            spool_path=str(archived_path),
            remote_ip=remote_ip,
            size_bytes=size_bytes,
            sha256=sha256,
        )
        await self.db.enqueue_worker_command_ex("rtu_cdr_raw", "sync_now", {}, deduplicate=True)
        logger.info(
            "Registered FTP CDR file #%d (%s, %d bytes, ip=%s) and notified worker",
            file_id,
            filename,
            size_bytes,
            remote_ip,
        )

    def _handle_completed_file_from_ftp_thread(
        self,
        src_path: Path,
        filename: str,
        remote_ip: str | None,
    ) -> None:
        try:
            sha256, size_bytes = compute_file_sha256(src_path)
            archived_path = archive_incoming_file(src_path, self.spool_dir, filename)
        except Exception:
            logger.exception("Failed to archive uploaded CDR file %s", src_path)
            return

        loop = self._loop
        if loop is None or loop.is_closed():
            return

        fut = asyncio.run_coroutine_threadsafe(
            self._persist_received_file(archived_path, filename, remote_ip, size_bytes, sha256),
            loop,
        )
        try:
            fut.result(timeout=20.0)
        except Exception:
            logger.exception(
                "DB registration failed for %s; moving back to incoming/ for worker recovery",
                archived_path,
            )
            with suppress(Exception):
                fallback = self.incoming_dir / archived_path.name
                archived_path.replace(fallback)

    def _on_worker_notify(self, _conn: Any, _pid: int, _channel: str, payload: str) -> None:
        try:
            data = json.loads(payload) if payload else {}
        except json.JSONDecodeError:
            return
        if (
            isinstance(data, dict)
            and data.get("event") == "settings_updated"
            and data.get("group_id") in (RTU_CDR_GROUP_ID, None)
        ):
            if self._loop is not None and not self._loop.is_closed():
                self._loop.create_task(self._reload_config())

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
                await self._reload_config()
                while not self._stop_event.is_set():
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=30.0)
                        break
                    except asyncio.TimeoutError:
                        await self._reload_config()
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
        self._loop = asyncio.get_running_loop()
        await self.db.connect()
        await self._reload_config()
        assert self._config_store is not None

        self._ftp_server = create_ftp_server(
            bind_host=settings.oss_ftp_bind_host,
            bind_port=settings.oss_ftp_port,
            config_store=self._config_store,
            spool_dir=self.spool_dir,
            pasv_min=settings.oss_ftp_pasv_min,
            pasv_max=settings.oss_ftp_pasv_max,
            max_file_bytes=settings.oss_ftp_max_file_bytes,
            on_completed_file=self._handle_completed_file_from_ftp_thread,
        )

        def _serve_ftp() -> None:
            assert self._ftp_server is not None
            logger.info(
                "RTU CDR FTP server listening on %s:%d (PASV %d-%d)",
                settings.oss_ftp_bind_host,
                settings.oss_ftp_port,
                settings.oss_ftp_pasv_min,
                settings.oss_ftp_pasv_max,
            )
            self._ftp_server.serve_forever(timeout=1.0, blocking=True, handle_exit=False)

        self._ftp_thread = threading.Thread(target=_serve_ftp, name="rtu-cdr-ftp", daemon=True)
        self._ftp_thread.start()

        listen_task = asyncio.create_task(self._listen_settings(), name="ftp-settings-listen")
        try:
            await self._stop_event.wait()
        finally:
            listen_task.cancel()
            with suppress(asyncio.CancelledError):
                await listen_task
            if self._ftp_server is not None:
                self._ftp_server.close_all()
            if self._ftp_thread is not None:
                self._ftp_thread.join(timeout=5.0)
            await self.db.close()
            logger.info("RTU CDR FTP server stopped cleanly")

    def request_stop(self) -> None:
        self._stop_event.set()


def main() -> None:
    from app.core.ftp_receiver import main as run_multi_account_ftp

    run_multi_account_ftp()


if __name__ == "__main__":
    main()
