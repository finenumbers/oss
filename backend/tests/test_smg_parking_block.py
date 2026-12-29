from __future__ import annotations

import json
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
from blocks.smg_cdr.config import SMG_CDR_GROUP_ID, SMG_SOURCES_SETTING_KEY
from blocks.smg_parking.collector import collect_smg_parking_logs, read_parking_delta_from_sftp
from blocks.smg_parking.config import (
    ALLOWED_SFTP_OPEN_MODE,
    SMG_PARKING_BLOCK_ID,
    ParkingSshConfig,
    check_smg_parking_ssh_connection,
    parse_parking_ssh_key,
    parse_parking_ssh_settings,
)
from blocks.smg_parking.parser import UNKNOWN_SMG_NODE_LABEL, parse_parking_packet
from tests.conftest import bypass_auth_for_test

_SYNTHETIC_PACKET_1 = (
    "Sun Dec 27 06:29:29 2026\n"
    "\tPacket-Type = Access-Request\n"
    "\tPacket-Src-IP-Address = 192.0.2.10\n"
    "\tPacket-Dst-IP-Address = 203.0.113.10\n"
    "\tPacket-Src-Port = 10371\n"
    "\tPacket-Dst-Port = 1812\n"
    '\tUser-Name = "74950001122"\n'
    '\tCalling-Station-Id = "79990001122"\n'
    '\tCalled-Station-Id = "74950001122"\n'
    "\tNAS-Port = 285214373\n"
    "\tNAS-Port-Type = Async\n"
    "\tFramed-IP-Address = 198.51.100.25\n"
    '\tAcct-Session-Id = "110006a5 6b30b045 5824d272 53a1fa34"\n'
    '\th323-conf-id = "110003f9 6b30b045 74ec25b3 3a1784e8"\n'
    '\th323-call-origin = "answer"\n'
    '\th323-call-type = "VoIP"\n'
    '\tEltex-AVPair = "numplan=0"\n'
    '\tCisco-AVPair = "xpgk-request-type=number"\n'
    '\tCisco-AVPair = "xpgk-src-number-in=79990001122"\n'
    '\tCisco-AVPair = "xpgk-dst-number-in=74950001122"\n'
    '\tCisco-AVPair = "xpgk-src-number-out=9990001122"\n'
    '\tCisco-AVPair = "xpgk-dst-number-out=4950001122"\n'
    '\tCisco-AVPair = "in-trunkgroup-label=10001_CityA_Op1"\n'
    '\tCisco-AVPair = "h323-remote-id=10002_CityA_RTU"\n'
    '\tCisco-AVPair = "out-trunkgroup-label=10002_CityA_RTU"\n'
    "\tNAS-IP-Address = 192.0.2.10\n"
    '\tCisco-AVPair = "h323-gw-address=192.0.2.10"\n'
    '\th323-gw-id = "192.0.2.10"\n'
    "\tTimestamp = 1798352969\n"
    "\n"
)

_SYNTHETIC_PACKET_2 = (
    "Sun Dec 27 06:29:56 2026\n"
    "\tPacket-Type = Access-Request\n"
    "\tPacket-Src-IP-Address = 192.0.2.20\n"
    "\tPacket-Dst-IP-Address = 203.0.113.10\n"
    "\tPacket-Src-Port = 10372\n"
    "\tPacket-Dst-Port = 1812\n"
    '\tUser-Name = "74950003344"\n'
    '\tCalling-Station-Id = "79990003344"\n'
    '\tCalled-Station-Id = "74950003344"\n'
    "\tNAS-Port = 285214374\n"
    "\tNAS-Port-Type = Async\n"
    '\tAcct-Session-Id = "110006a6 6b30b060 71e1f954 701a27cd"\n'
    '\th323-conf-id = "110003fa 6b30b060 67aea717 3f97dd1b"\n'
    '\th323-call-origin = "originate"\n'
    '\th323-call-type = "VoIP"\n'
    '\tEltex-AVPair = "numplan=0"\n'
    '\tCisco-AVPair = "xpgk-request-type=number"\n'
    '\tCisco-AVPair = "xpgk-src-number-in=79990003344"\n'
    '\tCisco-AVPair = "xpgk-dst-number-in=74950003344"\n'
    '\tCisco-AVPair = "xpgk-src-number-out=79990003344"\n'
    '\tCisco-AVPair = "xpgk-dst-number-out=74950003344"\n'
    '\tCisco-AVPair = "in-trunkgroup-label=10003_CityB_RTU"\n'
    '\tCisco-AVPair = "h323-remote-id=10004_CityB_Op2"\n'
    '\tCisco-AVPair = "out-trunkgroup-label=10004_CityB_Op2"\n'
    "\tNAS-IP-Address = 192.0.2.20\n"
    '\tCisco-AVPair = "h323-gw-address=192.0.2.20"\n'
    '\th323-gw-id = "192.0.2.20"\n'
    "\tTimestamp = 1798352996\n"
    "\n"
)

