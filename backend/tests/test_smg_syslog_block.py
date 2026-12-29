from __future__ import annotations

import gzip
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.config import settings
from app.main import create_app
from blocks.smg_cdr.config import SMG_CDR_GROUP_ID
from blocks.smg_cdr.ingest import ingest_smg_file_record, register_received_file
from blocks.smg_cdr.schema import SMG_CDR_FIELDS
from blocks.smg_syslog.archive import (
    TenMinuteArchiveManager,
    build_archive_rel_path,
    compress_log_file_sync,
    resolve_archive_file_path,
)
from blocks.smg_syslog.config import (
    DEFAULT_SYSLOG_DB_RETENTION_DAYS,
    SMG_SYSLOG_BLOCK_ID,
    normalize_radius_server_ip,
    parse_syslog_runtime_settings,
)
from blocks.smg_syslog.parser import (
    STREAM_ACCESS,
    STREAM_CONFIG,
    STREAM_TRACES,
    AntiFraudAggregator,
    compute_slot_bounds,
    decode_syslog_datagram,
    parse_syslog_line,
)
from blocks.smg_syslog.receiver import SmgSyslogRuntime
from tests.conftest import bypass_auth_for_test


@pytest_asyncio.fixture
async def smg_syslog_client() -> AsyncIterator[tuple[Any, AsyncClient]]:
    app = create_app(discover_blocks=True)
    bypass_auth_for_test(app)
    async with app.router.lifespan_context(app):
        pool = app.state.db.require_pool()
        async with pool.acquire() as conn:
            await conn.execute("TRUNCATE block_smg_syslog.archive_blocks RESTART IDENTITY CASCADE")
            await conn.execute("TRUNCATE block_smg_syslog.events RESTART IDENTITY CASCADE")
            await conn.execute("TRUNCATE block_smg_syslog.antifraud_transactions RESTART IDENTITY CASCADE")
            await conn.execute("TRUNCATE block_smg_cdr.ingested_files RESTART IDENTITY CASCADE")
            await conn.execute("TRUNCATE block_smg_cdr.monthly_node_stats")
            await conn.execute("TRUNCATE block_smg_cdr.sources")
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
                    await conn.execute("TRUNCATE block_smg_syslog.archive_blocks RESTART IDENTITY CASCADE")
                    await conn.execute("TRUNCATE block_smg_syslog.events RESTART IDENTITY CASCADE")
                    await conn.execute("TRUNCATE block_smg_syslog.antifraud_transactions RESTART IDENTITY CASCADE")
                    await conn.execute("TRUNCATE block_smg_cdr.ingested_files RESTART IDENTITY CASCADE")
                    await conn.execute("TRUNCATE block_smg_cdr.monthly_node_stats")
                    await conn.execute("TRUNCATE block_smg_cdr.sources")
                    await conn.execute(
                        "DELETE FROM core.block_group_settings WHERE group_id = $1",
                        SMG_CDR_GROUP_ID,
                    )


def test_smg_syslog_parser_streams_timezones_and_verbatim_lines() -> None:
    recv_utc = datetime(2026, 12, 28, 14, 15, 22, tzinfo=timezone.utc)

    # 1. SMG-1016M trace line in Europe/Moscow (UTC+3 -> 17:15), preserved verbatim without masking
    trace_raw = (
        "<14> <smg1016m>  17:15:22.415329  [INFO] [C001A9A] RADIUS. Send request. "
        "Port SIPT:05fb. Access request ID[140]. Group[0] Server[0]: 198.51.100.10:1812:TopSecretValue123"
    )
    parsed_trace = parse_syslog_line(trace_raw, received_at_utc=recv_utc, source_timezone="Europe/Moscow")
    assert parsed_trace.stream_type == STREAM_TRACES
    assert parsed_trace.subsystem == "RADIUS"
    assert parsed_trace.severity_label == "INFO"
    assert parsed_trace.call_ctx == "C001A9A"
    assert parsed_trace.event_time == datetime(2026, 12, 28, 17, 15, 22, 415329)
    assert parsed_trace.slot_local_start == datetime(2026, 12, 28, 17, 10, 0)
    assert "198.51.100.10:1812:TopSecretValue123" in parsed_trace.message
    assert "198.51.100.10:1812:TopSecretValue123" in parsed_trace.raw_line

    # 2. Same UTC moment in Asia/Novosibirsk (UTC+7 -> 21:15, slot 21:10)
    slot_nsk_local, slot_nsk_utc = compute_slot_bounds(recv_utc, "Asia/Novosibirsk")
    assert slot_nsk_local == datetime(2026, 12, 28, 21, 10, 0)
    assert slot_nsk_utc == datetime(2026, 12, 28, 14, 10, 0, tzinfo=timezone.utc)

    # 3. Authlog RFC 3164 line (<38> = authpriv.info)
    auth_raw = "<38>Dec 28 17:15:20 webspp[26439]: SEC: User <admin@webs> access </status> successfully from 203.0.113.5"
    parsed_auth = parse_syslog_line(auth_raw, received_at_utc=recv_utc, source_timezone="Europe/Moscow")
    assert parsed_auth.stream_type == STREAM_ACCESS
    assert parsed_auth.subsystem == "AUTH"
    assert parsed_auth.app_tag == "webspp"
    assert parsed_auth.event_time == datetime(2026, 12, 28, 17, 15, 20)

    # 4. Userlog config history line
    cfg_raw = "<189>Dec 28 17:15:21 userlog: User 'admin' changed parameter 'trunk.enable': 0 -> 1"
    parsed_cfg = parse_syslog_line(cfg_raw, received_at_utc=recv_utc, source_timezone="Europe/Moscow")
    assert parsed_cfg.stream_type == STREAM_CONFIG
    assert parsed_cfg.subsystem == "CONFIG"
    assert parsed_cfg.app_tag == "userlog"

    # 5. `<pa_sip>` auxiliary process trace lines (error `!.` vs continuation `  .`)
    pa_err_raw = (
        "<11><pa_sip>2026-12-28 15:16:30.929              ipc.c     thread_1 "
        "!.PBXIPC: Decode ie 'ka_type'(169) failed (pos 118, len 120)"
    )
    parsed_pa_err = parse_syslog_line(pa_err_raw, received_at_utc=recv_utc, source_timezone="UTC")
    assert parsed_pa_err.stream_type == STREAM_TRACES
    assert parsed_pa_err.subsystem == "SIP"
    assert parsed_pa_err.app_tag == "pa_sip"
    assert parsed_pa_err.severity_label == "ERR"
    assert parsed_pa_err.event_time == datetime(2026, 12, 28, 15, 16, 30, 929000)

    pa_info_raw = (
        "<11><pa_sip>2026-12-28 15:16:30.930              ipc.c     thread_1  "
        ".PBXIPC-SIP. TX. keep-alive-req"
    )
    parsed_pa_info = parse_syslog_line(pa_info_raw, received_at_utc=recv_utc, source_timezone="UTC")
    assert parsed_pa_info.stream_type == STREAM_TRACES
    assert parsed_pa_info.subsystem == "SIP"
    assert parsed_pa_info.app_tag == "pa_sip"
    assert parsed_pa_info.severity_label == "INFO"

    # 6. CP1251 fallback decode & RADIUS server IP normalization (incl. SMG CDR comma format `IP,PORT,GROUP`)
    cp1251_bytes = "Тестовое сообщение".encode("cp1251")
    assert decode_syslog_datagram(cp1251_bytes) == "Тестовое сообщение"
    assert normalize_radius_server_ip("198.51.100.20") == "198.51.100.20"
    assert normalize_radius_server_ip("198.51.100.20:1812") == "198.51.100.20"
    assert normalize_radius_server_ip("198.51.100.20:1812:MyPass") == "198.51.100.20"
    assert normalize_radius_server_ip("198.51.100.20,1812,3") == "198.51.100.20"
    assert normalize_radius_server_ip("::ffff:198.51.100.20,1812,3") == "198.51.100.20"
    assert normalize_radius_server_ip("[2001:db8::1],1812,3") == "2001:db8::1"


