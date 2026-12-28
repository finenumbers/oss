from __future__ import annotations

import stat
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, AsyncIterator

import asyncssh
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.core.block_contract import CollectorContext
from app.core.settings_store import SettingsValidationError, get_group_settings_raw
from app.main import create_app
from blocks.smg_cdr.config import SMG_CDR_GROUP_ID
from blocks.smg_parking.collector import collect_smg_parking_logs, read_parking_delta_from_sftp
from blocks.smg_parking.config import (
    ALLOWED_SFTP_OPEN_MODE,
    SMG_PARKING_BLOCK_ID,
    ParkingSshConfig,
    check_smg_parking_ssh_connection,
    parse_parking_ssh_key,
    parse_parking_ssh_settings,
)
from tests.conftest import bypass_auth_for_test


def _generate_encrypted_ed25519_key(passphrase: str) -> str:
    key = asyncssh.generate_private_key("ssh-ed25519")
    return key.export_private_key(format_name="openssh", passphrase=passphrase).decode("ascii")


@dataclass
class _FakeAttrs:
    size: int
    mtime: float
    permissions: int = stat.S_IFREG | 0o644


class _ReadOnlyFakeFileHandle:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0

    async def __aenter__(self) -> "_ReadOnlyFakeFileHandle":
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None

    async def seek(self, offset: int) -> None:
        self._pos = max(0, int(offset))

    async def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            chunk = self._data[self._pos :]
            self._pos = len(self._data)
            return chunk
        chunk = self._data[self._pos : self._pos + size]
        self._pos += len(chunk)
        return chunk


class _StrictReadOnlyFakeSftp:
    """Fake SFTP client that fails immediately if any write/delete/non-rb operation is attempted."""

    def __init__(self, files: dict[str, bytes], *, mtime: float = 1798478400.0) -> None:
        self.files = files
        self.mtime = mtime
        self.calls: list[tuple[str, Any]] = []

    async def stat(self, path: str) -> _FakeAttrs:
        self.calls.append(("stat", path))
        if path not in self.files:
            raise asyncssh.SFTPNoSuchFile("No such file")
        return _FakeAttrs(size=len(self.files[path]), mtime=self.mtime)

    def open(self, path: str, mode: str = "r") -> _ReadOnlyFakeFileHandle:
        self.calls.append(("open", (path, mode)))
        assert mode == ALLOWED_SFTP_OPEN_MODE, f"Non read-only SFTP mode attempted: {mode!r}"
        if path not in self.files:
            raise asyncssh.SFTPNoSuchFile("No such file")
        return _ReadOnlyFakeFileHandle(self.files[path])

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"Forbidden SFTP method called on read-only Parking client: {name!r}")


@pytest_asyncio.fixture
async def smg_parking_client() -> AsyncIterator[tuple[Any, AsyncClient]]:
    app = create_app(discover_blocks=True)
    bypass_auth_for_test(app)
    async with app.router.lifespan_context(app):
        pool = app.state.db.require_pool()
        async with pool.acquire() as conn:
            await conn.execute("TRUNCATE block_smg_parking.log_entries RESTART IDENTITY")
            await conn.execute("DELETE FROM block_smg_parking.sync_cursor")
            await conn.execute(
                "DELETE FROM core.block_group_settings WHERE group_id = $1",
                SMG_CDR_GROUP_ID,
            )
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            try:
                yield app, client
            finally:
                async with pool.acquire() as conn:
                    await conn.execute("TRUNCATE block_smg_parking.log_entries RESTART IDENTITY")
                    await conn.execute("DELETE FROM block_smg_parking.sync_cursor")
                    await conn.execute(
                        "DELETE FROM core.block_group_settings WHERE group_id = $1",
                        SMG_CDR_GROUP_ID,
                    )