_SYNTHETIC_PACKET_3 = (
    "Mon Dec 28 10:26:07 2026\n"
    "\tPacket-Type = Access-Request\n"
    "\tPacket-Src-IP-Address = 192.0.2.10\n"
    "\tPacket-Dst-IP-Address = 203.0.113.10\n"
    "\tPacket-Src-Port = 10375\n"
    "\tPacket-Dst-Port = 1812\n"
    '\tCalling-Station-Id = "79990005566"\n'
    '\tCalled-Station-Id = "74950005566"\n'
    '\th323-conf-id = "110003fb 6b30b070 11112222 33334444"\n'
    '\th323-call-origin = "answer"\n'
    '\tCisco-AVPair = "in-trunkgroup-label=10001_CityA_Op1"\n'
    '\tCisco-AVPair = "out-trunkgroup-label=10002_CityA_RTU"\n'
    "\tTimestamp = 1798453567\n"
    "\n"
)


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
            await conn.execute("DELETE FROM block_smg_cdr.sources")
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
                    await conn.execute("DELETE FROM block_smg_cdr.sources")
                    await conn.execute(
                        "DELETE FROM core.block_group_settings WHERE group_id = $1",
                        SMG_CDR_GROUP_ID,
                    )


def test_parking_ssh_key_and_settings_validation() -> None:
    passphrase = "TestKeyPassphrase42!"
    key_pem = _generate_encrypted_ed25519_key(passphrase)

    parsed_key = parse_parking_ssh_key(key_pem, passphrase)
    assert parsed_key is not None

    with pytest.raises(SettingsValidationError) as exc_wrong:
        parse_parking_ssh_key(key_pem, "WrongPass")
    assert "WrongPass" not in str(exc_wrong.value)

    cfg = parse_parking_ssh_settings(
        {
            "parking_ssh_enabled": "true",
            "parking_ssh_host": "203.0.113.10",
            "parking_ssh_port": "2222",
            "parking_ssh_user": "parking_ro",
            "parking_ssh_private_key": key_pem,
            "parking_ssh_key_passphrase": passphrase,
            "parking_log_path": "/var/log/freeradius/calls.log",
        },
        strict=True,
    )
    assert cfg.enabled is True
    assert cfg.host == "203.0.113.10"
    assert cfg.port == 2222
    assert cfg.username == "parking_ro"
    assert cfg.log_path == "/var/log/freeradius/calls.log"

    with pytest.raises(SettingsValidationError):
        parse_parking_ssh_settings({"parking_log_path": "var/log/calls.log"}, strict=True)
    with pytest.raises(SettingsValidationError):
        parse_parking_ssh_settings({"parking_log_path": "/var/log/../etc/passwd"}, strict=True)
    with pytest.raises(SettingsValidationError):
        parse_parking_ssh_settings(
            {"parking_ssh_enabled": "true", "parking_ssh_host": "203.0.113.10"},
            strict=True,
        )


