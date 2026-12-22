"""Backward-compatible entrypoint & single-account adapter over `app.core.ftp_receiver`."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from pyftpdlib.servers import FTPServer

from app.core.ftp_receiver import (
    BruteForceGuard,
    FTP_UPLOAD_PERMS,
    FtpAccountSpec,
    MultiAccountFtpStore,
    create_multi_account_ftp_server,
    main,
)
from blocks.rtu_cdr.ftp_config import FtpRuntimeConfig, RTU_CDR_GROUP_ID
from blocks.rtu_cdr.ingest import register_received_file

OnFileCallback = Callable[[Path, str, str | None], None]


def _default_rtu_spec() -> FtpAccountSpec:
    return FtpAccountSpec(
        account_id=RTU_CDR_GROUP_ID,
        group_id=RTU_CDR_GROUP_ID,
        worker_block_id="rtu_cdr_raw",
        register_file_fn=register_received_file,
        spool_subdir="",
        welcome_label="RTU CDR",
    )


class FtpConfigStore:
    """Thin single-account adapter around `MultiAccountFtpStore` for legacy tests/callers."""

    def __init__(self, initial: FtpRuntimeConfig, ftp_root: Path) -> None:
        self._spec = _default_rtu_spec()
        spool_dir = ftp_root.parent if ftp_root.name == "ftp_root" else ftp_root
        self._multi_store = MultiAccountFtpStore(spool_dir)
        self._ftp_root = spool_dir / "ftp_root"
        self._multi_store.update_account(self._spec, initial)

    @property
    def ftp_root(self) -> Path:
        return self._ftp_root

    @property
    def multi_store(self) -> MultiAccountFtpStore:
        return self._multi_store

    def get(self) -> FtpRuntimeConfig:
        binding = self._multi_store.get(self._spec.account_id)
        assert binding is not None
        return binding.config

    def get_pasv_ipv4(self) -> str | None:
        return self._multi_store.get_pasv_ipv4()

    def update(self, cfg: FtpRuntimeConfig) -> None:
        self._multi_store.update_account(self._spec, cfg)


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
    del spool_dir  # resolved via config_store.multi_store

    def _on_account_file(_account_id: str, path: Path, filename: str, remote_ip: str | None) -> None:
        on_completed_file(path, filename, remote_ip)

    return create_multi_account_ftp_server(
        bind_host=bind_host,
        bind_port=bind_port,
        store=config_store.multi_store,
        pasv_min=pasv_min,
        pasv_max=pasv_max,
        max_file_bytes=max_file_bytes,
        on_completed_file=_on_account_file,
        brute_force=brute_force,
        internal_ips_provider=internal_ips_provider,
    )


__all__ = [
    "BruteForceGuard",
    "FTP_UPLOAD_PERMS",
    "FtpConfigStore",
    "OnFileCallback",
    "create_ftp_server",
    "main",
]


if __name__ == "__main__":
    main()