def test_parking_ssh_key_and_settings_validation() -> None:
    passphrase = "TestKeyPassphrase42!"
    key_pem = _generate_encrypted_ed25519_key(passphrase)

    # Valid encrypted OpenSSH key + passphrase parses in memory
    parsed_key = parse_parking_ssh_key(key_pem, passphrase)
    assert parsed_key is not None

    # Wrong passphrase fails cleanly without leaking passphrase in error text
    with pytest.raises(SettingsValidationError) as exc_wrong:
        parse_parking_ssh_key(key_pem, "WrongPass")
    assert "WrongPass" not in str(exc_wrong.value)

    # Full valid settings
    cfg = parse_parking_ssh_settings(
        {
            "parking_ssh_enabled": "true",
            "parking_ssh_host": "203.0.113.10",
            "parking_ssh_port": "2222",
            "parking_ssh_user": "parking_ro",
            "parking_ssh_private_key": key_pem,
            "parking_ssh_key_passphrase": passphrase,
            "parking_log_path": "/var/log/parking/antifraud.log",
        },
        strict=True,
    )
    assert cfg.enabled is True
    assert cfg.host == "203.0.113.10"
    assert cfg.port == 2222
    assert cfg.username == "parking_ro"
    assert cfg.log_path == "/var/log/parking/antifraud.log"

    # Relative path or traversal rejected
    with pytest.raises(SettingsValidationError):
        parse_parking_ssh_settings(
            {"parking_log_path": "var/log/parking.log"},
            strict=True,
        )
    with pytest.raises(SettingsValidationError):
        parse_parking_ssh_settings(
            {"parking_log_path": "/var/log/../etc/passwd"},
            strict=True,
        )

    # Enabled without required fields rejected
    with pytest.raises(SettingsValidationError):
        parse_parking_ssh_settings(
            {"parking_ssh_enabled": "true", "parking_ssh_host": "203.0.113.10"},
            strict=True,
        )


@pytest.mark.asyncio
async def test_parking_sftp_strictly_readonly_eof_init_incremental_partial_and_rotation() -> None:
    path = "/var/log/parking/antifraud.log"
    initial_content = (
        b"2026-12-28T10:00:00Z historical line 1\n"
        b"2026-12-28T10:00:01Z historical line 2\n"
    )
    sftp = _StrictReadOnlyFakeSftp({path: initial_content})

    # 1. First run initializes strictly at current EOF (UTC) — 0 historical lines imported
    res1 = await read_parking_delta_from_sftp(sftp, log_path=path, cursor=None)
    assert res1.initialized_only is True
    assert res1.rotated is False
    assert res1.lines == []
    assert res1.new_offset == len(initial_content)
    assert res1.head_len == len(initial_content)
    assert res1.head_sha256 is not None

    cursor = {
        "byte_offset": res1.new_offset,
        "head_len": res1.head_len,
        "head_sha256": res1.head_sha256,
        "line_count": res1.next_line_count,
    }

    # 2. Append 2 complete lines + 1 partial line (no trailing newline yet);
    #    file also grows past initial head_len — MUST NOT false-trigger logrotate!
    appended_complete = (
        b"2026-12-28T17:35:01Z call=A1 status=reject\n"
        b"2026-12-28T17:35:02Z call=A2 status=accept\n"
    )
    partial_fragment = b"2026-12-28T17:35:03Z call=A3 in_prog"
    sftp.files[path] = initial_content + appended_complete + partial_fragment

    res2 = await read_parking_delta_from_sftp(sftp, log_path=path, cursor=cursor)
    assert res2.initialized_only is False
    assert res2.rotated is False
    assert [ln for _, _, ln in res2.lines] == [
        "2026-12-28T17:35:01Z call=A1 status=reject",
        "2026-12-28T17:35:02Z call=A2 status=accept",
    ]
    assert [no for no, _, _ in res2.lines] == [1, 2]
    assert res2.new_offset == len(initial_content) + len(appended_complete)

    cursor = {
        "byte_offset": res2.new_offset,
        "head_len": res2.head_len,
        "head_sha256": res2.head_sha256,
        "line_count": res2.next_line_count,
    }

    # 3. Complete the partial line with newline -> read cleanly on next tick
    sftp.files[path] = sftp.files[path] + b"ress=done\n"
    res3 = await read_parking_delta_from_sftp(sftp, log_path=path, cursor=cursor)
    assert res3.rotated is False
    assert [ln for _, _, ln in res3.lines] == ["2026-12-28T17:35:03Z call=A3 in_progress=done"]
    assert res3.next_line_count == 3

    cursor = {
        "byte_offset": res3.new_offset,
        "head_len": res3.head_len,
        "head_sha256": res3.head_sha256,
        "line_count": res3.next_line_count,
    }

    # 4. Logrotate replaces file with brand-new content -> detected and read from offset 0
    rotated_content = b"2026-12-28T18:00:00Z rotated_file_first_line\n"
    sftp.files[path] = rotated_content
    res4 = await read_parking_delta_from_sftp(sftp, log_path=path, cursor=cursor)
    assert res4.rotated is True
    assert [ln for _, _, ln in res4.lines] == ["2026-12-28T18:00:00Z rotated_file_first_line"]
    assert res4.lines[0][0] == 1
    assert res4.lines[0][1] == 0

    # Verify strictly read-only SFTP calls (`stat` and `open(..., 'rb')` ONLY)
    assert all(op in ("stat", "open") for op, _ in sftp.calls)
    assert all(arg[1] == "rb" for op, arg in sftp.calls if op == "open")


