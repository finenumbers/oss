from __future__ import annotations

import ftplib
import gzip
import io
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import openpyxl
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.core.block_contract import CollectorContext
from app.core.ftp_receiver import (
    FtpAccountSpec,
    MultiAccountFtpStore,
    create_multi_account_ftp_server,
)
from app.main import create_app
from blocks.rtu_cdr.ftp_config import CsvParseOptions, FtpRuntimeConfig, RTU_CDR_GROUP_ID
from blocks.rtu_cdr.ingest import archive_incoming_file, compute_file_sha256
from blocks.smg_cdr.config import (
    SMG_CDR_DETAILS_BLOCK_ID,
    SMG_CDR_GROUP_ID,
    SMG_CDR_RAW_BLOCK_ID,
    SmgSourceConfig,
    check_smg_cdr_ftp_connection,
)
from blocks.smg_cdr.details_service import (
    backfill_missing_smg_cdr_details,
    build_smg_cdr_detail_record,
    classify_smg_call_category,
    compute_smg_call_status,
    compute_smg_wait_sec,
    format_smg_release_code,
    format_smg_release_side,
    is_rtu_trunk_name,
    startup_backfill_smg_cdr_details,
)
from blocks.smg_cdr.ingest import (
    collect_pending_smg_cdr_files,
    parse_smg_cdr_csv,
    parse_unmodified_wall_clock,
    register_received_file,
    resolve_source_by_remote_ip,
)
from blocks.smg_cdr.schema import (
    SMG_CDR_FIELDS,
    coerce_smg_cdr_row,
    map_smg_csv_headers_to_schema,
)
from blocks.smg_cdr.scope import (
    ALL_FILES_NODE_VALUE,
    UNASSIGNED_NODE_VALUE,
    VIEW_KEY_DETAILS,
    VIEW_KEY_FILES,
    VIEW_KEY_RAW,
    rebuild_monthly_node_stats,
)
from tests.conftest import bypass_auth_for_test

_SMG_52_HEADER_LINE = ";".join(f.csv_header for f in SMG_CDR_FIELDS) + ";"
_SMG_50_HEADER_LINE = ";".join(f.csv_header for f in SMG_CDR_FIELDS[:50]) + ";"


def _make_smg_csv_row(
    *,
    num_cols: int = 52,
    trailing_semicolon: bool = True,
    **overrides: str,
) -> str:
    vals: list[str] = []
    for spec in SMG_CDR_FIELDS[:num_cols]:
        vals.append(overrides.get(spec.key, ""))
    line = ";".join(vals)
    return f"{line};" if trailing_semicolon else line


def test_smg_cdr_parser_canonical_schema_and_unmodified_wall_clock() -> None:
    # 1. Strictly unmodified wall-clock parsing (never shifts timezone, ignores zero dates)
    assert parse_unmodified_wall_clock("2026-12-22 23:45:10") == datetime(2026, 12, 22, 23, 45, 10)
    assert parse_unmodified_wall_clock("2026-12-22 23:45:10+07:00") == datetime(2026, 12, 22, 23, 45, 10)
    assert parse_unmodified_wall_clock("22.12.2026 08:05:01") == datetime(2026, 12, 22, 8, 5, 1)
    assert parse_unmodified_wall_clock("20261222193005") == datetime(2026, 12, 22, 19, 30, 5)
    assert parse_unmodified_wall_clock("0000-00-00 00:00:00") is None
    assert parse_unmodified_wall_clock("not-a-date") is None

    # 2. Parse 52-column Eltex SMG-1016M CSV with banner, trailing ';', CP1251 + gzip
    raw_text = (
        "SMG1016M. CDR. File started at '20261222101500'\n"
        f"{_SMG_52_HEADER_LINE}\n"
        + _make_smg_csv_row(
            device_sign="SMG-NSK-01",
            setup_time="2026-12-22 23:45:10",
            connect_time="2026-12-22 23:45:12",
            disconnect_time="2026-12-22 23:45:54",
            duration="42",
            release_cause="16",
            call_release_info="user answer",
            incoming_type="trunk-SS7",
            incoming_description="10053_Тест_Оператор",
            outgoing_type="trunk-SIP",
            outgoing_description="TRK01_Test_RTU",
            incoming_cgpn="9139001122",
            outgoing_cgpn="79139001122",
            incoming_cdpn="3832001122",
            outgoing_cdpn="73832001122",
            incoming_ss7_cic="43",
            incoming_e1_stream="1",
            incoming_e1_channel="31",
            sequence_number="20261222100000-00001",
            unique_tag_id="110001be 6b2a8732 0d4d202a 38de9dd3",
            time_in_queue="0",
        )
        + "\n"
    )
    gz_bytes = gzip.compress(raw_text.encode("cp1251"))
    parsed = parse_smg_cdr_csv(
        gz_bytes,
        filename="20261222101500.cdr.gz",
        options=CsvParseOptions(delimiter=";", quotechar='"', encoding="auto"),
    )
    assert parsed.is_empty is False
    assert parsed.encoding == "cp1251"
    assert parsed.delimiter == ";"
    assert parsed.file_header_line == "SMG1016M. CDR. File started at '20261222101500'"
    assert len(parsed.headers) == 52
    assert parsed.headers[0] == "Device Sign"
    assert parsed.headers[-1] == "Redirection type"

    hdr_map, extra_idx = map_smg_csv_headers_to_schema(parsed.headers)
    assert len(hdr_map) == 52
    assert extra_idx == []

    call_dt, rec = coerce_smg_cdr_row(
        file_id=1,
        source_marker="SMG-NSK-01",
        source_node_name="Новосибирск",
        source_address="192.0.2.10",
        source_timezone="Asia/Novosibirsk",
        filename="20261222101500.cdr.gz",
        line_no=3,
        cells=parsed.rows[0][1],
        header_to_canonical=hdr_map,
        extra_indices=extra_idx,
        fallback_dt=datetime(2026, 12, 22, 0, 0, 0),
    )
    assert call_dt == datetime(2026, 12, 22, 23, 45, 10)
    # record layout: file_id, marker, node, addr, tz, call_time, record_uid, file, line_no, 52 fields, extra_fields
    assert rec[6] == "20261222100000-00001|110001be 6b2a8732 0d4d202a 38de9dd3"
    assert rec[9] == "SMG-NSK-01"  # device_sign
    assert rec[10] == datetime(2026, 12, 22, 23, 45, 10)  # setup_time
    assert rec[13] == 42  # duration (int)
    assert rec[14] == 16  # release_cause (int)
    assert rec[29] == 43  # incoming_ss7_cic (int)
    assert rec[37] == 1  # incoming_e1_stream (smallint)
    assert rec[38] == 31  # incoming_e1_channel (smallint)
    assert rec[59] == 0  # time_in_queue (int)
    assert rec[-1] is None  # extra_fields

    # 3. Empty file with trailing ';' preserves exact headers without phantom column
    empty_bytes = (
        "SMG1016M. CDR. File started at '20261222110000'\n"
        f"{_SMG_50_HEADER_LINE}\n"
    ).encode("utf-8-sig")
    parsed_empty = parse_smg_cdr_csv(empty_bytes, filename="empty.cdr")
    assert parsed_empty.is_empty is True
    assert len(parsed_empty.headers) == 50
    assert parsed_empty.headers[-1] == "Called NAI original"

    # 4. Trailing blank header WITH real data in at least one row MUST NOT be dropped (goes to extra_fields)
    trailing_with_data_bytes = (
        "Device Sign;Setup time;\n"
        "gw1;2026-12-22 14:05:17;extra_val\n"
    ).encode("utf-8")
    parsed_with_data = parse_smg_cdr_csv(trailing_with_data_bytes, filename="with_data.cdr")
    assert parsed_with_data.headers == ("Device Sign", "Setup time", "Колонка 3")
    hdr_map2, extra_idx2 = map_smg_csv_headers_to_schema(parsed_with_data.headers)
    assert extra_idx2 == [(2, "Колонка 3")]
    _, rec2 = coerce_smg_cdr_row(
        file_id=1,
        source_marker="gw1",
        source_node_name="Узел-1",
        source_address="192.0.2.10",
        source_timezone="UTC",
        filename="with_data.cdr",
        line_no=2,
        cells=parsed_with_data.rows[0][1],
        header_to_canonical=hdr_map2,
        extra_indices=extra_idx2,
        fallback_dt=datetime(2026, 12, 22, 0, 0, 0),
    )
    assert rec2[-1] == '{"Колонка 3": "extra_val"}'

    # 5. resolve_source_by_remote_ip handles IPv4, IPv4-mapped IPv6, and refuses ambiguous shared IPs
    s_gw1 = SmgSourceConfig(node_name="Узел-1", address="192.0.2.10", marker="gw1", timezone="UTC")
    s_gw2 = SmgSourceConfig(node_name="Узел-2", address="198.51.100.20", marker="gw2", timezone="Europe/Moscow")
    by_marker = {"gw1": s_gw1, "gw2": s_gw2}
    assert resolve_source_by_remote_ip("192.0.2.10", by_marker) == s_gw1
    assert resolve_source_by_remote_ip("::ffff:192.0.2.10", by_marker) == s_gw1
    assert resolve_source_by_remote_ip("203.0.113.99", by_marker) is None
    assert resolve_source_by_remote_ip(None, by_marker) is None

    s_dup = SmgSourceConfig(node_name="Дубль", address="192.0.2.10", marker="dup", timezone="UTC")
    assert resolve_source_by_remote_ip("192.0.2.10", {"gw1": s_gw1, "dup": s_dup}) is None