def test_parse_freeradius_detail_packet_fields_and_attributes() -> None:
    parsed = parse_parking_packet(_SYNTHETIC_PACKET_1)
    assert parsed.packet_time_utc == datetime(2026, 12, 27, 6, 29, 29, tzinfo=timezone.utc)
    assert parsed.packet_type == "Access-Request"
    assert parsed.src_ip == "192.0.2.10"
    assert parsed.dst_ip == "203.0.113.10"
    assert parsed.src_port == 10371
    assert parsed.dst_port == 1812
    assert parsed.user_name == "74950001122"
    assert parsed.calling_station_id == "79990001122"
    assert parsed.called_station_id == "74950001122"
    assert parsed.src_number_in == "79990001122"
    assert parsed.dst_number_in == "74950001122"
    assert parsed.src_number_out == "9990001122"
    assert parsed.dst_number_out == "4950001122"
    assert parsed.in_trunk == "10001_CityA_Op1"
    assert parsed.out_trunk == "10002_CityA_RTU"
    assert parsed.remote_id == "10002_CityA_RTU"
    assert parsed.call_origin == "answer"
    assert parsed.call_type == "VoIP"
    assert parsed.request_type == "number"
    assert parsed.nas_ip_address == "192.0.2.10"
    assert parsed.nas_port == "285214373"
    assert parsed.nas_port_type == "Async"
    assert parsed.framed_ip_address == "198.51.100.25"
    assert parsed.acct_session_id == "110006a5 6b30b045 5824d272 53a1fa34"
    assert parsed.h323_conf_id == "110003f9 6b30b045 74ec25b3 3a1784e8"
    assert parsed.h323_gw_id == "192.0.2.10"
    assert parsed.h323_gw_address == "192.0.2.10"
    assert parsed.eltex_avpair == "numplan=0"
    assert parsed.unix_timestamp == 1798352969
    assert len(parsed.attributes) == 28
    cisco_entries = [a for a in parsed.attributes if a["key"] == "Cisco-AVPair"]
    assert len(cisco_entries) == 9
    assert any(
        a.get("avpair_key") == "in-trunkgroup-label" and a.get("avpair_value") == "10001_CityA_Op1"
        for a in cisco_entries
    )


@pytest.mark.asyncio
async def test_parking_sftp_strictly_readonly_eof_init_block_framing_partial_and_rotation() -> None:
    path = "/var/log/freeradius/calls.log"
    initial_content = _SYNTHETIC_PACKET_1.encode("utf-8")
    sftp = _StrictReadOnlyFakeSftp({path: initial_content})

    # 1. First run initializes strictly at current EOF (UTC) — 0 historical packets imported
    res1 = await read_parking_delta_from_sftp(sftp, log_path=path, cursor=None)
    assert res1.initialized_only is True
    assert res1.rotated is False
    assert res1.packets == []
    assert res1.new_offset == len(initial_content)
    assert res1.head_len == len(initial_content)
    assert res1.head_sha256 is not None

    cursor = {
        "byte_offset": res1.new_offset,
        "head_len": res1.head_len,
        "head_sha256": res1.head_sha256,
        "line_count": res1.next_packet_count,
    }

    # 2. Append 1 complete packet + 1 half-flushed packet (lines end with \n, but NO trailing blank line yet)
    pkt2_bytes = _SYNTHETIC_PACKET_2.encode("utf-8")
    pkt3_bytes = _SYNTHETIC_PACKET_3.encode("utf-8")
    pkt3_half = pkt3_bytes[:120]
    sftp.files[path] = initial_content + pkt2_bytes + pkt3_half

    res2 = await read_parking_delta_from_sftp(sftp, log_path=path, cursor=cursor)
    assert res2.initialized_only is False
    assert res2.rotated is False
    assert len(res2.packets) == 1
    assert res2.packets[0][0] == 1
    assert res2.packets[0][1] == len(initial_content)
    assert "110003fa 6b30b060 67aea717 3f97dd1b" in res2.packets[0][2]
    assert res2.new_offset == len(initial_content) + len(pkt2_bytes)

    cursor = {
        "byte_offset": res2.new_offset,
        "head_len": res2.head_len,
        "head_sha256": res2.head_sha256,
        "line_count": res2.next_packet_count,
    }

    # 3. Finish flushing packet 3 -> read atomically on next tick
    sftp.files[path] = initial_content + pkt2_bytes + pkt3_bytes
    res3 = await read_parking_delta_from_sftp(sftp, log_path=path, cursor=cursor)
    assert res3.rotated is False
    assert len(res3.packets) == 1
    assert res3.packets[0][0] == 2
    assert "79990005566" in res3.packets[0][2]
    assert res3.next_packet_count == 2

    cursor = {
        "byte_offset": res3.new_offset,
        "head_len": res3.head_len,
        "head_sha256": res3.head_sha256,
        "line_count": res3.next_packet_count,
    }

    # 4. Logrotate replaces file with a brand-new packet -> detected and read from offset 0
    sftp.files[path] = pkt3_bytes
    res4 = await read_parking_delta_from_sftp(sftp, log_path=path, cursor=cursor)
    assert res4.rotated is True
    assert len(res4.packets) == 1
    assert res4.packets[0][0] == 1
    assert res4.packets[0][1] == 0

    # Verify strictly read-only SFTP calls (`stat` and `open(..., 'rb')` ONLY)
    assert all(op in ("stat", "open") for op, _ in sftp.calls)
    assert all(arg[1] == "rb" for op, arg in sftp.calls if op == "open")