def test_antifraud_aggregator_parses_custom_accept_and_reject() -> None:
    agg = AntiFraudAggregator(completed_linger_seconds=0.0, pending_timeout_seconds=10.0)
    recv_utc = datetime(2026, 12, 28, 14, 10, 53, tzinfo=timezone.utc)

    accept_lines = [
        "<14> <smg1016m>  17:10:53.414691  [INFO] [C001A9A] RADIUS. Send request. Port SIPT:05fb. Access request ID[140]. Group[0] Server[0]: 198.51.100.10:1812:SecretKey1",
        "<14> <smg1016m>  17:10:53.415329  [INFO] [C001A9A] -- RADIUS. Accs-Request [140] --",
        "<14> <smg1016m>  17:10:53.415329  [INFO] [C001A9A] Calling-Station-Id               = '79990001122'",
        "<14> <smg1016m>  17:10:53.415329  [INFO] [C001A9A] Called-Station-Id                = '74950002233'",
        "<14> <smg1016m>  17:10:53.415329  [INFO] [C001A9A] Acct-Session-Id                  = '110005fb 6b326ded 7f626bdc 6a3ceed8'",
        "<14> <smg1016m>  17:10:53.415329  [INFO] [C001A9A] h323-conf-id                     = '0600011f 6b326ded 1c3f0d5e 0c9af54f'",
        "<14> <smg1016m>  17:10:53.415329  [INFO] [C001A9A] Cisco-AVPair                     = 'xpgk-request-type=number'",
        "<14> <smg1016m>  17:10:53.415329  [INFO] [C001A9A] Cisco-AVPair                     = 'in-trunkgroup-label=100_Operator_A'",
        "<14> <smg1016m>  17:10:53.415329  [INFO] [C001A9A] Cisco-AVPair                     = 'h323-remote-id=101_Moscow_RTU'",
        "<14> <smg1016m>  17:10:53.715214  [INFO] [C001A9A] -- RADIUS. Accs-Reply   [140] --",
        "<14> <smg1016m>  17:10:53.715214  [INFO] [C001A9A] h323-credit-time                 = 'h323-credit-time=3600'",
        "<14> <smg1016m>  17:10:53.715522  [INFO] [C001A9A] RADIUS. Proc Reply.  Port SIPT:05fb. Request ID [140] Accs-Reply [accept]. Time [300:300]",
    ]
    reject_lines = [
        "<14> <smg1016m>  17:11:10.763883  [INFO] [C020B4E] RADIUS. Send request. Port SIPT:05eb. Access request ID[007]. Group[0] Server[0]: 198.51.100.10:1812:SecretKey1",
        "<14> <smg1016m>  17:11:10.764467  [INFO] [C020B4E] -- RADIUS. Accs-Request [007] --",
        "<14> <smg1016m>  17:11:10.764467  [INFO] [C020B4E] Calling-Station-Id               = '79990003344'",
        "<14> <smg1016m>  17:11:10.764467  [INFO] [C020B4E] Called-Station-Id                = '74950004455'",
        "<14> <smg1016m>  17:11:10.764467  [INFO] [C020B4E] Acct-Session-Id                  = '110005eb 6b32477b 67fd4ea5 53d58379'",
        "<14> <smg1016m>  17:11:10.764467  [INFO] [C020B4E] h323-conf-id                     = '1100034d 6b32477b 63e8496f 1401166b'",
        "<14> <smg1016m>  17:11:10.764467  [INFO] [C020B4E] Cisco-AVPair                     = 'xpgk-request-type=number'",
        "<14> <smg1016m>  17:11:11.205000  [INFO] [C020B4E] -- RADIUS. Accs-Reply   [007] --",
        "<14> <smg1016m>  17:11:11.205000  [INFO] [C020B4E] Reply-Message                    = 'cause=50'",
        "<14> <smg1016m>  17:11:11.205541  [INFO] [C020B4E] RADIUS. Proc Reply.  Port SIPT:05eb. Request ID [007] Accs-Reply [reject]. Time [441:441]",
        "<14> <smg1016m>  17:11:11.205668  [INFO] [C020B4E] RADIUS. Call release. Port SIPT:05eb. Access request ID[007]. Cause 'reject' RestrictOut 'no access' Link 'y'",
        "<14> <smg1016m>  17:11:11.205895  [INFO] [C020B4E] Port SIPT:05eb. Release local reason: RADIUS reject",
    ]

    for ln in accept_lines + reject_lines:
        p = parse_syslog_line(ln, received_at_utc=recv_utc, source_timezone="Europe/Moscow")
        agg.feed(p, node_key="SMG-MSK-01", source_marker="SMG-MSK-01", remote_ip="192.0.2.10")

    txs = agg.drain_ready()
    assert len(txs) == 2
    by_ctx = {t.call_ctx: t for t in txs}

    acc = by_ctx["C001A9A"]
    assert acc.reply_status == "accept"
    assert acc.reply_time_ms == 300
    assert acc.radius_server == "198.51.100.10:1812"
    assert acc.h323_conf_id == "0600011f 6b326ded 1c3f0d5e 0c9af54f"
    assert acc.acct_session_id == "110005fb 6b326ded 7f626bdc 6a3ceed8"
    assert acc.request_type == "number"
    assert acc.in_trunk == "100_Operator_A"
    assert acc.out_trunk == "101_Moscow_RTU"
    assert len(acc.request_attrs) == 7
    assert len(acc.reply_attrs) == 1
    assert "198.51.100.10:1812:SecretKey1" in "\n".join(acc.raw_lines)

    rej = by_ctx["C020B4E"]
    assert rej.reply_status == "reject"
    assert rej.reply_time_ms == 441
    assert rej.reply_message == "cause=50"
    assert rej.release_cause is not None and "RADIUS reject" in rej.release_cause
    assert "198.51.100.10:1812:SecretKey1" in "\n".join(rej.raw_lines)


def test_ten_minute_archive_rotation_and_path_safety(tmp_path: Path) -> None:
    slot_dt = datetime(2026, 12, 28, 17, 20, 0)
    rel = build_archive_rel_path("SMG-MSK-01", slot_dt, compressed=False)
    assert rel == "SMG-MSK-01/2026/12/28/17/20.log"

    with pytest.raises(ValueError):
        resolve_archive_file_path(tmp_path, "../../etc/passwd")

    mgr = TenMinuteArchiveManager(tmp_path, grace_seconds=0.0)
    recv_utc = datetime(2026, 12, 28, 14, 21, 5, tzinfo=timezone.utc)
    slot_utc = datetime(2026, 12, 28, 14, 20, 0, tzinfo=timezone.utc)
    mgr.write_line(
        node_key="SMG-MSK-01",
        source_marker="SMG-MSK-01",
        source_node_name="Москва",
        source_address="192.0.2.10",
        source_timezone="Europe/Moscow",
        remote_ip="192.0.2.10",
        slot_local_start=slot_dt,
        slot_utc_start=slot_utc,
        received_at=recv_utc,
        raw_line="<14> <smg1016m>  17:21:05.000001  [INFO] line-1",
    )
    mgr.flush_all()

    active_file = tmp_path / rel
    assert active_file.is_file()
    assert not (tmp_path / (rel + ".gz")).exists()

    expired = mgr.pop_expired_slots(datetime(2026, 12, 28, 14, 30, 1, tzinfo=timezone.utc))
    assert len(expired) == 1
    gz_path, raw_b, comp_b, sha = compress_log_file_sync(expired[0].abs_path)
    assert gz_path.is_file()
    assert not active_file.exists()
    assert raw_b > 0 and comp_b > 0 and len(sha) == 64
    assert gzip.decompress(gz_path.read_bytes()).decode("utf-8").strip().endswith("line-1")