def test_smg_cdr_details_pure_transform_helpers() -> None:
    # 1. RTU trunk detection & category classification
    assert is_rtu_trunk_name("TRK01_NodeA_RTU") is True
    assert is_rtu_trunk_name("PBX_A_RTU") is True
    assert is_rtu_trunk_name("PBX_B_RTU") is True
    assert is_rtu_trunk_name("TRK02_Carrier_A") is False
    assert is_rtu_trunk_name("TRK03_Carrier_B") is False
    assert is_rtu_trunk_name(None) is False

    assert classify_smg_call_category("TRK03_Carrier_B", "TRK01_NodeB_RTU") == "Входящий"
    assert classify_smg_call_category("TRK01_NodeA_RTU", "TRK02_Carrier_A") == "Исходящий"
    assert classify_smg_call_category("TRK01_A_RTU", "TRK01_B_RTU") == "Внутренний"
    assert classify_smg_call_category("Carrier_A", "Carrier_B") == "Транзит"
    assert classify_smg_call_category("TRK03_Carrier_B", None) == "Входящий"
    assert classify_smg_call_category("TRK01_NodeA_RTU", None) == "Исходящий"

    # 2. Status & wait_sec
    assert compute_smg_call_status(1) == "Успешный"
    assert compute_smg_call_status(0) == "Неуспешный"
    t0 = datetime(2026, 12, 22, 17, 10, 0)
    t1 = datetime(2026, 12, 22, 17, 10, 5)
    t2 = datetime(2026, 12, 22, 17, 10, 40)
    assert compute_smg_wait_sec(t0, t1, t2) == 5
    assert compute_smg_wait_sec(t0, None, t1) == 5
    assert compute_smg_wait_sec(t1, t0, t2) == 0  # clamp negative skew
    assert compute_smg_wait_sec(None, t1, t2) is None

    # 3. Release code & release side
    assert format_smg_release_code(16, "user answer") == "16 — user answer"
    assert format_smg_release_code(17, "user busy") == "17 — user busy"
    assert format_smg_release_code(34, None) == "34"
    assert format_smg_release_code(None, "timeout") == "timeout"

    assert format_smg_release_side("originate") == "Абонент А"
    assert format_smg_release_side("answer") == "Абонент Б"
    assert format_smg_release_side("system") == "Шлюз"
    assert format_smg_release_side("internal") == "Шлюз"
    assert format_smg_release_side("INTERNAL") == "Шлюз"
    assert format_smg_release_side("custom") == "custom"

    # 4. Full detail tuple assembly (15 detail columns + 4 keys + release_success = 20 items)
    call_dt, rec = build_smg_cdr_detail_record(
        {
            "file_id": 7,
            "source_marker": "moscow",
            "call_time": t0,
            "record_uid": "seq1|tag1",
            "setup_time": t0,
            "connect_time": t1,
            "disconnect_time": t2,
            "duration": 35,
            "release_cause": 16,
            "call_release_info": "user answer",
            "release_side_mark": "originate",
            "incoming_description": "TRK02_Carrier_A",
            "outgoing_description": "TRK01_NodeA_RTU",
            "incoming_cgpn": "9000000001",
            "outgoing_cgpn": "79000000001",
            "incoming_cdpn": "4950000002",
            "outgoing_cdpn": "74950000002",
            "incoming_redirecting_number": "74950009999",
            "outgoing_redirecting_number": None,
        },
        description_by_number={
            "79000000001": "ООО Тест А",
            "84950000002": "ООО Тест Б (8-префикс)",
        },
    )
    assert call_dt == t0
    assert len(rec) == 27
    assert rec[20] is None  # radius_acct_session_id
    assert rec[21] is None  # rejecting_radius_server
    assert rec[22] == "Нет"  # antifraud_status
    assert rec[23] is None  # antifraud_attempt_status
    assert rec[24] is None  # af_delay_dev
    assert rec[25] is None  # af_delay_prod
    assert rec[26] is None  # af_delay_parking
    assert rec[4] == t0.date()
    assert rec[5] == "17:10:00"
    assert rec[6] == "Входящий"
    assert rec[7] == "Успешный"
    assert rec[8] == "79000000001"
    assert rec[9] == "ООО Тест А"
    assert rec[10] == "74950000002"
    assert rec[11] == "ООО Тест Б (8-префикс)"
    assert rec[12] == "74950009999"
    assert rec[13] == 35
    assert rec[14] == 5
    assert rec[15] == "TRK02_Carrier_A"
    assert rec[16] == "TRK01_NodeA_RTU"
    assert rec[17] == "16 — user answer"
    assert rec[18] == "Абонент А"
    assert rec[19] is True

    # Without description_by_number, party columns stay None
    _, rec_no_desc = build_smg_cdr_detail_record(
        {
            "file_id": 7,
            "source_marker": "moscow",
            "call_time": t0,
            "record_uid": "seq2|tag2",
            "duration": 10,
            "outgoing_cgpn": "79000000001",
            "outgoing_cdpn": "74950000002",
        }
    )
    assert rec_no_desc[9] is None
    assert rec_no_desc[11] is None