@pytest.mark.asyncio
async def test_smg_parking_end_to_end_structured_packets_node_sync_and_detail_api(
    smg_parking_client: tuple[Any, AsyncClient],
) -> None:
    app, client = smg_parking_client
    pool = app.state.db.require_pool()

    # 1. Verify section order inside "Трафик SMG"
    blocks_resp = await client.get("/api/blocks")
    assert blocks_resp.status_code == 200
    smg_blocks = [b["id"] for b in blocks_resp.json()["blocks"] if b["group_id"] == SMG_CDR_GROUP_ID]
    assert smg_blocks == ["smg_cdr_details", "smg_cdr_raw", "smg_parking", "smg_syslog"]

    # 2. Save SSH settings + one SMG gateway (192.0.2.10 -> CityA, Asia/Yakutsk)
    passphrase = "ParkingSecretPass99!"
    key_pem = _generate_encrypted_ed25519_key(passphrase)
    log_path = "/var/log/freeradius/calls.log"
    initial_sources = [
        {
            "node_name": "Город А",
            "address": "192.0.2.10",
            "marker": "SMG-CITY-A",
            "timezone": "Asia/Yakutsk",
        }
    ]

    save_resp = await client.put(
        f"/api/block-groups/{SMG_CDR_GROUP_ID}/settings",
        json={
            "values": {
                SMG_SOURCES_SETTING_KEY: json.dumps(initial_sources, ensure_ascii=False),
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
        json={"values": {"parking_ssh_host": "198.51.100.99"}},
    )
    assert host_change_test.status_code == 200
    assert host_change_test.json()["ok"] is False
    assert "Приватный SSH-ключ" in host_change_test.json()["message"]

    # 4. Read-only connection test succeeds with mocked SFTP
    fake_sftp = _StrictReadOnlyFakeSftp(
        {log_path: _SYNTHETIC_PACKET_3.encode("utf-8")},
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

    # 5. Tick 1 initializes at EOF (0 rows, no historical backfill)
    ctx1 = CollectorContext(
        pool=pool,
        block_id=SMG_PARKING_BLOCK_ID,
        schema_name="block_smg_parking",
        notify_updated=_noop_notify,
    )
    assert await collect_smg_parking_logs(ctx1, sftp_opener=_fake_opener) == 0
    assert ctx1.data_changed is False

    # Tick 2: append 2 new FreeRADIUS detail packets (1 known SMG node, 1 not yet configured)
    fake_sftp.files[log_path] += (_SYNTHETIC_PACKET_1 + _SYNTHETIC_PACKET_2).encode("utf-8")
    ctx2 = CollectorContext(
        pool=pool,
        block_id=SMG_PARKING_BLOCK_ID,
        schema_name="block_smg_parking",
        notify_updated=_noop_notify,
    )
    assert await collect_smg_parking_logs(ctx2, sftp_opener=_fake_opener) == 2
    assert ctx2.data_changed is True

    # Tick 3: idempotent no-op when no new bytes arrived
    ctx3 = CollectorContext(
        pool=pool,
        block_id=SMG_PARKING_BLOCK_ID,
        schema_name="block_smg_parking",
        notify_updated=_noop_notify,
    )
    assert await collect_smg_parking_logs(ctx3, sftp_opener=_fake_opener) == 2
    assert ctx3.data_changed is False

    # 6. Verify structured table rows API (sorted by packet_time_utc DESC)
    rows_resp = await client.post(f"/api/blocks/{SMG_PARKING_BLOCK_ID}/rows", json={})
    assert rows_resp.status_code == 200
    rows = rows_resp.json()["rows"]
    assert len(rows) == 2

    # Newer packet (#2) first: node not configured yet -> "Неизвестный"
    assert rows[0]["smg_node_name"] == UNKNOWN_SMG_NODE_LABEL
    assert rows[0]["packet_type"] == "Access-Request"
    assert rows[0]["calling_station_id"] == "79990003344"
    assert rows[0]["called_station_id"] == "74950003344"
    assert rows[0]["in_trunk"] == "10003_CityB_RTU"
    assert rows[0]["out_trunk"] == "10004_CityB_Op2"
    assert rows[0]["call_origin"] == "originate"
    assert rows[0]["src_ip"] == "192.0.2.20"

    # Older packet (#1) second: matched to "Город А"
    assert rows[1]["smg_node_name"] == "Город А"
    assert rows[1]["calling_station_id"] == "79990001122"
    assert rows[1]["src_number_out"] == "9990001122"
    assert rows[1]["dst_number_out"] == "4950001122"
    assert rows[1]["in_trunk"] == "10001_CityA_Op1"
    assert rows[1]["out_trunk"] == "10002_CityA_RTU"
    assert rows[1]["h323_conf_id"] == "110003f9 6b30b045 74ec25b3 3a1784e8"

    # 7. Verify packet detail API (verbatim raw packet, all attributes, local SMG timezone)
    pkt1_id = rows[1]["id"]
    detail_resp = await client.get(f"/api/smg-parking/packets/{pkt1_id}")
    assert detail_resp.status_code == 200, detail_resp.text
    detail = detail_resp.json()
    assert detail["smg_node_name"] == "Город А"
    assert detail["smg_timezone"] == "Asia/Yakutsk"
    # 06:29:29 UTC -> 15:29:29 Asia/Yakutsk (UTC+9)
    assert detail["packet_time_local"] == "2026-12-27 15:29:29"
    assert detail["framed_ip_address"] == "198.51.100.25"
    assert detail["eltex_avpair"] == "numplan=0"
    assert len(detail["attributes"]) == 28
    assert 'Calling-Station-Id = "79990001122"' in detail["raw_packet"]
    assert "Timestamp = 1798352969" in detail["raw_packet"]

    missing_resp = await client.get("/api/smg-parking/packets/999999")
    assert missing_resp.status_code == 404

    # 8. Add second SMG gateway (192.0.2.20 -> Город Б) -> existing Parking row updates automatically!
    updated_sources = [
        *initial_sources,
        {
            "node_name": "Город Б",
            "address": "192.0.2.20",
            "marker": "SMG-CITY-B",
            "timezone": "Asia/Novosibirsk",
        },
    ]
    save2_resp = await client.put(
        f"/api/block-groups/{SMG_CDR_GROUP_ID}/settings",
        json={"values": {SMG_SOURCES_SETTING_KEY: json.dumps(updated_sources, ensure_ascii=False)}},
    )
    assert save2_resp.status_code == 200, save2_resp.text

    rows_after = (await client.post(f"/api/blocks/{SMG_PARKING_BLOCK_ID}/rows", json={})).json()["rows"]
    assert rows_after[0]["smg_node_name"] == "Город Б"
    assert rows_after[1]["smg_node_name"] == "Город А"

    # 8b. Verify SQL refresh falls back to `nas_ip_address` when `src_ip` is an unconfigured NAT IP
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE block_smg_parking.log_entries
            SET src_ip = '10.255.255.1', smg_node_name = $1, smg_source_marker = NULL
            WHERE id = $2
            """,
            UNKNOWN_SMG_NODE_LABEL,
            pkt1_id,
        )
        from blocks.smg_parking.collector import refresh_smg_parking_nodes_in_tx

        async with conn.transaction():
            rematched = await refresh_smg_parking_nodes_in_tx(conn)
        assert rematched == 1
        row_nat = await conn.fetchrow(
            "SELECT smg_node_name, smg_source_marker FROM block_smg_parking.log_entries WHERE id = $1",
            pkt1_id,
        )
        assert row_nat["smg_node_name"] == "Город А"
        assert row_nat["smg_source_marker"] == "SMG-CITY-A"

    # 9. Verify global search and XLSX export
    search_resp = await client.post(
        f"/api/blocks/{SMG_PARKING_BLOCK_ID}/rows",
        json={"global_search": "110003f9 6b30b045"},
    )
    assert search_resp.status_code == 200
    assert len(search_resp.json()["rows"]) == 1

    xlsx_resp = await client.post(f"/api/blocks/{SMG_PARKING_BLOCK_ID}/export/xlsx", json={})
    assert xlsx_resp.status_code == 200
    assert "spreadsheetml" in xlsx_resp.headers["content-type"]

    # 10. Clear stored private key cleanly via clear_keys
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