@pytest.mark.asyncio
async def test_smg_parking_end_to_end_order_settings_security_collector_and_api(
    smg_parking_client: tuple[Any, AsyncClient],
) -> None:
    app, client = smg_parking_client
    pool = app.state.db.require_pool()

    # 1. Verify section order inside "Трафик SMG": Детализация -> Сырые данные -> Паркинг -> Syslog
    blocks_resp = await client.get("/api/blocks")
    assert blocks_resp.status_code == 200
    smg_blocks = [b["id"] for b in blocks_resp.json()["blocks"] if b["group_id"] == SMG_CDR_GROUP_ID]
    assert smg_blocks == ["smg_cdr_details", "smg_cdr_raw", "smg_parking", "smg_syslog"]

    # 2. Verify 1-minute default schedule and secret fields in settings
    passphrase = "ParkingSecretPass99!"
    key_pem = _generate_encrypted_ed25519_key(passphrase)
    log_path = "/var/log/parking/antifraud.log"

    save_resp = await client.put(
        f"/api/block-groups/{SMG_CDR_GROUP_ID}/settings",
        json={
            "values": {
                "parking_ssh_enabled": True,
                "parking_ssh_host": "203.0.113.10",
                "parking_ssh_port": 22,
                "parking_ssh_user": "parking_ro",
                "parking_ssh_private_key": key_pem,
                "parking_ssh_key_passphrase": passphrase,
                "parking_log_path": log_path,
            }
        },
    )
    assert save_resp.status_code == 200, save_resp.text
    body = save_resp.json()
    fields = {f["key"]: f for f in body["fields"]}
    assert fields["parking_ssh_private_key"]["type"] == "textarea"
    assert fields["parking_ssh_private_key"]["secret"] is True
    assert fields["parking_ssh_private_key"]["has_value"] is True
    assert fields["parking_ssh_private_key"]["value"] == ""
    assert fields["parking_ssh_key_passphrase"]["secret"] is True
    assert fields["parking_ssh_key_passphrase"]["has_value"] is True
    assert fields["parking_ssh_key_passphrase"]["value"] == ""

    parking_sched = next(s for s in body["schedules"] if s["block_id"] == SMG_PARKING_BLOCK_ID)
    assert parking_sched["interval_seconds"] == 60
    assert parking_sched["interval_minutes"] == 1

    # 3. Security (C-2): changing SSH host in test-connection MUST NOT reuse stored private key/passphrase
    host_change_test = await client.post(
        f"/api/block-groups/{SMG_CDR_GROUP_ID}/settings/test-connection/smg_parking_ssh_selfcheck",
        json={
            "values": {"parking_ssh_host": "198.51.100.99"},
        },
    )
    assert host_change_test.status_code == 200
    assert host_change_test.json()["ok"] is False
    assert "Приватный SSH-ключ" in host_change_test.json()["message"]

    # 4. Read-only connection test succeeds with mocked SFTP
    fake_sftp = _StrictReadOnlyFakeSftp(
        {log_path: b"2026-12-28T17:00:00Z old_history_line\n"},
        mtime=datetime(2026, 12, 28, 17, 30, 0, tzinfo=timezone.utc).timestamp(),
    )

    @asynccontextmanager
    async def _fake_opener(cfg: ParkingSshConfig) -> AsyncIterator[_StrictReadOnlyFakeSftp]:
        assert cfg.host == "203.0.113.10"
        assert cfg.username == "parking_ro"
        yield fake_sftp

    raw_eff = await get_group_settings_raw(pool, SMG_CDR_GROUP_ID)
    conn_res = await check_smg_parking_ssh_connection(raw_eff, sftp_opener=_fake_opener)
    assert conn_res.ok is True
    assert conn_res.details["read_only"] is True
    assert "2026-12-28 17:30:00 UTC" in conn_res.message

    async def _noop_notify(_status: str = "ok", _err: str | None = None) -> None:
        return None

    # 5. Run collector: tick 1 initializes at EOF (0 rows, no historical backfill)
    ctx1 = CollectorContext(
        pool=pool,
        block_id=SMG_PARKING_BLOCK_ID,
        schema_name="block_smg_parking",
        notify_updated=_noop_notify,
    )
    cnt1 = await collect_smg_parking_logs(ctx1, sftp_opener=_fake_opener)
    assert cnt1 == 0
    assert ctx1.data_changed is False

    # Tick 2: new lines appended -> loaded verbatim into block_smg_parking.log_entries
    fake_sftp.files[log_path] += (
        b"2026-12-28T17:35:10Z parking_req src=79990001122 dst=74950002233 action=reject\n"
        b"2026-12-28T17:35:12Z parking_req src=79990003344 dst=74950005566 action=accept\n"
    )
    ctx2 = CollectorContext(
        pool=pool,
        block_id=SMG_PARKING_BLOCK_ID,
        schema_name="block_smg_parking",
        notify_updated=_noop_notify,
    )
    cnt2 = await collect_smg_parking_logs(ctx2, sftp_opener=_fake_opener)
    assert cnt2 == 2
    assert ctx2.data_changed is True

    # Tick 3: no new lines -> idempotent no-op
    ctx3 = CollectorContext(
        pool=pool,
        block_id=SMG_PARKING_BLOCK_ID,
        schema_name="block_smg_parking",
        notify_updated=_noop_notify,
    )
    cnt3 = await collect_smg_parking_logs(ctx3, sftp_opener=_fake_opener)
    assert cnt3 == 2
    assert ctx3.data_changed is False

    # 6. Verify table rows API, global search, and XLSX export
    rows_resp = await client.post(f"/api/blocks/{SMG_PARKING_BLOCK_ID}/rows", json={})
    assert rows_resp.status_code == 200
    rows = rows_resp.json()["rows"]
    assert len(rows) == 2
    assert "action=accept" in rows[0]["raw_line"]
    assert "action=reject" in rows[1]["raw_line"]
    assert rows[0]["source_file"] == log_path

    search_resp = await client.post(
        f"/api/blocks/{SMG_PARKING_BLOCK_ID}/rows",
        json={"global_search": "74950002233"},
    )
    assert search_resp.status_code == 200
    assert len(search_resp.json()["rows"]) == 1

    xlsx_resp = await client.post(f"/api/blocks/{SMG_PARKING_BLOCK_ID}/export/xlsx", json={})
    assert xlsx_resp.status_code == 200
    assert "spreadsheetml" in xlsx_resp.headers["content-type"]

    # 7. Clear stored private key cleanly via clear_keys
    clear_resp = await client.put(
        f"/api/block-groups/{SMG_CDR_GROUP_ID}/settings",
        json={
            "values": {"parking_ssh_enabled": False},
            "clear_keys": ["parking_ssh_private_key", "parking_ssh_key_passphrase"],
        },
    )
    assert clear_resp.status_code == 200
    cleared = {f["key"]: f for f in clear_resp.json()["fields"]}
    assert cleared["parking_ssh_private_key"]["has_value"] is False
    assert cleared["parking_ssh_key_passphrase"]["has_value"] is False