@pytest.mark.asyncio
async def test_multi_account_ftp_server_isolation_and_selfcheck(tmp_path: Path) -> None:
    store = MultiAccountFtpStore(tmp_path / "spool")

    async def _noop_register(**_kwargs) -> int:
        return 1

    rtu_spec = FtpAccountSpec(
        account_id="rtu_cdr",
        group_id="rtu_cdr",
        worker_block_id="rtu_cdr_raw",
        register_file_fn=_noop_register,
        spool_subdir="",
        welcome_label="RTU CDR",
    )
    smg_spec = FtpAccountSpec(
        account_id="smg_cdr",
        group_id="smg_cdr",
        worker_block_id="smg_cdr_raw",
        register_file_fn=_noop_register,
        spool_subdir="smg_cdr",
        welcome_label="SMG CDR",
    )
    store.update_account(
        rtu_spec,
        FtpRuntimeConfig(
            enabled=True,
            login="rtu_user",
            password="rtu_secret_password",
            upload_dir="/rtu",
            allowed_networks=(),
            passive_host="",
        ),
    )
    store.update_account(
        smg_spec,
        FtpRuntimeConfig(
            enabled=True,
            login="smg_user",
            password="smg_secret_password",
            upload_dir="/smg",
            allowed_networks=(),
            passive_host="",
        ),
    )

    received: list[tuple[str, str, bytes]] = []

    def _on_file(account_id: str, path: Path, filename: str, _remote_ip: str | None) -> None:
        received.append((account_id, filename, path.read_bytes()))

    server = create_multi_account_ftp_server(
        bind_host="127.0.0.1",
        bind_port=0,
        store=store,
        pasv_min=32100,
        pasv_max=32120,
        max_file_bytes=5_000_000,
        on_completed_file=_on_file,
    )
    port = server.socket.getsockname()[1]
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"timeout": 0.2, "blocking": True, "handle_exit": False},
        daemon=True,
    )
    thread.start()
    try:
        # 1. Upload via RTU account
        ftp1 = ftplib.FTP()
        ftp1.connect("127.0.0.1", port, timeout=5)
        ftp1.login("rtu_user", "rtu_secret_password")
        ftp1.set_pasv(True)
        ftp1.cwd("/rtu")
        ftp1.storbinary("STOR rtu_call.csv", io.BytesIO(b"cdr_id\n1\n"))
        ftp1.quit()

        # 2. Upload via SMG account (atomic .tmp -> RNTO .cdr)
        ftp2 = ftplib.FTP()
        ftp2.connect("127.0.0.1", port, timeout=5)
        ftp2.login("smg_user", "smg_secret_password")
        ftp2.set_pasv(True)
        ftp2.cwd("/smg")
        ftp2.storbinary(
            "STOR smg_call.cdr.tmp",
            io.BytesIO(b"Device Sign;Setup time\nSMG-1;2026-12-22 10:00:00\n"),
        )
        ftp2.rename("smg_call.cdr.tmp", "smg_call.cdr")
        ftp2.quit()

        # 3. Anonymous rejected
        ftp_anon = ftplib.FTP()
        ftp_anon.connect("127.0.0.1", port, timeout=5)
        with pytest.raises(ftplib.error_perm):
            ftp_anon.login("anonymous", "anon@test")
        ftp_anon.close()

        # 4. Self-check helper for SMG succeeds
        check = await check_smg_cdr_ftp_connection(
            {
                "ftp_enabled": "true",
                "ftp_login": "smg_user",
                "ftp_password": "smg_secret_password",
                "ftp_upload_dir": "/smg",
            },
            host="127.0.0.1",
            port=port,
        )
        assert check.ok is True
        assert "SMG-1016M" in check.message

        deadline = time.monotonic() + 3.0
        while len(received) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)

        assert len(received) == 2
        by_acc = {acc: (fname, data) for acc, fname, data in received}
        assert by_acc["rtu_cdr"][0] == "rtu_call.csv"
        assert by_acc["smg_cdr"][0] == "smg_call.cdr"
        assert b"SMG-1" in by_acc["smg_cdr"][1]
    finally:
        server.close_all()
        thread.join(timeout=3.0)


@pytest_asyncio.fixture
async def smg_cdr_client():
    app = create_app(run_startup_hooks=True)
    bypass_auth_for_test(app)
    async with app.router.lifespan_context(app):
        pool = app.state.db.require_pool()
        async with pool.acquire() as conn:
            saved_smg_settings = await conn.fetch(
                """
                SELECT setting_key, value, is_secret
                FROM core.block_group_settings
                WHERE group_id = $1
                """,
                SMG_CDR_GROUP_ID,
            )
            saved_rtu_settings = await conn.fetch(
                """
                SELECT setting_key, value, is_secret
                FROM core.block_group_settings
                WHERE group_id = $1
                """,
                RTU_CDR_GROUP_ID,
            )
            saved_sources = await conn.fetch(
                "SELECT source_marker, node_name, address, timezone, sort_order FROM block_smg_cdr.sources"
            )
            existing_file_ids = {
                int(r["id"])
                for r in await conn.fetch("SELECT id FROM block_smg_cdr.ingested_files")
            }

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            try:
                yield client, app
            finally:
                async with pool.acquire() as conn:
                    async with conn.transaction():
                        for gid, rows in (
                            (SMG_CDR_GROUP_ID, saved_smg_settings),
                            (RTU_CDR_GROUP_ID, saved_rtu_settings),
                        ):
                            await conn.execute(
                                "DELETE FROM core.block_group_settings WHERE group_id = $1",
                                gid,
                            )
                            for r in rows:
                                await conn.execute(
                                    """
                                    INSERT INTO core.block_group_settings (group_id, setting_key, value, is_secret)
                                    VALUES ($1, $2, $3, $4)
                                    """,
                                    gid,
                                    r["setting_key"],
                                    r["value"],
                                    r["is_secret"],
                                )
                        if not existing_file_ids:
                            await conn.execute("DELETE FROM block_smg_cdr.ingested_files")
                        else:
                            await conn.execute(
                                "DELETE FROM block_smg_cdr.ingested_files WHERE NOT (id = ANY($1::bigint[]))",
                                list(existing_file_ids),
                            )
                        await conn.execute("DELETE FROM block_smg_cdr.sources")
                        for s in saved_sources:
                            await conn.execute(
                                """
                                INSERT INTO block_smg_cdr.sources (
                                    source_marker, node_name, address, timezone, sort_order
                                )
                                VALUES ($1, $2, $3, $4, $5)
                                """,
                                s["source_marker"],
                                s["node_name"],
                                s["address"],
                                s["timezone"],
                                s["sort_order"],
                            )
                        await conn.execute("DELETE FROM block_rtu.equipment WHERE id >= 990000")
                        await rebuild_monthly_node_stats(conn, view_key=VIEW_KEY_RAW)
                        await rebuild_monthly_node_stats(conn, view_key=VIEW_KEY_DETAILS)
                        await rebuild_monthly_node_stats(conn, view_key=VIEW_KEY_FILES)