@pytest.mark.asyncio
async def test_smg_syslog_end_to_end_archives_events_and_antifraud(
    smg_syslog_client: tuple[Any, AsyncClient],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, client = smg_syslog_client
    pool = app.state.db.require_pool()

    archive_dir = tmp_path / "syslog_archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "oss_syslog_archive_dir", str(archive_dir))

    # 1. Verify `smg_syslog` block registered in `smg_cdr` group after `smg_parking`
    catalog = (await client.get("/api/blocks")).json()
    smg_blocks = [b for b in catalog["blocks"] if b["group_id"] == SMG_CDR_GROUP_ID]
    assert [b["id"] for b in smg_blocks] == ["smg_cdr_details", "smg_cdr_raw", "smg_parking", "smg_syslog"]

    # 2. Configure two SMG nodes in different timezones + enable Syslog UDP settings
    save_res = await client.put(
        f"/api/block-groups/{SMG_CDR_GROUP_ID}/settings",
        json={
            "values": {
                "smg_sources": [
                    {
                        "node_name": "Москва",
                        "address": "192.0.2.10",
                        "marker": "SMG-MSK-01",
                        "timezone": "Europe/Moscow",
                    },
                    {
                        "node_name": "Новосибирск",
                        "address": "192.0.2.20",
                        "marker": "SMG-NSK-01",
                        "timezone": "Asia/Novosibirsk",
                    },
                ],
                "syslog_enabled": True,
                "syslog_allowed_ips": "192.0.2.0/24",
                "syslog_db_retention_days": 7,
            }
        },
    )
    assert save_res.status_code == 200, save_res.text
    assert DEFAULT_SYSLOG_DB_RETENTION_DAYS == 7
    cfg_check = parse_syslog_runtime_settings(
        {
            "syslog_enabled": "true",
            "syslog_allowed_ips": "192.0.2.0/24",
            "syslog_db_retention_days": "",
        }
    )
    assert cfg_check.enabled is True
    assert cfg_check.db_retention_days == 7

    # 3. Feed synthetic UDP Syslog packets into SmgSyslogRuntime
    runtime = SmgSyslogRuntime(pool, archive_dir=archive_dir, udp_port=5514)
    await runtime.reload_config()

    # 3a. Blocked IP (outside allowed CIDR) must be dropped before disk/DB write
    assert runtime.handle_datagram(b"<14> <smg1016m>  17:10:00.000001  [INFO] intruder", "198.51.100.99") == 0
    assert runtime.health_snapshot()["dropped_ip"] == 1
    assert runtime.health_snapshot()["packets_received"] == 0

    # 3b. Unconfigured SMG IP (even INSIDE allowed CIDR 192.0.2.0/24) must be completely ignored and NEVER saved
    assert (
        runtime.handle_datagram(
            b"<14> <smg1016m>  17:10:01.000001  [INFO] [C999999] RADIUS. Send request. "
            b"Port SIPT:0001. Access request ID[001]. Group[0] Server[0]: 198.51.100.10:1812:Sec",
            "192.0.2.99",
        )
        == 0
    )
    assert runtime.health_snapshot()["dropped_unknown_source"] == 1
    assert runtime.health_snapshot()["packets_received"] == 0
    assert list(archive_dir.rglob("*")) == []

    # Moscow call (Accept) at 2026-12-28 14:10:53 UTC == 17:10:53 MSK (slot 17:10)
    t_msk_acc = datetime(2026, 12, 28, 14, 10, 53, tzinfo=timezone.utc)
    msk_accept_sid = "0600011f 6b326ded 1c3f0d5e 0c9af54f"
    msk_reject_sid = "1100034d 6b32477b 63e8496f 1401166b"

    msk_lines = [
        "<14> <smg1016m>  17:10:53.414691  [INFO] [C001A9A] RADIUS. Send request. Port SIPT:05fb. Access request ID[140]. Group[0] Server[0]: 198.51.100.10:1812:HiddenSecret99",
        "<14> <smg1016m>  17:10:53.415329  [INFO] [C001A9A] -- RADIUS. Accs-Request [140] --",
        "<14> <smg1016m>  17:10:53.415329  [INFO] [C001A9A] Calling-Station-Id               = '79991112233'",
        "<14> <smg1016m>  17:10:53.415329  [INFO] [C001A9A] Called-Station-Id                = '74951112233'",
        "<14> <smg1016m>  17:10:53.415329  [INFO] [C001A9A] Acct-Session-Id                  = '110005fb 6b326ded 7f626bdc 6a3ceed8'",
        f"<14> <smg1016m>  17:10:53.415329  [INFO] [C001A9A] h323-conf-id                     = '{msk_accept_sid}'",
        "<14> <smg1016m>  17:10:53.415329  [INFO] [C001A9A] Cisco-AVPair                     = 'xpgk-request-type=number'",
        "<14> <smg1016m>  17:10:53.415329  [INFO] [C001A9A] Cisco-AVPair                     = 'in-trunkgroup-label=100_OP_MSK'",
        "<14> <smg1016m>  17:10:53.715214  [INFO] [C001A9A] -- RADIUS. Accs-Reply   [140] --",
        "<14> <smg1016m>  17:10:53.715214  [INFO] [C001A9A] h323-credit-time                 = 'h323-credit-time=3600'",
        "<14> <smg1016m>  17:10:53.715522  [INFO] [C001A9A] RADIUS. Proc Reply.  Port SIPT:05fb. Request ID [140] Accs-Reply [accept]. Time [280:280]",
        "<14> <smg1016m>  17:11:10.763883  [INFO] [C020B4E] RADIUS. Send request. Port SIPT:05eb. Access request ID[007]. Group[0] Server[0]: 198.51.100.10:1812:HiddenSecret99",
        "<14> <smg1016m>  17:11:10.764467  [INFO] [C020B4E] -- RADIUS. Accs-Request [007] --",
        "<14> <smg1016m>  17:11:10.764467  [INFO] [C020B4E] Calling-Station-Id               = '79994445566'",
        "<14> <smg1016m>  17:11:10.764467  [INFO] [C020B4E] Called-Station-Id                = '74954445566'",
        "<14> <smg1016m>  17:11:10.764467  [INFO] [C020B4E] Acct-Session-Id                  = '110005eb 6b32477b 67fd4ea5 53d58379'",
        f"<14> <smg1016m>  17:11:10.764467  [INFO] [C020B4E] h323-conf-id                     = '{msk_reject_sid}'",
        "<14> <smg1016m>  17:11:10.764467  [INFO] [C020B4E] Cisco-AVPair                     = 'xpgk-request-type=number'",
        "<14> <smg1016m>  17:11:11.205000  [INFO] [C020B4E] -- RADIUS. Accs-Reply   [007] --",
        "<14> <smg1016m>  17:11:11.205000  [INFO] [C020B4E] Reply-Message                    = 'cause=50'",
        "<14> <smg1016m>  17:11:11.205541  [INFO] [C020B4E] RADIUS. Proc Reply.  Port SIPT:05eb. Request ID [007] Accs-Reply [reject]. Time [441:441]",
        "<14> <smg1016m>  17:11:11.205895  [INFO] [C020B4E] Port SIPT:05eb. Release local reason: RADIUS reject",
        "<38>Dec 28 17:12:00 webspp[1234]: SEC: User <admin@webs> login ok from 203.0.113.1",
    ]
    for ln in msk_lines:
        runtime.handle_datagram(ln.encode("utf-8"), "192.0.2.10", received_at=t_msk_acc)

    # Novosibirsk line at same UTC time -> local slot 21:10 (UTC+7)
    runtime.handle_datagram(
        b"<14> <smg1016m>  21:10:55.100000  [INFO] [C000001] Port SS7:00:01. Seize test",
        "192.0.2.20",
        received_at=t_msk_acc,
    )

    flushed = await runtime.flush_once(force_antifraud=True)
    assert flushed["events_flushed"] == len(msk_lines) + 1
    assert flushed["antifraud_flushed"] == 2

    # 4. Verify hierarchical Archives Tree API (active uncompressed 10-min block!)
    tree_msk = (await client.get("/api/smg-syslog/archives/tree", params={"node_key": "SMG-MSK-01"})).json()
    assert tree_msk["selected"] == {
        "node_key": "SMG-MSK-01",
        "year": 2026,
        "month": 12,
        "day": 28,
        "hour": 17,
    }
    assert len(tree_msk["blocks"]) == 1
    blk = tree_msk["blocks"][0]
    assert blk["interval_label"] == "17:10–17:20"
    assert blk["is_active"] is True
    assert blk["is_compressed"] is False
    assert blk["line_count"] == len(msk_lines)

    # Verify Novosibirsk has local hour 21 (UTC+7)
    tree_nsk = (await client.get("/api/smg-syslog/archives/tree", params={"node_key": "SMG-NSK-01"})).json()
    assert tree_nsk["selected"]["hour"] == 21
    assert tree_nsk["blocks"][0]["interval_label"] == "21:10–21:20"

    # Download active uncompressed `.log` block (must preserve verbatim SMG lines on disk)
    dl_active = await client.get(f"/api/smg-syslog/archives/blocks/{blk['id']}/download")
    assert dl_active.status_code == 200
    assert ".log" in dl_active.headers["content-disposition"]
    assert msk_accept_sid in dl_active.text
    assert "198.51.100.10:1812:HiddenSecret99" in dl_active.text

    # 5. Rotate expired 10-min slot -> becomes `.log.gz` and downloadable in both `.gz` and `.log`
    rotated = await runtime.rotate_expired_slots(now_utc=t_msk_acc + timedelta(minutes=11))
    assert rotated == 2

    tree_after = (await client.get("/api/smg-syslog/archives/tree", params={"node_key": "SMG-MSK-01"})).json()
    blk_gz = tree_after["blocks"][0]
    assert blk_gz["is_active"] is False
    assert blk_gz["is_compressed"] is True
    assert blk_gz["sha256"] and len(blk_gz["sha256"]) == 64

    dl_gz = await client.get(f"/api/smg-syslog/archives/blocks/{blk_gz['id']}/download")
    assert dl_gz.status_code == 200
    gz_text = gzip.decompress(dl_gz.content).decode("utf-8")
    assert gz_text.count("\n") == len(msk_lines)
    assert "198.51.100.10:1812:HiddenSecret99" in gz_text

    dl_unpacked = await client.get(
        f"/api/smg-syslog/archives/blocks/{blk_gz['id']}/download",
        params={"format": "log"},
    )
    assert dl_unpacked.status_code == 200
    assert msk_reject_sid in dl_unpacked.text
    assert "198.51.100.10:1812:HiddenSecret99" in dl_unpacked.text

    # Download entire hour range
    dl_hour = await client.get(
        "/api/smg-syslog/archives/download-range",
        params={"node_key": "SMG-MSK-01", "year": 2026, "month": 12, "day": 28, "hour": 17, "format": "gz"},
    )
    assert dl_hour.status_code == 200
    assert msk_accept_sid in gzip.decompress(dl_hour.content).decode("utf-8")

    # 6. Query `smg_syslog` `events` view (7-day indexed table) — strictly individual SMG nodes (no "__all__")
    meta_ev = (await client.get(f"/api/blocks/{SMG_SYSLOG_BLOCK_ID}/meta", params={"view": "events"})).json()
    node_opts = meta_ev["toolbar_options"]["node"]
    assert [o["value"] for o in node_opts] == ["SMG-MSK-01", "SMG-NSK-01"]
    assert all(o["value"] != "__all__" and "Все узлы" not in o["label"] for o in node_opts)
    assert node_opts[0]["default"] is True
    assert node_opts[0]["count"] == len(msk_lines)
    assert node_opts[1]["default"] is False
    assert node_opts[1]["count"] == 1

    # Attempting "__all__" MUST return 0 rows (never a combined multi-SMG array)
    ev_all_resp = (
        await client.post(
            f"/api/blocks/{SMG_SYSLOG_BLOCK_ID}/rows",
            json={"view": "events", "custom_filters": {"node": "__all__", "month": "2026-12"}},
        )
    ).json()
    assert ev_all_resp["rows"] == []
    assert ev_all_resp["table_total"] == 0

    # Omitting `node` defaults strictly to the first configured SMG node (SMG-MSK-01)
    ev_default_resp = (
        await client.post(
            f"/api/blocks/{SMG_SYSLOG_BLOCK_ID}/rows",
            json={"view": "events", "custom_filters": {"month": "2026-12"}, "limit": 5},
        )
    ).json()
    assert len(ev_default_resp["rows"]) == 5
    assert ev_default_resp["has_more"] is True
    assert ev_default_resp["table_total"] == len(msk_lines)
    assert all(r["node_name"] == "Москва" for r in ev_default_resp["rows"])

    # Scoped to 10-min slot (verifies slot cache isolation vs full-month scoped_total)
    ev_http = await client.post(
        f"/api/blocks/{SMG_SYSLOG_BLOCK_ID}/rows",
        json={
            "view": "events",
            "custom_filters": {
                "node": "SMG-MSK-01",
                "month": "2026-12",
                "slot": "2026-12-28T17:10:00",
            },
            "limit": 5,
        },
    )
    assert ev_http.status_code == 200, ev_http.text
    ev_resp = ev_http.json()
    assert ev_resp["table_total"] == len(msk_lines)
    assert len(ev_resp["rows"]) == 5
    # Verbatim lines must be preserved in DB events table without masking
    async with pool.acquire() as conn:
        verbatim_cnt = await conn.fetchval(
            "SELECT COUNT(*) FROM block_smg_syslog.events WHERE message LIKE '%198.51.100.10:1812:HiddenSecret99%'"
        )
    assert verbatim_cnt == 2

    # Empty 10-min slot in same month/node MUST NOT inherit cached full-month total
    ev_empty_slot = (
        await client.post(
            f"/api/blocks/{SMG_SYSLOG_BLOCK_ID}/rows",
            json={
                "view": "events",
                "custom_filters": {
                    "node": "SMG-MSK-01",
                    "month": "2026-12",
                    "slot": "2026-12-28T17:20:00",
                },
                "limit": 5,
            },
        )
    ).json()
    assert ev_empty_slot["rows"] == []
    assert ev_empty_slot["table_total"] == 0

    # 7. Ingest synthetic SMG CDR file matching BOTH Moscow calls -> verify `antifraud_status` & AntiFraud modal API
    headers = [f.csv_header for f in SMG_CDR_FIELDS]
    row_acc = [""] * len(SMG_CDR_FIELDS)
    row_rej = [""] * len(SMG_CDR_FIELDS)
    idx_by_key = {f.key: i for i, f in enumerate(SMG_CDR_FIELDS)}

    def _fill(row: list[str], vals: dict[str, str]) -> None:
        for k, v in vals.items():
            row[idx_by_key[k]] = v

    _fill(
        row_acc,
        {
            "device_sign": "SMG-MSK-01",
            "setup_time": "2026-12-28 17:10:53",
            "connect_time": "2026-12-28 17:10:55",
            "disconnect_time": "2026-12-28 17:11:25",
            "duration": "30",
            "release_cause": "16",
            "call_release_info": "Normal call clearing",
            "incoming_type": "trunk-SS7",
            "incoming_description": "100_OP_MSK",
            "outgoing_type": "trunk-SIP",
            "outgoing_description": "101_Moscow_RTU",
            "incoming_cgpn": "79991112233",
            "outgoing_cgpn": "79991112233",
            "incoming_cdpn": "74951112233",
            "outgoing_cdpn": "74951112233",
            "sequence_number": "1001",
            "radius_acct_session_id": msk_accept_sid,
        },
    )
    _fill(
        row_rej,
        {
            "device_sign": "SMG-MSK-01",
            "setup_time": "2026-12-28 17:11:10",
            "disconnect_time": "2026-12-28 17:11:11",
            "duration": "0",
            "release_cause": "21",
            "call_release_info": "Call rejected",
            "incoming_type": "trunk-SIP",
            "incoming_description": "100_OP_MSK",
            "outgoing_type": "trunk-SIP",
            "outgoing_description": "101_Moscow_RTU",
            "incoming_cgpn": "79994445566",
            "outgoing_cgpn": "79994445566",
            "incoming_cdpn": "74954445566",
            "outgoing_cdpn": "74954445566",
            "sequence_number": "1002",
            "radius_acct_session_id": msk_reject_sid,
            "rejecting_radius_server": "198.51.100.10",
        },
    )

    csv_text = ";".join(headers) + "\n" + ";".join(row_acc) + "\n" + ";".join(row_rej) + "\n"
    cdr_path = tmp_path / "smg_af_test.cdr"
    cdr_bytes = csv_text.encode("utf-8")
    cdr_path.write_bytes(cdr_bytes)
    file_id = await register_received_file(
        pool,
        filename=cdr_path.name,
        spool_path=str(cdr_path),
        remote_ip="192.0.2.10",
        size_bytes=len(cdr_bytes),
        sha256=hashlib.sha256(cdr_bytes).hexdigest(),
    )
    from blocks.rtu_cdr.ftp_config import CsvParseOptions
    from blocks.smg_cdr.config import SmgSourceConfig

    ing_res = await ingest_smg_file_record(
        pool,
        file_id,
        CsvParseOptions(),
        {
            "SMG-MSK-01": SmgSourceConfig("Москва", "192.0.2.10", "SMG-MSK-01", "Europe/Moscow", 0),
        },
    )
    assert ing_res["status"] == "loaded"

    det_rows = (
        await client.post(
            "/api/blocks/smg_cdr_details/rows",
            json={"custom_filters": {"month": "2026-12", "node": "SMG-MSK-01"}},
        )
    ).json()["rows"]
    assert len(det_rows) == 2
    by_a = {r["a_number"]: r for r in det_rows}
    assert by_a["79991112233"]["antifraud_status"] == "Пропущен"
    assert by_a["79991112233"]["antifraud_attempt_status"] == "С первой попытки"
    assert by_a["79994445566"]["antifraud_status"] == "Заблокирован"
    assert by_a["79994445566"]["antifraud_attempt_status"] == "С первой попытки"

    # 8. Open AntiFraud modal endpoint for the Rejected call
    rej_row = by_a["79994445566"]
    af_resp = await client.get(
        f"/api/smg-syslog/antifraud/by-cdr/{rej_row['id']}",
        params={"call_time": f"{rej_row['call_date']}T{rej_row['call_hms']}"},
    )
    assert af_resp.status_code == 200
    af_data = af_resp.json()
    assert af_data["match_method"] == "session_id"
    assert af_data["call"]["rejecting_radius_server"] == "198.51.100.10"
    assert len(af_data["transactions"]) == 1
    tx = af_data["transactions"][0]
    assert tx["reply_status"] == "reject"
    assert tx["reply_message"] == "cause=50"
    assert tx["reply_time_ms"] == 441
    assert tx["radius_server"] == "198.51.100.10:1812"
    assert "198.51.100.10:1812:HiddenSecret99" in tx["raw_lines"]
    assert len(af_data["archive_blocks"]) >= 1

    # 9. Verify on-demand 10-minute archive context extraction works on compressed `.log.gz`
    ctx_resp = await client.get(
        f"/api/smg-syslog/antifraud/by-cdr/{rej_row['id']}/archive-context",
        params={"call_time": f"{rej_row['call_date']}T{rej_row['call_hms']}", "call_ctx": tx["call_ctx"]},
    )
    assert ctx_resp.status_code == 200
    ctx_data = ctx_resp.json()
    assert ctx_data["scanned_files"] >= 1
    assert ctx_data["line_count"] >= 8
    assert any("198.51.100.10:1812:HiddenSecret99" in ln for ln in ctx_data["lines"])

    # 10. Verify 7-day partition retention & optimized index set (migrations 002 & 003)
    old_ts = datetime.now(timezone.utc) - timedelta(days=10)
    async with pool.acquire() as conn:
        # Bloated GIN trigram, low-cardinality B-tree, and legacy sort-order indexes must be absent
        for dropped_idx in (
            "block_smg_syslog.idx_smg_syslog_events_message_trgm",
            "block_smg_syslog.idx_smg_syslog_events_node_stream",
            "block_smg_syslog.idx_smg_syslog_events_node_subsystem",
            "block_smg_syslog.idx_smg_syslog_events_node_severity",
            "block_smg_syslog.idx_smg_syslog_events_node_time",
            "block_smg_syslog.idx_smg_syslog_events_node_slot",
        ):
            assert await conn.fetchval("SELECT to_regclass($1) IS NULL", dropped_idx) is True

        # QueryEngine-aligned sort indexes (event_time DESC NULLS LAST, id ASC) must exist
        for expected_idx in (
            "block_smg_syslog.idx_smg_syslog_events_node_time_desc_id_asc",
            "block_smg_syslog.idx_smg_syslog_events_node_slot_time_desc_id_asc",
        ):
            assert await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", expected_idx) is True

        old_part = await conn.fetchval(
            "SELECT block_smg_syslog.ensure_events_partition($1::timestamptz)",
            old_ts,
        )
        assert old_part.startswith("events_")
        dropped = await conn.fetchval(
            "SELECT block_smg_syslog.drop_expired_events_partitions(7)"
        )
        assert int(dropped) >= 1
        assert await conn.fetchval("SELECT to_regclass($1) IS NULL", f"block_smg_syslog.{old_part}") is True
        # Permanent tables untouched!
        assert int(await conn.fetchval("SELECT COUNT(*) FROM block_smg_syslog.archive_blocks")) == 2
        assert int(await conn.fetchval("SELECT COUNT(*) FROM block_smg_syslog.antifraud_transactions")) == 2


@pytest.mark.asyncio
async def test_smg_syslog_ignores_unconfigured_nodes_even_with_empty_whitelist(
    smg_syslog_client: tuple[Any, AsyncClient],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, client = smg_syslog_client
    pool = app.state.db.require_pool()

    archive_dir = tmp_path / "syslog_strict"
    archive_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "oss_syslog_archive_dir", str(archive_dir))

    # Enable Syslog with EMPTY allowed_ips whitelist and only ONE configured SMG node (192.0.2.10)
    save_res = await client.put(
        f"/api/block-groups/{SMG_CDR_GROUP_ID}/settings",
        json={
            "values": {
                "smg_sources": [
                    {
                        "node_name": "Москва",
                        "address": "192.0.2.10",
                        "marker": "SMG-MSK-01",
                        "timezone": "Europe/Moscow",
                    }
                ],
                "syslog_enabled": True,
                "syslog_allowed_ips": "",
                "syslog_db_retention_days": 90,
            }
        },
    )
    assert save_res.status_code == 200, save_res.text

    runtime = SmgSyslogRuntime(pool, archive_dir=archive_dir, udp_port=5514)
    await runtime.reload_config()

    t_now = datetime(2026, 12, 28, 15, 0, 10, tzinfo=timezone.utc)
    # Packet from unconfigured node (192.0.2.77) must be completely ignored & nothing saved
    assert (
        runtime.handle_datagram(
            b"<14> <smg1016m>  18:00:10.000001  [INFO] [C000111] should be ignored",
            "192.0.2.77",
            received_at=t_now,
        )
        == 0
    )
    flushed_unconf = await runtime.flush_once(force_antifraud=True)
    assert flushed_unconf == {"active_synced": 0, "events_flushed": 0, "antifraud_flushed": 0}
    assert list(archive_dir.rglob("*")) == []

    snap = runtime.health_snapshot()
    assert snap["dropped_unknown_source"] == 1
    assert snap["packets_received"] == 0
    assert snap["lines_received"] == 0

    async with pool.acquire() as conn:
        assert int(await conn.fetchval("SELECT COUNT(*) FROM block_smg_syslog.archive_blocks")) == 0
        assert int(await conn.fetchval("SELECT COUNT(*) FROM block_smg_syslog.events")) == 0
        assert int(await conn.fetchval("SELECT COUNT(*) FROM block_smg_syslog.antifraud_transactions")) == 0

    # Packet from configured node (192.0.2.10) IS accepted
    assert (
        runtime.handle_datagram(
            b"<14> <smg1016m>  18:00:11.000001  [INFO] [C000222] accepted line",
            "192.0.2.10",
            received_at=t_now,
        )
        == 1
    )
    flushed_ok = await runtime.flush_once(force_antifraud=True)
    assert flushed_ok["events_flushed"] == 1
    assert len(list(archive_dir.rglob("*.log"))) == 1

    # Remove the node from Settings -> subsequent packets from 192.0.2.10 are immediately ignored,
    # and UI archive tree / views show ONLY configured nodes (empty list now)
    save_empty = await client.put(
        f"/api/block-groups/{SMG_CDR_GROUP_ID}/settings",
        json={
            "values": {
                "smg_sources": [],
                "syslog_enabled": True,
                "syslog_allowed_ips": "",
                "syslog_db_retention_days": 90,
            }
        },
    )
    assert save_empty.status_code == 200, save_empty.text
    await runtime.reload_config()

    assert (
        runtime.handle_datagram(
            b"<14> <smg1016m>  18:00:12.000001  [INFO] [C000333] ignored after removal",
            "192.0.2.10",
            received_at=t_now,
        )
        == 0
    )
    assert runtime.health_snapshot()["dropped_unknown_source"] == 2

    tree_empty = (await client.get("/api/smg-syslog/archives/tree")).json()
    assert tree_empty["nodes"] == []
    assert tree_empty["blocks"] == []


def test_events_scope_where_adds_received_at_partition_pruning_and_seeded_archive_stats(tmp_path: Path) -> None:
    from blocks.smg_syslog.block import _build_events_scope_where

    params_slot: list[Any] = []
    clauses_slot = _build_events_scope_where(
        {"node": "SMG-MSK-01", "slot": "2026-12-28T17:10:00"},
        lambda v: (params_slot.append(v), f"${len(params_slot)}")[1],
    )
    assert any('"received_at" >=' in c for c in clauses_slot)
    assert any('"received_at" <' in c for c in clauses_slot)
    assert any('"slot_local_start" =' in c for c in clauses_slot)

    params_all: list[Any] = []
    clauses_all = _build_events_scope_where(
        {"node": "__all__", "month": "2026-12"},
        lambda v: (params_all.append(v), f"${len(params_all)}")[1],
    )
    assert "FALSE" in clauses_all

    params_default: list[Any] = []
    clauses_default = _build_events_scope_where(
        {"month": "2026-12"},
        lambda v: (params_default.append(v), f"${len(params_default)}")[1],
    )
    assert any("FROM block_smg_cdr.sources" in c for c in clauses_default)

    params_month: list[Any] = []
    clauses_month = _build_events_scope_where(
        {"node": "SMG-MSK-01", "month": "2026-12"},
        lambda v: (params_month.append(v), f"${len(params_month)}")[1],
    )
    assert any('"received_at" >=' in c for c in clauses_month)
    assert any('"received_at" <' in c for c in clauses_month)
    assert any('"event_time" >=' in c for c in clauses_month)
    assert any('"node_key" =' in c for c in clauses_month)

    # Verify seed_existing_slot_stats preserves pre-restart line_count without rescanning
    slot_dt = datetime(2026, 12, 28, 17, 30, 0)
    slot_utc = datetime(2026, 12, 28, 14, 30, 0, tzinfo=timezone.utc)
    mgr1 = TenMinuteArchiveManager(tmp_path)
    mgr1.write_line(
        node_key="SMG-MSK-01",
        source_marker="SMG-MSK-01",
        source_node_name="Москва",
        source_address="192.0.2.10",
        source_timezone="Europe/Moscow",
        remote_ip="192.0.2.10",
        slot_local_start=slot_dt,
        slot_utc_start=slot_utc,
        received_at=slot_utc,
        raw_line="<14> first",
    )
    mgr1.close_all_for_shutdown()

    mgr2 = TenMinuteArchiveManager(tmp_path)
    mgr2.seed_existing_slot_stats({("SMG-MSK-01", slot_dt): (42, 4096, slot_utc)})
    h = mgr2.write_line(
        node_key="SMG-MSK-01",
        source_marker="SMG-MSK-01",
        source_node_name="Москва",
        source_address="192.0.2.10",
        source_timezone="Europe/Moscow",
        remote_ip="192.0.2.10",
        slot_local_start=slot_dt,
        slot_utc_start=slot_utc,
        received_at=slot_utc + timedelta(seconds=5),
        raw_line="<14> second",
    )
    assert h.line_count == 43
    assert h.raw_bytes >= 4096
    mgr2.close_all_for_shutdown()


def test_antifraud_multiserver_failover_retries_and_latency_rules() -> None:
    """Verify 3-server failover, retries, UniqueTag inheritance, skipped servers, and exact latency rules."""
    from blocks.smg_syslog.config import AntiFraudServerConfig
    from blocks.smg_syslog.parser import (
        AF_CATEGORY_BLOCKED,
        AF_CATEGORY_PASSED,
        AF_CATEGORY_REJECT_IGNORED,
        AF_CATEGORY_RELEASED_NO_REPLY,
        AF_EXCHANGE_FIRST_TRY,
        AF_EXCHANGE_RETRY,
        AF_EXCHANGE_WRONG_TYPE,
        summarize_antifraud_exchange,
    )

    dev_ip = "198.51.100.10"
    prod_ip = "198.51.100.11"
    parking_ip = "203.0.113.10"
    secret = "TestSecretPass99"
    servers_by_ip = {
        dev_ip: AntiFraudServerConfig(name="Dev Callhose", address=dev_ip, role="dev", sort_order=0),
        prod_ip: AntiFraudServerConfig(name="Prod Callhose", address=prod_ip, role="prod", sort_order=1),
        parking_ip: AntiFraudServerConfig(name="Parking", address=parking_ip, role="parking", sort_order=2),
    }

    t0 = datetime(2026, 12, 28, 14, 10, 0, tzinfo=timezone.utc)

    def feed_all(lines: list[str], call_ctx: str = "C001F01") -> list[Any]:
        agg = AntiFraudAggregator(completed_linger_seconds=0.0)
        for i, body in enumerate(lines):
            raw = f"<14> <smg1016m>  17:10:{i:02d}.100000  [INFO] [{call_ctx}] {body}"
            parsed = parse_syslog_line(raw, received_at_utc=t0 + timedelta(seconds=i), source_timezone="Europe/Moscow")
            agg.feed(parsed, node_key="SMG-MSK-01", source_marker="SMG-MSK-01", remote_ip="192.0.2.10")
        return agg.drain_ready(force_all=True)

    def to_dicts(txs: list[Any]) -> list[dict[str, Any]]:
        return [
            {
                "id": idx + 1,
                "event_time": tx.event_time,
                "packet_kind": tx.packet_kind,
                "request_id": tx.request_id,
                "radius_server": tx.radius_server,
                "request_type": tx.request_type,
                "acct_session_id": tx.acct_session_id,
                "h323_conf_id": tx.h323_conf_id,
                "unique_tag": tx.unique_tag,
                "reply_status": tx.reply_status,
                "reply_time_ms": tx.reply_time_ms,
                "release_cause": tx.release_cause,
                "send_count": tx.send_count,
                "attempts": tx.attempts,
                "retries_exhausted": tx.retries_exhausted,
                "call_released": tx.call_released,
                "raw_lines": "\n".join(tx.raw_lines),
            }
            for idx, tx in enumerate(txs)
        ]

    # Case 1: Dev (2 attempts exhausted) -> Prod (079 + 080 exhausted, skipping Dev) -> Parking rejects in 55 ms
    tag_spaced = "11000336 6ad22499 cb71df5e 013ba801"
    txs_failover = feed_all(
        [
            f"Port SIPT:00da. Set UniqueTag: '{tag_spaced}'",
            f"Access request ID[077]. Group[0] Server[0]: {dev_ip}:1812:{secret}",
            "Request ID [077] is sent",
            f"Access request ID[077]. Group[0] Server[0]: {dev_ip}:1812:{secret}",
            "Request ID [077] is sent",
            "Request ID[077]. Retries are exhausted",
            f"Access request ID[078]. Group[0] Server[0]: {dev_ip}:1812:{secret} is timed out",
            f"Request ID[078]. Skipping server[0]: {dev_ip}:1812:{secret}",
            "Request ID[078]. Sequence number updated [078]->[079]",
            f"Access request ID[079]. Group[0] Server[1]: {prod_ip}:1812:{secret}",
            "Request ID [079] is sent",
            "Request ID[079]. Resend request. Attempt 2 out of 2",
            f"Access request ID[079]. Group[0] Server[0]: {dev_ip}:1812:{secret} is timed out",
            f"Request ID[079]. Skipping server[0]: {dev_ip}:1812:{secret}",
            "Request ID[079]. Sequence number updated [079]->[080]",
            f"Access request ID[080]. Group[0] Server[1]: {prod_ip}:1812:{secret}",
            "Request ID [080] is sent",
            "Request ID[080]. Retries are exhausted",
            f"Access request ID[081]. Group[0] Server[0]: {dev_ip}:1812:{secret} is timed out",
            f"Access request ID[082]. Group[0] Server[1]: {prod_ip}:1812:{secret} is timed out",
            f"Access request ID[083]. Group[0] Server[2]: {parking_ip}:1812:{secret}",
            "Request ID [083] is sent",
            "Request ID [083] got valid reply for accs (in 55 ms)",
            "Request ID [083] Accs-Reply [reject]. Time [58:55]",
            "Cause '0x0015'",
            "Release local reason: RADIUS reject",
        ]
    )
    # Skipped IDs 078, 081, 082 must NOT create phantom transactions; retry 079->080 on Prod merges into one tx;
    # all 3 server transactions must inherit unique_tag!
    assert [t.request_id for t in txs_failover] == ["077", "079", "083"]
    assert all(t.unique_tag == "110003366ad22499cb71df5e013ba801" for t in txs_failover)
    assert all(secret in "\n".join(t.raw_lines) for t in txs_failover)
    assert txs_failover[1].send_count == 2
    assert [a["request_id"] for a in txs_failover[1].attempts] == ["079", "080"]
    assert txs_failover[-1].reply_time_ms == 55
    assert txs_failover[-1].call_released is True

    sum1 = summarize_antifraud_exchange(to_dicts(txs_failover), servers_by_ip)
    assert sum1["category"] == AF_CATEGORY_BLOCKED
    assert sum1["exchange_status"] == AF_EXCHANGE_RETRY
    assert sum1["delays"] == {"dev": None, "prod": None, "parking": "55"}
    assert [r["formatted_line"] for r in sum1["servers"]] == [
        f"Dev Callhose {dev_ip} — нет ответа, запрос 077, попытка 1",
        f"Dev Callhose {dev_ip} — нет ответа, повторы исчерпаны, запрос 077, попытка 2",
        f"Prod Callhose {prod_ip} — нет ответа, запрос 079, попытка 1",
        f"Prod Callhose {prod_ip} — нет ответа, повторы исчерпаны, запрос 080, попытка 2",
        f"Parking {parking_ip} — Access-Reject, 55 мс, вызов снят, запрос 083",
    ]

    # Case 2: Same server replies twice (335 ms + retry 94 ms) -> comma-joined Dev AF "335, 94"
    txs_retry = feed_all(
        [
            f"Access request ID[073]. Group[0] Server[0]: {dev_ip}:1812:{secret}",
            "Request ID [073] is sent",
            "Request ID [073] got valid reply for accs (in 335 ms)",
            "Request ID [073] Accs-Reply [accept]. Time [336:335]",
            f"Access request ID[074]. Group[0] Server[0]: {dev_ip}:1812:{secret}",
            "Request ID [074] is sent",
            "Request ID[074]. Resend request. Attempt 2 out of 2",
            f"Access request ID[074]. Group[0] Server[0]: {dev_ip}:1812:{secret}",
            "Request ID [074] is sent",
            "Request ID [074] got valid reply for accs (in 94 ms)",
            "Request ID [074] Accs-Reply [accept]. Time [101:94]",
        ],
        call_ctx="C001F02",
    )
    sum2 = summarize_antifraud_exchange(to_dicts(txs_retry), servers_by_ip)
    assert sum2["category"] == AF_CATEGORY_PASSED
    assert sum2["exchange_status"] == AF_EXCHANGE_RETRY
    assert sum2["delays"] == {"dev": "335, 94", "prod": None, "parking": None}
    assert [r["formatted_line"] for r in sum2["servers"]] == [
        f"Dev Callhose {dev_ip} — Access-Accept, 335 мс, запрос 073",
        f"Dev Callhose {dev_ip} — нет ответа, запрос 074, попытка 1",
        f"Dev Callhose {dev_ip} — Access-Accept, 94 мс, запрос 074, попытка 2",
    ]

    # Case 3: Measured 0 ms preserved and `Time [a:b]` uses second number `b` when `got valid reply` omitted
    txs_zero = feed_all(
        [
            f"Access request ID[001]. Group[0] Server[0]: {dev_ip}:1812:{secret}",
            "Request ID [001] is sent",
            "Request ID [001] Accs-Reply [accept]. Time [4:0]",
        ],
        call_ctx="C001F03",
    )
    sum_zero = summarize_antifraud_exchange(to_dicts(txs_zero), servers_by_ip)
    assert sum_zero["delays"]["dev"] == "0"
    assert sum_zero["exchange_status"] == AF_EXCHANGE_FIRST_TRY

    # Case 4: Outgoing reject followed by timeout-continue (`RestrictOut[no restrict]`) -> `Отказ не применён`
    txs_ign = feed_all(
        [
            "Access request ID[011]. Group[0] Server[0]: 198.51.100.99:1812",
            "Request ID [011] is sent",
            "Request ID [011] got valid reply for accs (in 10 ms)",
            "Request ID [011] Accs-Reply [reject]",
            "RADIUS: release call. Accs. Cause[timeout]. RestrictOut[no restrict]. Link[y]",
        ],
        call_ctx="C001F04",
    )
    sum_ign = summarize_antifraud_exchange(to_dicts(txs_ign), servers_by_ip)
    assert sum_ign["category"] == AF_CATEGORY_REJECT_IGNORED
    assert sum_ign["exchange_status"] == AF_EXCHANGE_FIRST_TRY
    assert sum_ign["servers"][0]["formatted_line"] == "198.51.100.99 — Access-Reject, 10 мс, запрос 011"

    # Case 5: All servers exhausted + RADIUS release -> `Снят без ответа`
    txs_rel_nr = feed_all(
        [
            f"Access request ID[077]. Group[0] Server[0]: {dev_ip}:1812",
            "Request ID [077] is sent",
            "Request ID[077]. Retries are exhausted",
            f"Access request ID[079]. Group[0] Server[1]: {prod_ip}:1812",
            "Request ID [079] is sent",
            "Request ID[079]. Retries are exhausted",
            "RADIUS: release call",
        ],
        call_ctx="C001F05",
    )
    sum_rel_nr = summarize_antifraud_exchange(to_dicts(txs_rel_nr), servers_by_ip)
    assert sum_rel_nr["category"] == AF_CATEGORY_RELEASED_NO_REPLY
    assert sum_rel_nr["exchange_status"] == AF_EXCHANGE_RETRY

    # Case 6: Wrong request type `save_call` -> `Не тип number`
    txs_wrong = feed_all(
        [
            "-- RADIUS. Accs-Request [073] --",
            "Cisco-AVPair                     = 'xpgk-request-type=save_call'",
            f"Access request ID[073]. Group[0] Server[0]: {dev_ip}:1812",
            "Request ID [073] is sent",
            "Request ID [073] got valid reply for accs (in 12 ms)",
            "Request ID [073] Accs-Reply [accept]",
        ],
        call_ctx="C001F06",
    )
    sum_wrong = summarize_antifraud_exchange(to_dicts(txs_wrong), servers_by_ip)
    assert sum_wrong["category"] == AF_CATEGORY_PASSED
    assert sum_wrong["exchange_status"] == AF_EXCHANGE_WRONG_TYPE

    # Case 7: Non-RADIUS lines (`Conn[...]: Alloc pending`, `SIP.`) reordered over UDP
    # mid-block inside `-- RADIUS. Accs-Request --` MUST NOT truncate attribute collection.
    txs_interleaved = feed_all(
        [
            f"RADIUS. Send request. Port SIPT:049d. Access request ID[181]. Group[0] Server[0]: {dev_ip}:1812:testsecret",
            "RADIUS. Send request. Port SIPT:049d. Request ID [181] is sent",
            "-- RADIUS. Accs-Request [181] --",
            "User-Name                        = '74950004444'",
            "Password                         = ''",
            "Conn[5049]: Alloc pending",
            "SIP. Callref 01ff. Proc dial result [0]",
            "Calling-Station-Id               = '79990008877'",
            "Called-Station-Id                = '74950004444'",
            "Acct-Session-Id                  = 'aaaa0001 bbbb0002 cccc0003 dddd0004'",
            "h323-conf-id                     = 'eeee0001 ffff0002 11110003 22220004'",
            "Cisco-AVPair                     = 'xpgk-request-type=number'",
            "Cisco-AVPair                     = 'in-trunkgroup-label=10001_CityA_Op1'",
            "Cisco-AVPair                     = 'out-trunkgroup-label=10002_CityA_RTU'",
            "--------------------------------",
            "Unrelated-After-End              = 'must-not-be-collected'",
            "Request ID [181] got valid reply for accs (in 340 ms)",
            "Request ID [181] Accs-Reply [accept]",
        ],
        call_ctx="C001F07",
    )
    assert len(txs_interleaved) == 1
    tx_i = txs_interleaved[0]
    assert tx_i.calling_station_id == "79990008877"
    assert tx_i.called_station_id == "74950004444"
    assert tx_i.acct_session_id == "aaaa0001 bbbb0002 cccc0003 dddd0004"
    assert tx_i.h323_conf_id == "eeee0001 ffff0002 11110003 22220004"
    assert tx_i.in_trunk == "10001_CityA_Op1"
    assert tx_i.out_trunk == "10002_CityA_RTU"
    assert tx_i.request_type == "number"
    assert tx_i.reply_status == "accept"
    assert tx_i.reply_time_ms == 340
    assert all(a["key"] != "Unrelated-After-End" for a in tx_i.request_attrs)
    assert len(tx_i.request_attrs) == 9

    # Case 8: `got valid reply for accs (in 84 ms)` without `Proc Reply` (UDP burst loss)
    # MUST NOT be misclassified as `timeout` (`Нет ответа`) with a contradictory delay.
    txs_valid_no_proc = feed_all(
        [
            f"RADIUS. Send request. Port SIPT:0746. Access request ID[122]. Group[0] Server[0]: {dev_ip}:1812:{secret}",
            "RADIUS. Send request. Port SIPT:0746. Request ID [122] is sent",
            "Port SIPT:0746. RADIUS: Request ID [122] got valid reply for accs (in 84 ms)",
        ],
        call_ctx="C001F08",
    )
    assert len(txs_valid_no_proc) == 1
    assert txs_valid_no_proc[0].reply_status == "accept"
    assert txs_valid_no_proc[0].reply_time_ms == 84
    sum_vnp = summarize_antifraud_exchange(to_dicts(txs_valid_no_proc), servers_by_ip)
    assert sum_vnp["category"] == AF_CATEGORY_PASSED
    assert sum_vnp["delays"] == {"dev": "84", "prod": None, "parking": None}

    # Case 9: Unanswered pending tx drained via `force_all=True` (shutdown) resolves to `timeout` (never stuck `pending`),
    # and legacy rows with `timeout` + non-null `reply_time_ms` never emit contradictory server delays.
    txs_shutdown = feed_all(
        [
            f"RADIUS. Send request. Port SIPT:0747. Access request ID[123]. Group[0] Server[0]: {dev_ip}:1812:{secret}",
            "RADIUS. Send request. Port SIPT:0747. Request ID [123] is sent",
        ],
        call_ctx="C001F09",
    )
    assert len(txs_shutdown) == 1
    assert txs_shutdown[0].reply_status == "timeout"

    legacy_contradictory = to_dicts(txs_shutdown)
    legacy_contradictory[0]["reply_time_ms"] = 84
    legacy_contradictory[0]["attempts"][0]["reply_time_ms"] = 84
    sum_legacy = summarize_antifraud_exchange(legacy_contradictory, servers_by_ip)
    assert sum_legacy["delays"] == {"dev": None, "prod": None, "parking": None}


def test_syslog_multiline_datagram_message_authenticator_and_nul_sanitization() -> None:
    """Verify binary `Message-Authenticator` with CR/LF/VT/FS/NUL stays one logical line and parses cleanly."""
    from blocks.smg_syslog.parser import split_syslog_datagram_lines

    recv_utc = datetime(2026, 12, 29, 8, 52, 35, tzinfo=timezone.utc)

    # Raw UDP datagram containing embedded \n, \x0b (VT), \x1d (GS), and \x00 (NUL) inside Message-Authenticator
    raw_bytes = (
        b"<14> <smg1016m>  08:52:35.617074  [INFO] [C021D2E] "
        b"Message-Authenticator            = 'abc\x0bdef\nghi\x1dj\x00k'\r\n"
    )
    decoded = decode_syslog_datagram(raw_bytes)
    assert "\x00" not in decoded
    assert "\\x00" in decoded
    lines = split_syslog_datagram_lines(decoded)
    assert len(lines) == 1

    agg = AntiFraudAggregator(completed_linger_seconds=0.0)
    seq = [
        "<14> <smg1016m>  08:52:35.612610  [INFO] [C021D2E] RADIUS. Send request. Port SIPT:07c5. Access request ID[164]. Group[0] Server[2]: 203.0.113.10:1812:parking-sec",
        "<14> <smg1016m>  08:52:35.612908  [INFO] [C021D2E] RADIUS. Send request. Port SIPT:07c5. Request ID [164] is sent",
        "<14> <smg1016m>  08:52:35.617074  [INFO] [C021D2E] -- RADIUS. Accs-Reply   [164] --",
        lines[0],
        "<14> <smg1016m>  08:52:35.617470  [INFO] [C021D2E] RADIUS. Proc Reply.  Port SIPT:07c5. Request ID [164] Accs-Reply [reject]. Time [5:4]",
    ]
    for ln in seq:
        p = parse_syslog_line(ln, received_at_utc=recv_utc, source_timezone="UTC")
        assert p.app_tag == "smg1016m"
        assert p.call_ctx == "C021D2E"
        agg.feed(p, node_key="SMG-1", source_marker="SMG-1", remote_ip="192.0.2.10")

    txs = agg.drain_ready(force_all=True)
    assert len(txs) == 1
    assert len(txs[0].reply_attrs) == 1
    assert txs[0].reply_attrs[0]["key"] == "Message-Authenticator"
    assert "\\n" in txs[0].reply_attrs[0]["value"]

    # Batched multi-message UDP datagram with two genuine `<PRI>` lines still splits into 2 lines
    batched = split_syslog_datagram_lines(
        "<14> <smg1016m>  08:52:35.100000  [INFO] line one\n"
        "<14> <smg1016m>  08:52:35.200000  [INFO] line two\n"
    )
    assert len(batched) == 2


@pytest.mark.asyncio
async def test_antifraud_servers_settings_multiserver_cdr_and_late_failover_backfill(
    smg_syslog_client: tuple[Any, AsyncClient],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end test: configure 3 RADIUS servers in settings, ingest CDR first, then late Syslog failover
    (`Dev timeout -> Prod accept`), verify all 5 CDR columns update and modal returns named server timeline."""
    app, client = smg_syslog_client
    pool = app.state.db.require_pool()

    archive_dir = tmp_path / "syslog_multiserver"
    archive_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "oss_syslog_archive_dir", str(archive_dir))

    dev_ip = "198.51.100.10"
    prod_ip = "198.51.100.11"
    parking_ip = "203.0.113.10"

    # 1. Save SMG source + 3 named AntiFraud RADIUS servers in settings
    save_res = await client.put(
        f"/api/block-groups/{SMG_CDR_GROUP_ID}/settings",
        json={
            "values": {
                "smg_sources": [
                    {
                        "node_name": "Москва",
                        "address": "192.0.2.10",
                        "marker": "SMG-MSK-01",
                        "timezone": "Europe/Moscow",
                    }
                ],
                "syslog_enabled": True,
                "syslog_allowed_ips": "",
                "syslog_db_retention_days": 7,
                "antifraud_servers": [
                    {"name": "Dev Callhose", "address": dev_ip, "role": "dev"},
                    {"name": "Prod Callhose", "address": prod_ip, "role": "prod"},
                    {"name": "Parking", "address": parking_ip, "role": "parking"},
                ],
            }
        },
    )
    assert save_res.status_code == 200, save_res.text

    # 2. Ingest CDR BEFORE Syslog arrives (tests late failover backfill `Timeout -> Пропущен`)
    from blocks.rtu_cdr.ftp_config import CsvParseOptions
    from blocks.smg_cdr.config import SmgSourceConfig

    call_sid = "11000444 6ad22499 cb71df5e 013ba999"
    headers = [f.csv_header for f in SMG_CDR_FIELDS]

    def _row(overrides: dict[str, str]) -> list[str]:
        vals = [""] * len(SMG_CDR_FIELDS)
        idx = {f.key: i for i, f in enumerate(SMG_CDR_FIELDS)}
        for k, v in overrides.items():
            vals[idx[k]] = v
        return vals

    row_cdr = _row(
        {
            "device_sign": "SMG-MSK-01",
            "setup_time": "2026-12-28 17:10:00",
            "connect_time": "2026-12-28 17:10:02",
            "disconnect_time": "2026-12-28 17:10:30",
            "duration": "28",
            "release_cause": "16",
            "call_release_info": "normal clearing",
            "release_side_mark": "calling",
            "incoming_type": "trunk-SIP",
            "incoming_description": "101_Moscow_RTU",
            "outgoing_type": "trunk-SIP",
            "outgoing_description": "202_Carrier_Out",
            "incoming_cgpn": "79990001122",
            "outgoing_cgpn": "79990001122",
            "incoming_cdpn": "74950003344",
            "outgoing_cdpn": "74950003344",
            "sequence_number": "2001",
            "radius_acct_session_id": call_sid,
        }
    )
    row_cdr_rejected = _row(
        {
            "device_sign": "SMG-MSK-01",
            "setup_time": "2026-12-28 17:09:00",
            "disconnect_time": "2026-12-28 17:09:01",
            "duration": "0",
            "release_cause": "21",
            "call_release_info": "call rejected",
            "release_side_mark": "system",
            "incoming_type": "trunk-SIP",
            "incoming_description": "101_Moscow_RTU",
            "outgoing_type": "trunk-SIP",
            "outgoing_description": "202_Carrier_Out",
            "incoming_cgpn": "79990001122",
            "outgoing_cgpn": "79990001122",
            "incoming_cdpn": "74950004455",
            "outgoing_cdpn": "74950004455",
            "sequence_number": "2000",
            "rejecting_radius_server": f"{parking_ip},1812,3",
        }
    )
    cdr_path = tmp_path / "smg_multiserver_late.cdr"
    cdr_bytes = (
        ";".join(headers)
        + "\n"
        + ";".join(row_cdr_rejected)
        + "\n"
        + ";".join(row_cdr)
        + "\n"
    ).encode("utf-8")
    cdr_path.write_bytes(cdr_bytes)
    file_id = await register_received_file(
        pool,
        filename=cdr_path.name,
        spool_path=str(cdr_path),
        remote_ip="192.0.2.10",
        size_bytes=len(cdr_bytes),
        sha256=hashlib.sha256(cdr_bytes).hexdigest(),
    )
    ing_res = await ingest_smg_file_record(
        pool,
        file_id,
        CsvParseOptions(),
        {"SMG-MSK-01": SmgSourceConfig("Москва", "192.0.2.10", "SMG-MSK-01", "Europe/Moscow", 0)},
    )
    assert ing_res["status"] == "loaded"

    # 3. Now stream Syslog: FIRST Dev Callhose times out and flushes, THEN Prod Callhose answers Accept in 42 ms!
    runtime = SmgSyslogRuntime(pool, archive_dir=archive_dir, udp_port=5514)
    await runtime.reload_config()
    t0 = datetime(2026, 12, 28, 14, 10, 0, tzinfo=timezone.utc)

    first_batch = [
        f"<14> <smg1016m>  17:10:00.100000  [INFO] [C0099AA] Port SIPT:0001. Set UniqueTag: '{call_sid}'",
        f"<14> <smg1016m>  17:10:00.110000  [INFO] [C0099AA] Access request ID[077]. Group[0] Server[0]: {dev_ip}:1812:Sec1",
        "<14> <smg1016m>  17:10:00.120000  [INFO] [C0099AA] Request ID [077] is sent",
        "<14> <smg1016m>  17:10:00.125000  [INFO] [C0099AA] -- RADIUS. Accs-Request [077] --",
        "<14> <smg1016m>  17:10:00.125000  [INFO] [C0099AA] Calling-Station-Id               = '79990001122'",
        "<14> <smg1016m>  17:10:00.125000  [INFO] [C0099AA] Called-Station-Id                = '74950003344'",
        f"<14> <smg1016m>  17:10:00.125000  [INFO] [C0099AA] h323-conf-id                     = '{call_sid}'",
        "<14> <smg1016m>  17:10:00.125000  [INFO] [C0099AA] Cisco-AVPair                     = 'xpgk-request-type=number'",
        "<14> <smg1016m>  17:10:01.120000  [INFO] [C0099AA] Request ID[077]. Retries are exhausted",
    ]
    for i, ln in enumerate(first_batch):
        runtime.handle_datagram(ln.encode("utf-8"), "192.0.2.10", received_at=t0 + timedelta(milliseconds=i * 100))
    await runtime.flush_once(force_antifraud=True)

    # After first flush alone, CDR shows `Нет ответа`
    det_mid = (
        await client.post(
            "/api/blocks/smg_cdr_details/rows",
            json={"custom_filters": {"month": "2026-12", "node": "SMG-MSK-01"}},
        )
    ).json()["rows"]
    assert det_mid[0]["antifraud_status"] == "Нет ответа"

    # Now second server (Prod Callhose) replies Accept in 42 ms
    second_batch = [
        f"<14> <smg1016m>  17:10:01.200000  [INFO] [C0099AA] Port SIPT:0001. Set UniqueTag: '{call_sid}'",
        f"<14> <smg1016m>  17:10:01.210000  [INFO] [C0099AA] Access request ID[079]. Group[0] Server[1]: {prod_ip}:1812:Sec1",
        "<14> <smg1016m>  17:10:01.220000  [INFO] [C0099AA] Request ID [079] is sent",
        "<14> <smg1016m>  17:10:01.262000  [INFO] [C0099AA] Request ID [079] got valid reply for accs (in 42 ms)",
        "<14> <smg1016m>  17:10:01.263000  [INFO] [C0099AA] Request ID [079] Accs-Reply [accept]. Time [43:42]",
    ]
    for i, ln in enumerate(second_batch):
        runtime.handle_datagram(ln.encode("utf-8"), "192.0.2.10", received_at=t0 + timedelta(seconds=1, milliseconds=200 + i * 20))
    await runtime.flush_once(force_antifraud=True)

    # 4. Verify `cdr_details` upgraded from `Нет ответа` -> `Пропущен`, `Повтор`, `Prod AF = "42"`!
    det_after = (
        await client.post(
            "/api/blocks/smg_cdr_details/rows",
            json={"custom_filters": {"month": "2026-12", "node": "SMG-MSK-01"}},
        )
    ).json()["rows"]
    row = det_after[0]
    assert row["antifraud_status"] == "Пропущен"
    assert row["antifraud_attempt_status"] == "Повтор"
    assert row["af_delay_dev"] is None
    assert row["af_delay_prod"] == "42"
    assert row["af_delay_parking"] is None

    # 5. Verify AntiFraud modal API returns full `summary` with server names & chronological attempts
    af_resp = await client.get(
        f"/api/smg-syslog/antifraud/by-cdr/{row['id']}",
        params={"call_time": f"{row['call_date']}T{row['call_hms']}"},
    )
    assert af_resp.status_code == 200
    af_data = af_resp.json()
    assert af_data["match_method"] == "session_id"
    assert len(af_data["transactions"]) == 2
    assert af_data["transactions"][0]["radius_server_name"] == "Dev Callhose"
    assert af_data["transactions"][0]["request_attrs_inherited"] is False
    assert len(af_data["transactions"][0]["request_attrs"]) == 4
    assert af_data["transactions"][1]["radius_server_name"] == "Prod Callhose"
    # Failover leg inherits primary request attributes cleanly when SMG omits duplicate dump
    assert af_data["transactions"][1]["request_attrs_inherited"] is True
    assert af_data["transactions"][1]["request_attrs_source_request_id"] == "077"
    assert len(af_data["transactions"][1]["request_attrs"]) == 4
    assert af_data["transactions"][1]["request_type"] == "number"
    summary = af_data["summary"]
    assert summary["category"] == "Пропущен"
    assert summary["exchange_status"] == "Повтор"
    assert summary["delays"] == {"dev": None, "prod": "42", "parking": None}
    assert [s["formatted_line"] for s in summary["servers"]] == [
        f"Dev Callhose {dev_ip} — нет ответа, повторы исчерпаны, запрос 077",
        f"Prod Callhose {prod_ip} — Access-Accept, 42 мс, запрос 079",
    ]
    assert f"{dev_ip}:1812:Sec1" in af_data["transactions"][0]["raw_lines"]
    assert f"{prod_ip}:1812:Sec1" in af_data["transactions"][1]["raw_lines"]

    # 6. Verify historical CDR rejection with SMG comma format `<IP>,1812,3` resolves server name cleanly
    rej_row = next(r for r in det_after if r["b_number"] == "74950004455")
    assert rej_row["antifraud_status"] == "Заблокирован"
    rej_resp = await client.get(
        f"/api/smg-syslog/antifraud/by-cdr/{rej_row['id']}",
        params={"call_time": f"{rej_row['call_date']}T{rej_row['call_hms']}"},
    )
    assert rej_resp.status_code == 200
    rej_data = rej_resp.json()
    assert rej_data["call"]["rejecting_radius_server"] == f"{parking_ip},1812,3"
    assert rej_data["call"]["rejecting_radius_server_name"] == "Parking"
    assert rej_data["summary"]["category"] == "Заблокирован"

    # 7. Verify all 3 delay columns appear when roles dev/prod/parking are assigned
    meta_all3 = (await client.get("/api/blocks/smg_cdr_details/meta")).json()
    assert meta_all3["dynamic_columns"] is True
    assert [c["key"] for c in meta_all3["columns"][-3:]] == [
        "af_delay_dev",
        "af_delay_prod",
        "af_delay_parking",
    ]
    assert len(meta_all3["columns"]) == 20

    # Seed a stale `af_delay_parking` value to verify background worker clears it when Parking -> `other`
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM core.sync_commands WHERE block_id = 'smg_cdr_details' AND action_id = 'refresh_antifraud'"
        )
        await conn.execute(
            "UPDATE block_smg_cdr.cdr_details SET af_delay_parking = '77' WHERE id = $1",
            int(row["id"]),
        )

    # 8. Switch Parking to `other` ("Без колонки"): save must be non-blocking, hide `Parking` column immediately,
    #    and enqueue deduplicated `refresh_antifraud` background worker command
    save_no_parking = await client.put(
        f"/api/block-groups/{SMG_CDR_GROUP_ID}/settings",
        json={
            "values": {
                "antifraud_servers": [
                    {"name": "Dev Callhose", "address": dev_ip, "role": "dev"},
                    {"name": "Prod Callhose", "address": prod_ip, "role": "prod"},
                    {"name": "Parking", "address": parking_ip, "role": "other"},
                ],
            }
        },
    )
    assert save_no_parking.status_code == 200, save_no_parking.text

    # Delay column `Parking` disappears immediately from `/meta`, `/rows`, and XLSX export
    meta_no_parking = (await client.get("/api/blocks/smg_cdr_details/meta")).json()
    no_parking_keys = [c["key"] for c in meta_no_parking["columns"]]
    assert len(no_parking_keys) == 19
    assert no_parking_keys[-2:] == ["af_delay_dev", "af_delay_prod"]
    assert "af_delay_parking" not in no_parking_keys

    rows_no_parking = (
        await client.post(
            "/api/blocks/smg_cdr_details/rows",
            json={"custom_filters": {"month": "2026-12", "node": "SMG-MSK-01"}},
        )
    ).json()["rows"]
    assert "af_delay_parking" not in rows_no_parking[0]
    assert rows_no_parking[0]["af_delay_prod"] == "42"

    xlsx_no_parking = await client.post(
        "/api/blocks/smg_cdr_details/export/xlsx",
        json={"custom_filters": {"month": "2026-12", "node": "SMG-MSK-01"}},
    )
    assert xlsx_no_parking.status_code == 200
    import io
    import openpyxl

    wb_np = openpyxl.load_workbook(io.BytesIO(xlsx_no_parking.content))
    ws_np = wb_np.active
    headers_np = [ws_np.cell(1, c).value for c in range(1, ws_np.max_column + 1)]
    assert len(headers_np) == 19
    assert "Parking" not in headers_np
    assert headers_np[-2:] == ["Dev AF", "Prod AF"]

    # Internal action is NOT callable via public HTTP endpoint
    pub_act = await client.post(
        "/api/blocks/smg_cdr_details/actions/refresh_antifraud",
        json={},
    )
    assert pub_act.status_code == 404

    # Verify background command was enqueued (not executed synchronously inside HTTP save)
    async with pool.acquire() as conn:
        pending_cmds = await conn.fetch(
            """
            SELECT id, status FROM core.sync_commands
            WHERE block_id = 'smg_cdr_details' AND action_id = 'refresh_antifraud'
            ORDER BY id ASC
            """
        )
        assert len(pending_cmds) == 1
        assert pending_cmds[0]["status"] == "pending"
        # Stale DB value not mutated synchronously inside HTTP save
        db_parking_before = await conn.fetchval(
            "SELECT af_delay_parking FROM block_smg_cdr.cdr_details WHERE id = $1",
            int(row["id"]),
        )
        assert db_parking_before == "77"

    # Execute queued command via BlockWorker and verify stale `af_delay_parking` is cleared in background
    from app.worker import BlockWorker

    worker = BlockWorker()
    worker.db = app.state.db
    worker.registry = app.state.registry
    await worker._process_pending_commands(wait=True)

    async with pool.acquire() as conn:
        done_cmd = await conn.fetchrow(
            """
            SELECT status, error FROM core.sync_commands
            WHERE id = $1
            """,
            int(pending_cmds[0]["id"]),
        )
        assert done_cmd["status"] == "done"
        assert done_cmd["error"] is None
        db_after = await conn.fetchrow(
            "SELECT af_delay_dev, af_delay_prod, af_delay_parking FROM block_smg_cdr.cdr_details WHERE id = $1",
            int(row["id"]),
        )
        assert db_after["af_delay_dev"] is None
        assert db_after["af_delay_prod"] == "42"
        assert db_after["af_delay_parking"] is None

    # Re-saving without changing roles must NOT enqueue another `refresh_antifraud` command
    resave_same = await client.put(
        f"/api/block-groups/{SMG_CDR_GROUP_ID}/settings",
        json={"values": {"syslog_db_retention_days": 7}},
    )
    assert resave_same.status_code == 200
    async with pool.acquire() as conn:
        still_pending = await conn.fetchval(
            """
            SELECT COUNT(*) FROM core.sync_commands
            WHERE block_id = 'smg_cdr_details' AND action_id = 'refresh_antifraud' AND status = 'pending'
            """
        )
        assert int(still_pending) == 0

    # Modal still resolves Parking server name even with role `other`
    rej_resp2 = await client.get(
        f"/api/smg-syslog/antifraud/by-cdr/{rej_row['id']}",
        params={"call_time": f"{rej_row['call_date']}T{rej_row['call_hms']}"},
    )
    assert rej_resp2.status_code == 200
    assert rej_resp2.json()["call"]["rejecting_radius_server_name"] == "Parking"

    # Verify migration 012 dropped the 3 redundant descending sort indexes on `block_smg_cdr`
    async with pool.acquire() as conn:
        for dropped_idx in (
            "block_smg_cdr.idx_smg_cdr_details_marker_time_id",
            "block_smg_cdr.idx_smg_cdr_raw_marker_time_id",
            "block_smg_cdr.idx_smg_cdr_files_received_at",
        ):
            assert await conn.fetchval("SELECT to_regclass($1) IS NULL", dropped_idx) is True