@pytest.mark.asyncio
async def test_smg_cdr_e2e_typed_partitioned_sources_unknown_dual_scope_and_xlsx(
    smg_cdr_client,
    tmp_path: Path,
) -> None:
    client, app = smg_cdr_client
    pool = app.state.db.require_pool()
    spool_dir = tmp_path / "smg_spool"
    spool_dir.mkdir(parents=True, exist_ok=True)

    # 0. Verify canonical tables are monthly-partitioned in PostgreSQL (`relkind = 'p'`)
    async with pool.acquire() as conn:
        for tbl in ("raw_cdrs", "cdr_details"):
            relkind = await conn.fetchval(
                """
                SELECT c.relkind::text
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'block_smg_cdr' AND c.relname = $1
                """,
                tbl,
            )
            assert relkind == "p"

    # 1. Catalog placement: Трафик SMG right after Трафик РТУ and before Нумерация
    catalog = (await client.get("/api/blocks")).json()
    group_ids = [g["id"] for g in catalog["groups"]]
    assert group_ids.index("smg_cdr") == group_ids.index("rtu_cdr") + 1
    assert group_ids.index("numbering") == group_ids.index("smg_cdr") + 1
    smg_blocks = [b for b in catalog["blocks"] if b["group_id"] == "smg_cdr"]
    assert [b["id"] for b in smg_blocks] == [
        SMG_CDR_DETAILS_BLOCK_ID,
        SMG_CDR_RAW_BLOCK_ID,
        "smg_parking",
        "smg_syslog",
    ]
    assert [b["title"] for b in smg_blocks] == ["Детализация", "Сырые данные", "Паркинг", "Syslog"]

    # 2. Settings API: structured list field + validation (duplicate node_name/marker, FTP login collision)
    s_get = await client.get("/api/block-groups/smg_cdr/settings")
    assert s_get.status_code == 200
    s_data = s_get.json()
    assert s_data["group_title"] == "Трафик SMG"
    sources_field = next(f for f in s_data["fields"] if f["key"] == "smg_sources")
    assert sources_field["type"] == "items_list"
    assert [c["key"] for c in sources_field["list_columns"]] == [
        "node_name",
        "address",
        "marker",
        "timezone",
    ]
    assert [ct["id"] for ct in s_data["connection_tests"]] == [
        "smg_cdr_ftp_selfcheck",
        "smg_syslog_selfcheck",
        "smg_parking_ssh_selfcheck",
    ]

    # Duplicate marker rejected
    bad_dup = await client.put(
        "/api/block-groups/smg_cdr/settings",
        json={
            "values": {
                "smg_sources": [
                    {
                        "node_name": "Новосибирск",
                        "address": "10.10.1.1",
                        "marker": "SMG-DUP",
                        "timezone": "Asia/Novosibirsk",
                    },
                    {
                        "node_name": "Москва",
                        "address": "10.20.2.2",
                        "marker": "SMG-DUP",
                        "timezone": "Europe/Moscow",
                    },
                ]
            }
        },
    )
    assert bad_dup.status_code == 400

    # FTP login collision with rtu_cdr rejected
    await client.put(
        "/api/block-groups/rtu_cdr/settings",
        json={"values": {"ftp_login": "shared_login_test"}},
    )
    bad_login = await client.put(
        "/api/block-groups/smg_cdr/settings",
        json={"values": {"ftp_login": "shared_login_test"}},
    )
    assert bad_login.status_code == 400
    assert "Трафик РТУ" in bad_login.json()["detail"]

    # Save 2 valid SMG sources + unique FTP login
    s_put = await client.put(
        "/api/block-groups/smg_cdr/settings",
        json={
            "values": {
                "smg_sources": [
                    {
                        "node_name": "Новосибирск",
                        "address": "10.10.1.1",
                        "marker": "SMG-NSK-01",
                        "timezone": "Asia/Novosibirsk",
                    },
                    {
                        "node_name": "Москва",
                        "address": "10.20.2.2",
                        "marker": "SMG-MSK-01",
                        "timezone": "Europe/Moscow",
                    },
                ],
                "ftp_enabled": True,
                "ftp_login": "smg_cdr_test",
                "ftp_password": "smg_password_123",
                "cdr_delimiter": ";",
            }
        },
    )
    assert s_put.status_code == 200
    saved_sources = next(f for f in s_put.json()["fields"] if f["key"] == "smg_sources")["value"]
    assert len(saved_sources) == 2
    assert saved_sources[0]["node_name"] == "Новосибирск"

    # 3. Helper to drop a file into spool and register it
    now_utc = datetime.now(timezone.utc)
    curr_year, curr_month = now_utc.year, now_utc.month
    curr_ym = f"{curr_year:04d}-{curr_month:02d}"
    prev_year, prev_month = (curr_year - 1, 12) if curr_month == 1 else (curr_year, curr_month - 1)
    prev_ym = f"{prev_year:04d}-{prev_month:02d}"

    async def _stage_and_register(filename: str, content: str, ip: str) -> int:
        raw_path = tmp_path / filename
        raw_path.write_text(content, encoding="utf-8")
        sha256, size_bytes = compute_file_sha256(raw_path)
        archived = archive_incoming_file(raw_path, spool_dir, filename)
        return await register_received_file(
            pool,
            filename=filename,
            spool_path=str(archived),
            remote_ip=ip,
            size_bytes=size_bytes,
            sha256=sha256,
        )

    # Seed RTU equipment descriptions for SMG party lookup across all nodes (cleaned up in finally)
    test_eq_ids = [990001, 990002, 990003, 990004]
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM block_rtu.equipment WHERE id = ANY($1::int[])",
            test_eq_ids,
        )
        await conn.executemany(
            """
            INSERT INTO block_rtu.equipment (
                id, enabled, name, description, equipment_type_code, endpoint_number, reg_login
            )
            VALUES ($1, TRUE, $2, $3, 6, $4, $5)
            """,
            [
                (990001, "eq_nsk_a", "ООО НСК Клиент А", "73832000001", None),
                (990002, "eq_nsk_b", "ООО НСК Клиент Б", "89000000001", None),
                (990003, "eq_msk_a", "ООО Москва Клиент А", None, "74950000001"),
                (990004, "eq_ekb_b", "ООО ЕКБ Клиент Б", "79120000001", None),
            ],
        )

    # 3a. 50-col SMG file from Novosibirsk (UTC+7, local wall-clock 23:45:10 — MUST NOT shift to UTC!)
    await _stage_and_register(
        "nsk_dec.cdr",
        (
            f"SMG1016M. CDR. File started at '{curr_year:04d}{curr_month:02d}22234500'\n"
            f"{_SMG_50_HEADER_LINE}\n"
            + _make_smg_csv_row(
                num_cols=50,
                device_sign="SMG-NSK-01",
                setup_time=f"{curr_ym}-22 23:45:10",
                connect_time=f"{curr_ym}-22 23:45:11",
                disconnect_time=f"{curr_ym}-22 23:46:16",
                duration="65",
                release_cause="16",
                call_release_info="user answer",
                incoming_type="trunk-SIP",
                incoming_description="TRK03_Carrier_B",
                outgoing_type="trunk-SIP",
                outgoing_description="TRK01_NodeB_RTU",
                incoming_cgpn="3832000001",
                outgoing_cgpn="73832000001",
                incoming_cdpn="9000000001",
                outgoing_cdpn="79000000001",
                release_side_mark="originate",
                incoming_sip_call_id="carrier-leg-1@carrier",
                outgoing_sip_call_id="rtu-leg-1@smg",
                sequence_number="20261222-nsk-1",
            )
            + "\n"
            + _make_smg_csv_row(
                num_cols=50,
                device_sign="SMG-NSK-01",
                setup_time=f"{curr_ym}-22 23:55:00",
                connect_time=f"{curr_ym}-22 23:55:00",
                disconnect_time=f"{curr_ym}-22 23:55:00",
                duration="0",
                release_cause="17",
                call_release_info="user busy",
                release_side_mark="answer",
                incoming_type="trunk-SIP",
                incoming_description="TRK03_Carrier_B",
                outgoing_type="trunk-SIP",
                outgoing_description="TRK01_NodeB_RTU",
                incoming_cgpn="3832000002",
                outgoing_cgpn="73832000002",
                incoming_cdpn="9000000002",
                outgoing_cdpn="79000000002",
                outgoing_sip_call_id="rtu-leg-2@smg",
                sequence_number="20261222-nsk-2",
            )
            + "\n"
        ),
        "10.10.1.1",
    )

    # 3a-dedup. A second file with a DIFFERENT hash containing one duplicate row (`20261222-nsk-1`)
    #           must skip the duplicate cleanly via ON CONFLICT!
    dedup_fid = await _stage_and_register(
        "nsk_dec_dup_row.cdr",
        (
            f"SMG1016M. CDR. File started at '{curr_year:04d}{curr_month:02d}22234600'\n"
            f"{_SMG_50_HEADER_LINE}\n"
            + _make_smg_csv_row(
                num_cols=50,
                device_sign="SMG-NSK-01",
                setup_time=f"{curr_ym}-22 23:45:10",
                duration="65",
                release_cause="16",
                sequence_number="20261222-nsk-1",
            )
            + "\n"
        ),
        "10.10.1.1",
    )

    # 3a-empty. Empty minute file from Novosibirsk IP -> must be attributed to Новосибирск by remote_ip
    nsk_empty_fid = await _stage_and_register(
        "nsk_empty.cdr",
        (
            f"SMG1016M. CDR. File started at '{curr_year:04d}{curr_month:02d}22234600'\n"
            f"{_SMG_50_HEADER_LINE}\n"
        ),
        "10.10.1.1",
    )

    # 3b. 52-col SMG file from Moscow (UTC+3, current month + previous month -> creates 2 partitions!)
    await _stage_and_register(
        "msk_mix.cdr",
        (
            f"{_SMG_52_HEADER_LINE}\n"
            + _make_smg_csv_row(
                num_cols=52,
                device_sign="SMG-MSK-01",
                setup_time=f"{curr_ym}-22 09:15:00",
                connect_time=f"{curr_ym}-22 09:15:04",
                disconnect_time=f"{curr_ym}-22 09:17:04",
                duration="120",
                release_cause="16",
                call_release_info="user answer",
                release_side_mark="originate",
                incoming_type="trunk-SS7",
                incoming_description="TRK02_Carrier_A",
                outgoing_type="trunk-SIP",
                outgoing_description="TRK01_NodeA_RTU",
                incoming_ss7_cic="63",
                incoming_e1_stream="1",
                incoming_e1_channel="31",
                outgoing_sip_call_id="msk-rtu-call-1@smg",
                outgoing_cgpn="74950000001",
                outgoing_cdpn="79000000011",
                sequence_number="20261222-msk-1",
                time_in_queue="0",
            )
            + "\n"
            + _make_smg_csv_row(
                num_cols=52,
                device_sign="SMG-MSK-01",
                setup_time=f"{prev_ym}-18 14:20:05",
                duration="30",
                release_cause="16",
                call_release_info="user answer",
                outgoing_cgpn="74950000002",
                outgoing_cdpn="79000000012",
                sequence_number="20261118-msk-2",
                time_in_queue="1",
            )
            + "\n"
        ),
        "10.20.2.2",
    )

    # 3c. File from an UNCONFIGURED SMG gateway -> must become unknown_source (not lost!)
    unknown_fid = await _stage_and_register(
        "ekb_unknown.cdr",
        (
            f"{_SMG_52_HEADER_LINE}\n"
            + _make_smg_csv_row(
                num_cols=52,
                device_sign="SMG-EKB-03",
                setup_time=f"{curr_ym}-22 18:05:30",
                duration="45",
                release_cause="16",
                outgoing_cgpn="73432000001",
                outgoing_cdpn="79120000001",
                sequence_number="20261222-ekb-1",
            )
            + "\n"
        ),
        "10.30.3.3",
    )

    # 3d. Empty minute file from the unconfigured gateway -> unassigned until gateway is added
    ekb_empty_fid = await _stage_and_register(
        "ekb_empty.cdr",
        (
            f"SMG1016M. CDR. File started at '{curr_year:04d}{curr_month:02d}22180600'\n"
            f"{_SMG_52_HEADER_LINE}\n"
        ),
        "10.30.3.3",
    )

    async def _noop_notify(**_kw) -> int:
        return 1

    ctx = CollectorContext(
        block_id=SMG_CDR_RAW_BLOCK_ID,
        schema_name="block_smg_cdr",
        pool=pool,
        notify_updated=_noop_notify,
    )
    total_loaded = await collect_pending_smg_cdr_files(ctx, spool_dir=spool_dir)
    assert total_loaded == 4  # 2 NSK (1 dup skipped!) + 2 MSK; EKB deferred as unknown_source

    # Verify both monthly partitions were automatically created for raw_cdrs AND cdr_details
    async with pool.acquire() as conn:
        for prefix in ("raw_cdrs", "cdr_details"):
            curr_part = f"block_smg_cdr.{prefix}_{curr_year:04d}_{curr_month:02d}"
            prev_part = f"block_smg_cdr.{prefix}_{prev_year:04d}_{prev_month:02d}"
            assert await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", curr_part) is True
            assert await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", prev_part) is True
        dedup_row = await conn.fetchrow(
            "SELECT status, rows_total, rows_inserted, error_message FROM block_smg_cdr.ingested_files WHERE id = $1",
            dedup_fid,
        )
        assert dedup_row["status"] == "loaded"
        assert dedup_row["rows_total"] == 1
        assert dedup_row["rows_inserted"] == 0
        assert "дедупликация" in (dedup_row["error_message"] or "")

    # 4. Verify unknown_source & empty-file IP attribution in FTP files journal
    files_unassigned = (
        await client.post(
            "/api/blocks/smg_cdr_raw/rows",
            json={
                "view": "files",
                "custom_filters": {"month": curr_ym, "node": UNASSIGNED_NODE_VALUE},
            },
        )
    ).json()
    unassigned_by_id = {r["id"]: r for r in files_unassigned["rows"]}
    assert set(unassigned_by_id.keys()) == {unknown_fid, ekb_empty_fid}
    unk_row = unassigned_by_id[unknown_fid]
    assert unk_row["status"] == "unknown_source"
    assert unk_row["source_marker"] == "SMG-EKB-03"
    assert "SMG-EKB-03" in unk_row["error_message"]
    assert unassigned_by_id[ekb_empty_fid]["status"] == "empty"
    assert unassigned_by_id[ekb_empty_fid]["headers_count"] == 52

    # Novosibirsk empty minute file was attributed to SMG-NSK-01 via remote_ip (NOT in unassigned!)
    files_nsk = (
        await client.post(
            "/api/blocks/smg_cdr_raw/rows",
            json={
                "view": "files",
                "custom_filters": {"month": curr_ym, "node": "SMG-NSK-01"},
            },
        )
    ).json()
    nsk_files_by_id = {r["id"]: r for r in files_nsk["rows"]}
    assert nsk_empty_fid in nsk_files_by_id
    assert nsk_files_by_id[nsk_empty_fid]["status"] == "empty"
    assert nsk_files_by_id[nsk_empty_fid]["node_name"] == "Новосибирск"
    assert nsk_files_by_id[nsk_empty_fid]["headers_count"] == 50

    # 5. Verify RAW meta: 3 leading + 52 canonical + 2 trailing = 57 columns, strictly individual node dropdown
    meta = (await client.get("/api/blocks/smg_cdr_raw/meta")).json()
    col_keys = [c["key"] for c in meta["columns"]]
    assert col_keys[:3] == ["node_name", "source_address", "source_timezone"]
    assert col_keys[3] == "device_sign"
    assert col_keys[4] == "setup_time"
    assert col_keys[-2:] == ["source_file", "loaded_at"]
    assert len(col_keys) == 3 + 52 + 2

    node_opts = meta["toolbar_options"]["node"]
    assert [o["value"] for o in node_opts] == ["SMG-NSK-01", "SMG-MSK-01"]
    assert ALL_FILES_NODE_VALUE not in [o["value"] for o in node_opts]
    assert node_opts[0]["default"] is True
    assert node_opts[0]["label"].startswith("Новосибирск (2)")
    assert node_opts[1]["label"].startswith("Москва (1)")

    # 6. Verify querying RAW without node defaults strictly to first individual node (never combined!)
    default_rows_res = (
        await client.post(
            "/api/blocks/smg_cdr_raw/rows",
            json={"view": "raw", "custom_filters": {"month": curr_ym}},
        )
    ).json()
    assert default_rows_res["table_total"] == 2
    assert {r["node_name"] for r in default_rows_res["rows"]} == {"Новосибирск"}
    # Sorted by setup_time DESC (via call_time index): 23:55:00 first, 23:45:10 second
    # Unmodified wall-clock time preserved verbatim (23:45:10 NOT shifted to 16:45:10 UTC!)
    r_busy, r_ok = default_rows_res["rows"]
    assert r_busy["setup_time"] == f"{curr_ym}-22T23:55:00"
    assert r_busy["release_cause"] == 17
    assert r_busy["release_success"] is False
    assert r_ok["setup_time"] == f"{curr_ym}-22T23:45:10"
    assert r_ok["duration"] == 65
    assert r_ok["release_cause"] == 16
    assert r_ok["release_success"] is True

    # Attempting __all__ in raw view returns 0 rows (never a combined array)
    blocked_all = (
        await client.post(
            "/api/blocks/smg_cdr_raw/rows",
            json={"view": "raw", "custom_filters": {"month": curr_ym, "node": ALL_FILES_NODE_VALUE}},
        )
    ).json()
    assert blocked_all["table_total"] == 0
    assert blocked_all["rows"] == []

    # 7. Switch node to Moscow -> only Moscow calls, typed SS7/E1 fields, mutually-consistent month counts!
    msk_curr = (
        await client.post(
            "/api/blocks/smg_cdr_raw/rows",
            json={"view": "raw", "custom_filters": {"month": curr_ym, "node": "SMG-MSK-01"}},
        )
    ).json()
    assert msk_curr["table_total"] == 1
    assert msk_curr["rows"][0]["node_name"] == "Москва"
    assert msk_curr["rows"][0]["setup_time"] == f"{curr_ym}-22T09:15:00"
    assert msk_curr["rows"][0]["incoming_ss7_cic"] == 63
    assert msk_curr["rows"][0]["incoming_e1_stream"] == 1
    assert msk_curr["rows"][0]["incoming_e1_channel"] == 31
    assert msk_curr["rows"][0]["time_in_queue"] == 0
    msk_months = {o["value"]: o["count"] for o in msk_curr["toolbar_options"]["month"]}
    assert msk_months[curr_ym] == 1
    assert msk_months[prev_ym] == 1

    # Switch Moscow to previous month (reads from previous monthly partition!)
    msk_prev = (
        await client.post(
            "/api/blocks/smg_cdr_raw/rows",
            json={"view": "raw", "custom_filters": {"month": prev_ym, "node": "SMG-MSK-01"}},
        )
    ).json()
    assert msk_prev["table_total"] == 1
    assert msk_prev["rows"][0]["setup_time"] == f"{prev_ym}-18T14:20:05"
    assert msk_prev["rows"][0]["time_in_queue"] == 1

    # 8. Add the 3rd SMG source (Екатеринбург) + rename Москва -> Москва-Центр
    s_put2 = await client.put(
        "/api/block-groups/smg_cdr/settings",
        json={
            "values": {
                "smg_sources": [
                    {
                        "node_name": "Новосибирск",
                        "address": "10.10.1.1",
                        "marker": "SMG-NSK-01",
                        "timezone": "Asia/Novosibirsk",
                    },
                    {
                        "node_name": "Москва-Центр",
                        "address": "10.20.2.2",
                        "marker": "SMG-MSK-01",
                        "timezone": "Europe/Moscow",
                    },
                    {
                        "node_name": "Екатеринбург",
                        "address": "10.30.3.3",
                        "marker": "SMG-EKB-03",
                        "timezone": "Asia/Yekaterinburg",
                    },
                ]
            }
        },
    )
    assert s_put2.status_code == 200

    # Re-run collector -> previously deferred unknown_source file automatically loads!
    # Also saving Екатеринбург in settings must have backfilled ekb_empty_fid by remote_ip!
    total_after = await collect_pending_smg_cdr_files(ctx, spool_dir=spool_dir)
    assert total_after == 5

    ekb_files = (
        await client.post(
            "/api/blocks/smg_cdr_raw/rows",
            json={
                "view": "files",
                "custom_filters": {"month": curr_ym, "node": "SMG-EKB-03"},
            },
        )
    ).json()
    ekb_files_by_id = {r["id"]: r for r in ekb_files["rows"]}
    assert ekb_empty_fid in ekb_files_by_id
    assert ekb_files_by_id[ekb_empty_fid]["status"] == "empty"
    assert ekb_files_by_id[ekb_empty_fid]["node_name"] == "Екатеринбург"
    assert unknown_fid in ekb_files_by_id
    assert ekb_files_by_id[unknown_fid]["status"] == "loaded"

    ekb_rows = (
        await client.post(
            "/api/blocks/smg_cdr_raw/rows",
            json={"view": "raw", "custom_filters": {"month": curr_ym, "node": "SMG-EKB-03"}},
        )
    ).json()
    assert ekb_rows["table_total"] == 1
    assert ekb_rows["rows"][0]["node_name"] == "Екатеринбург"
    assert ekb_rows["rows"][0]["source_timezone"] == "Asia/Yekaterinburg"
    assert ekb_rows["rows"][0]["setup_time"] == f"{curr_ym}-22T18:05:30"

    # Renamed Moscow node reflects live in rows and dropdown
    msk_renamed = (
        await client.post(
            "/api/blocks/smg_cdr_raw/rows",
            json={"view": "raw", "custom_filters": {"month": curr_ym, "node": "SMG-MSK-01"}},
        )
    ).json()
    assert msk_renamed["rows"][0]["node_name"] == "Москва-Центр"
    assert any(
        o["value"] == "SMG-MSK-01" and o["label"].startswith("Москва-Центр (1)")
        for o in msk_renamed["toolbar_options"]["node"]
    )

    # 9. Verify XLSX export respects individual node + month scope and canonical 57 columns
    xlsx_res = await client.post(
        "/api/blocks/smg_cdr_raw/export/xlsx",
        json={"view": "raw", "custom_filters": {"month": curr_ym, "node": "SMG-NSK-01"}},
    )
    assert xlsx_res.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_res.content))
    ws = wb.active
    headers = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
    assert headers[:3] == ["Узел связи", "Адрес SMG", "Часовой пояс"]
    assert headers[3] == "Device Sign"
    assert headers[4] == "Setup time"
    assert headers[-2:] == ["Файл", "Загружено"]
    assert len(headers) == 3 + 52 + 2
    assert ws.max_row == 3  # 1 header + 2 NSK rows
    exported_nodes = {ws.cell(r, 1).value for r in range(2, ws.max_row + 1)}
    assert exported_nodes == {"Новосибирск"}

    # 10. Verify SMG CDR Details block (`smg_cdr_details`): 15 columns (incl. Сторона А / Сторона Б from RTU description),
    #     dual scope, auto-population on ingest across all nodes, recalculate action, startup backfill, and XLSX export
    async with pool.acquire() as conn:
        db_detail_cols = {
            r["column_name"]
            for r in await conn.fetch(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'block_smg_cdr' AND table_name = 'cdr_details'
                """
            )
        }
        assert {"a_party", "b_party"}.issubset(db_detail_cols)
        assert {"junction_type", "e1_cic", "sip_call_id"}.isdisjoint(db_detail_cols)
        assert (
            await conn.fetchval(
                "SELECT to_regclass('block_smg_cdr.idx_smg_cdr_details_sip_call_id') IS NULL"
            )
            is True
        )
        for idx_name in (
            "idx_smg_cdr_details_marker_a_party",
            "idx_smg_cdr_details_marker_b_party",
            "idx_smg_cdr_details_a_party_trgm",
            "idx_smg_cdr_details_b_party_trgm",
        ):
            assert (
                await conn.fetchval(
                    "SELECT to_regclass($1) IS NOT NULL",
                    f"block_smg_cdr.{idx_name}",
                )
                is True
            )

    det_meta = (await client.get("/api/blocks/smg_cdr_details/meta")).json()
    assert det_meta["dynamic_columns"] is True
    det_col_keys = [c["key"] for c in det_meta["columns"]]
    det_col_labels = [c["label"] for c in det_meta["columns"]]
    # Without configured AntiFraud RADIUS server roles, delay columns (`Dev AF`, `Prod AF`, `Parking`) are hidden
    assert det_col_keys == [
        "call_date",
        "call_hms",
        "category",
        "call_status",
        "a_number",
        "a_party",
        "b_number",
        "b_party",
        "redirect_number",
        "duration_sec",
        "wait_sec",
        "in_trunk",
        "out_trunk",
        "release_code",
        "release_side",
        "antifraud_status",
        "antifraud_attempt_status",
    ]
    assert det_col_labels[4:8] == ["А-номер", "Сторона А", "Б-номер", "Сторона Б"]
    assert det_col_labels[-2:] == ["Антифрод", "Статус АнтиФрод"]
    assert {"Минуты", "Стык", "E1 / CIC", "SIP Call-ID", "Dev AF", "Prod AF", "Parking"}.isdisjoint(det_col_labels)
    assert len(det_col_keys) == 17
    det_node_opts = det_meta["toolbar_options"]["node"]
    assert ALL_FILES_NODE_VALUE not in [o["value"] for o in det_node_opts]
    assert [o["value"] for o in det_node_opts] == ["SMG-NSK-01", "SMG-MSK-01", "SMG-EKB-03"]

    # Default query returns strictly first node (Новосибирск), sorted by call_hms DESC via call_time
    det_nsk = (
        await client.post(
            "/api/blocks/smg_cdr_details/rows",
            json={"custom_filters": {"month": curr_ym}},
        )
    ).json()
    assert det_nsk["table_total"] == 2
    d_busy, d_ok = det_nsk["rows"]
    assert d_busy["call_date"] == f"{curr_ym}-22"
    assert d_busy["call_hms"] == "23:55:00"
    assert d_busy["category"] == "Входящий"
    assert d_busy["call_status"] == "Неуспешный"
    assert d_busy["a_party"] is None
    assert d_busy["b_party"] is None
    assert d_busy["duration_sec"] == 0
    assert d_busy["wait_sec"] == 0
    assert "junction_type" not in d_busy
    assert "e1_cic" not in d_busy
    assert "sip_call_id" not in d_busy
    assert d_busy["release_code"] == "17 — user busy"
    assert d_busy["release_side"] == "Абонент Б"
    assert d_busy["release_success"] is False

    assert d_ok["call_hms"] == "23:45:10"
    assert d_ok["call_status"] == "Успешный"
    assert d_ok["duration_sec"] == 65
    assert d_ok["wait_sec"] == 1
    assert d_ok["a_number"] == "73832000001"
    assert d_ok["a_party"] == "ООО НСК Клиент А"
    assert d_ok["b_number"] == "79000000001"
    assert d_ok["b_party"] == "ООО НСК Клиент Б"
    assert d_ok["release_code"] == "16 — user answer"
    assert d_ok["release_side"] == "Абонент А"
    assert d_ok["release_success"] is True

    # Attempting __all__ in details view returns 0 rows
    det_all = (
        await client.post(
            "/api/blocks/smg_cdr_details/rows",
            json={"custom_filters": {"month": curr_ym, "node": ALL_FILES_NODE_VALUE}},
        )
    ).json()
    assert det_all["table_total"] == 0

    # Moscow details verify wait_sec, RTU party lookup via reg_login, and previous month partition
    det_msk_curr = (
        await client.post(
            "/api/blocks/smg_cdr_details/rows",
            json={"custom_filters": {"month": curr_ym, "node": "SMG-MSK-01"}},
        )
    ).json()
    assert det_msk_curr["table_total"] == 1
    dm = det_msk_curr["rows"][0]
    assert dm["call_hms"] == "09:15:00"
    assert dm["category"] == "Входящий"
    assert dm["call_status"] == "Успешный"
    assert dm["a_party"] == "ООО Москва Клиент А"
    assert dm["b_party"] is None
    assert dm["duration_sec"] == 120
    assert dm["wait_sec"] == 4
    assert "junction_type" not in dm
    assert "e1_cic" not in dm
    assert "sip_call_id" not in dm

    # Yekaterinburg (3rd node) also gets RTU party lookup on ingest
    det_ekb_curr = (
        await client.post(
            "/api/blocks/smg_cdr_details/rows",
            json={"custom_filters": {"month": curr_ym, "node": "SMG-EKB-03"}},
        )
    ).json()
    assert det_ekb_curr["table_total"] == 1
    assert det_ekb_curr["rows"][0]["a_party"] is None
    assert det_ekb_curr["rows"][0]["b_party"] == "ООО ЕКБ Клиент Б"

    det_msk_prev = (
        await client.post(
            "/api/blocks/smg_cdr_details/rows",
            json={"custom_filters": {"month": prev_ym, "node": "SMG-MSK-01"}},
        )
    ).json()
    assert det_msk_prev["table_total"] == 1
    assert det_msk_prev["rows"][0]["call_hms"] == "14:20:05"

    # Update RTU equipment description and verify scoped recalculate refreshes a_party
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE block_rtu.equipment SET description = 'ООО НСК Обновленный' WHERE id = 990001"
        )

    # Scoped recalculate action queues to worker and runs chunked recalculation for active month + node
    recalc_res = await client.post(
        "/api/blocks/smg_cdr_details/actions/recalculate",
        json={"payload": {"month": curr_ym, "node": "SMG-NSK-01"}},
    )
    assert recalc_res.status_code == 200
    recalc_body = recalc_res.json()
    assert recalc_body["status"] == "queued"
    assert recalc_body["mode"] == "worker"
    cmd_id = recalc_body["command_id"]

    from app.worker import BlockWorker

    worker = BlockWorker()
    worker.db = app.state.db
    worker.registry = app.state.registry
    await worker._process_pending_commands(wait=True)

    async with pool.acquire() as conn:
        cmd_row = await conn.fetchrow(
            "SELECT status, result FROM core.sync_commands WHERE id = $1",
            cmd_id,
        )
    assert cmd_row is not None
    assert cmd_row["status"] == "done"
    cmd_result = (
        __import__("json").loads(cmd_row["result"])
        if isinstance(cmd_row["result"], str)
        else cmd_row["result"]
    )
    assert cmd_result["updated"] == 2
    assert cmd_result["total"] == 5

    det_nsk_after = (
        await client.post(
            "/api/blocks/smg_cdr_details/rows",
            json={"custom_filters": {"month": curr_ym, "node": "SMG-NSK-01"}},
        )
    ).json()
    assert det_nsk_after["rows"][1]["a_party"] == "ООО НСК Обновленный"

    # Startup backfill restores missing detail rows and runs one-time party backfill across all nodes
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM block_smg_cdr.cdr_details WHERE source_marker = 'SMG-EKB-03'"
        )
        await conn.execute("UPDATE block_smg_cdr.cdr_details SET a_party = NULL, b_party = NULL")
        await conn.execute(
            """
            DELETE FROM core.schema_migrations
            WHERE scope = 'block:block_smg_cdr' AND version = 'backfill_009_party_columns_v1'
            """
        )
    restored_total = await startup_backfill_smg_cdr_details(pool)
    assert restored_total == 5
    async with pool.acquire() as conn:
        backfilled = await conn.fetch(
            """
            SELECT source_marker, a_number, a_party, b_number, b_party
            FROM block_smg_cdr.cdr_details
            WHERE a_party IS NOT NULL OR b_party IS NOT NULL
            ORDER BY source_marker, a_number
            """
        )
        by_marker = {r["source_marker"]: (r["a_party"], r["b_party"]) for r in backfilled}
        assert by_marker["SMG-NSK-01"] == ("ООО НСК Обновленный", "ООО НСК Клиент Б")
        assert by_marker["SMG-MSK-01"] == ("ООО Москва Клиент А", None)
        assert by_marker["SMG-EKB-03"] == (None, "ООО ЕКБ Клиент Б")

    # XLSX export on details block exports only active visible headers (17 when no delay roles configured)
    det_xlsx = await client.post(
        "/api/blocks/smg_cdr_details/export/xlsx",
        json={"custom_filters": {"month": curr_ym, "node": "SMG-MSK-01"}},
    )
    assert det_xlsx.status_code == 200
    wb_det = openpyxl.load_workbook(io.BytesIO(det_xlsx.content))
    ws_det = wb_det.active
    det_headers = [ws_det.cell(1, c).value for c in range(1, ws_det.max_column + 1)]
    assert det_headers == det_col_labels
    assert len(det_headers) == 17
    assert det_headers[-2:] == ["Антифрод", "Статус АнтиФрод"]
    assert ws_det.max_row == 2  # 1 header + 1 Moscow curr-month row
    assert ws_det.cell(2, 6).value == "ООО Москва Клиент А"
