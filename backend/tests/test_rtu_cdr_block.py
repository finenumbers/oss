from __future__ import annotations

import ftplib
import gzip
import io
import json
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from urllib.parse import parse_qs

import httpx
import openpyxl
import pytest
import pytest_asyncio
import xlsxwriter
from httpx import ASGITransport, AsyncClient

from app.core.block_contract import CollectorContext
from app.main import create_app
from blocks.rtu_cdr.calltrace_service import (
    MAX_CALLTRACE_ATTEMPTS,
    PendingCalltraceRow,
    enrich_missing_calltraces,
    group_pending_rows_into_windows,
    match_voipmonitor_leg,
)
from blocks.rtu_cdr.details_service import (
    backfill_missing_cdr_details,
    compute_call_status,
    compute_call_tariff_fields,
    compute_duration_and_minutes,
    recalculate_cdr_details,
)
from blocks.variables.tariffs_seed import INITIAL_TARIFF_RECORDS
from blocks.variables.tariffs_service import build_tariff_lookup_index
from blocks.rtu_cdr.ftp_config import (
    CsvParseOptions,
    FtpRuntimeConfig,
    RTU_CDR_GROUP_ID,
    RtuCdrConfigError,
    check_rtu_cdr_ftp_connection,
    normalize_ftp_upload_dir,
    parse_allowed_networks,
)
from blocks.rtu_cdr.ftp_server import BruteForceGuard, FtpConfigStore, create_ftp_server
from blocks.rtu_cdr.ingest import (
    archive_incoming_file,
    collect_pending_rtu_cdr_files,
    compute_file_sha256,
    is_rtu_ftp_probe_file,
    is_temporary_upload_name,
    normalize_csv_headers,
    parse_cdr_csv,
    register_received_file,
)
from blocks.rtu_cdr.month_scope import (
    VIEW_KEY_DETAILS,
    VIEW_KEY_FILES,
    VIEW_KEY_RAW,
    current_utc_month_key,
    format_ru_month_label,
    rebuild_monthly_stats,
)
from blocks.rtu_cdr.schema import RTU_CDR_FIELD_KEYS, RTU_CDR_FIELDS, parse_rtu_cdr_timestamp
from blocks.rtu_cdr.voipmonitor_client import (
    VoipmonitorConfigError,
    VoipmonitorReadOnlyViolation,
    assert_read_only_voipmonitor_task,
    check_voipmonitor_connection,
    normalize_voipmonitor_base_url,
    parse_voipmonitor_config,
)
from tests.conftest import bypass_auth_for_test


def test_rtu_cdr_config_helpers_and_csv_parser() -> None:
    # 1. Network allowlist & upload dir validation
    nets = parse_allowed_networks("192.0.2.10, 10.20.0.0/16; 2001:db8::/32")
    assert len(nets) == 3
    assert parse_allowed_networks("") == ()
    with pytest.raises(RtuCdrConfigError):
        parse_allowed_networks("not-an-ip")

    assert normalize_ftp_upload_dir("") == "/"
    assert normalize_ftp_upload_dir("/cdr/rtu/") == "/cdr/rtu"
    with pytest.raises(RtuCdrConfigError):
        normalize_ftp_upload_dir("/cdr/../etc")

    # 2. Temporary filename guard & RTU FTP connection probe detector
    assert is_temporary_upload_name("cdr_2026.csv.tmp") is True
    assert is_temporary_upload_name("cdr_2026.part") is True
    assert is_temporary_upload_name(".hidden.csv") is True
    assert is_temporary_upload_name("20261222_062414") is False

    assert is_rtu_ftp_probe_file(b"Test", "00000000000000000000000000000001.txt") is True
    assert is_rtu_ftp_probe_file(b"\xef\xbb\xbfTest\r\n", "probe.txt") is True
    assert is_rtu_ftp_probe_file(b'"cdr_id";"cdr_date"\n', "20261222_062414") is False
    assert is_rtu_ftp_probe_file(b"", "empty.csv") is False

    # 3. Canonical 120-column schema & UTC timestamp parser (verbatim, no tz shift)
    assert len(RTU_CDR_FIELDS) == 120
    assert RTU_CDR_FIELD_KEYS[0] == "cdr_id"
    assert RTU_CDR_FIELD_KEYS[1] == "cdr_date"
    assert RTU_CDR_FIELD_KEYS[-1] == "disconnect_code"
    ts = parse_rtu_cdr_timestamp("2026-12-22 06:25:17")
    assert ts == datetime(2026, 12, 22, 6, 25, 17)
    assert ts.tzinfo is None
    assert parse_rtu_cdr_timestamp("0000-00-00 00:00:00") is None
    assert parse_rtu_cdr_timestamp("") is None

    # 4. Header normalization (BOM, blanks, duplicates)
    assert normalize_csv_headers(["\ufeffcdr_id", "in_ani", "", "in_ani"]) == [
        "cdr_id",
        "in_ani",
        "Колонка 3",
        "in_ani (2)",
    ]

    # 5. Standard RTU 2.2 CSV (semicolon, double quotes, milliseconds, IP:port, empty cells)
    csv_utf8 = (
        '\ufeff"cdr_id";"cdr_date";"in_ani";"in_dnis";"elapsed_time";"remote_src_sig_address";"disconnect_code_string"\r\n'
        '"202612220000004082";"2026-12-22 06:25:17";"73430000030";"89000000055";"10730";"198.51.100.67:5060";""\r\n'
        '"202612220000004083";"2026-12-22 06:25:20";"73430000030";"78000000001";"0";"198.51.100.67:5060";"TS, 10; BYE"\r\n'
    ).encode("utf-8")
    parsed = parse_cdr_csv(csv_utf8, filename="20261222_062517", options=CsvParseOptions())
    assert parsed.encoding == "utf-8"
    assert parsed.delimiter == ";"
    assert parsed.is_empty is False
    assert len(parsed.rows) == 2
    assert parsed.rows[0][1][6] is None
    assert parsed.rows[1][1][6] == "TS, 10; BYE"

    # 6. CP1251 auto-detection
    csv_cp1251 = "cdr_id;cdr_date;disconnect_code_string\n202612220000000001;2026-12-22 06:01:00;Завершён\n".encode("cp1251")
    parsed_1251 = parse_cdr_csv(csv_cp1251, filename="legacy.csv", options=CsvParseOptions(encoding="auto"))
    assert parsed_1251.encoding == "cp1251"
    assert parsed_1251.rows[0][1][2] == "Завершён"

    # 7. Empty 0-byte file and header-only file ("Сохранять пустой файл" = checked in RTU 2.2)
    empty_0 = parse_cdr_csv(b"", filename="empty.csv", options=CsvParseOptions())
    assert empty_0.is_empty is True
    assert empty_0.headers == ()

    header_only = parse_cdr_csv(
        '"cdr_id";"cdr_date";"in_ani"\n'.encode("utf-8"),
        filename="header_only.csv",
        options=CsvParseOptions(),
    )
    assert header_only.is_empty is True
    assert header_only.headers == ("cdr_id", "cdr_date", "in_ani")

    # 8. GZIP and ZIP transparent decompression
    gz_payload = gzip.compress(csv_utf8)
    parsed_gz = parse_cdr_csv(gz_payload, filename="20261222_062517.csv.gz", options=CsvParseOptions())
    assert len(parsed_gz.rows) == 2

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("inner.csv", csv_utf8)
    parsed_zip = parse_cdr_csv(zip_buf.getvalue(), filename="rtu.zip", options=CsvParseOptions())
    assert len(parsed_zip.rows) == 2

    # 9. BruteForceGuard
    bf = BruteForceGuard(max_failures=3, window_seconds=60.0, ban_seconds=60.0)
    assert bf.is_banned("198.51.100.7") is False
    assert bf.record_failure("198.51.100.7") is False
    assert bf.record_failure("198.51.100.7") is False
    assert bf.record_failure("198.51.100.7") is True
    assert bf.is_banned("198.51.100.7") is True
    bf.record_success("198.51.100.7")
    assert bf.is_banned("198.51.100.7") is False

    # 10. Month label formatting and billing duration/minutes (3s protective interval, ceil to full minutes)
    assert format_ru_month_label("2026-12", 162972) == "Декабрь 2026 года (162 972)"
    assert format_ru_month_label("2027-01", 0) == "Январь 2027 года (0)"
    assert compute_duration_and_minutes(None) == (0, 0)
    assert compute_duration_and_minutes(0) == (0, 0)
    assert compute_duration_and_minutes(226) == (1, 0)
    assert compute_duration_and_minutes(2847) == (3, 0)
    assert compute_duration_and_minutes(3000) == (3, 0)
    assert compute_duration_and_minutes(3001) == (4, 1)
    assert compute_duration_and_minutes(3627) == (4, 1)
    assert compute_duration_and_minutes(60000) == (60, 1)
    assert compute_duration_and_minutes(60001) == (61, 2)
    assert compute_duration_and_minutes(120001) == (121, 3)

    # 10b. Call status rules: Service_Parking priority > duration_sec > 0 -> Успешный > else Неуспешный
    assert compute_call_status("Service_Parking", 0) == "Паркинг"
    assert compute_call_status("Service_Parking", 15) == "Паркинг"
    assert compute_call_status("  Service_Parking  ", 3) == "Паркинг"
    assert compute_call_status("DP_Region_01_LDC", 1) == "Успешный"
    assert compute_call_status("DP_Region_01_LDC", 75) == "Успешный"
    assert compute_call_status(None, 5) == "Успешный"
    assert compute_call_status("DP_Region_01_LDC", 0) == "Неуспешный"
    assert compute_call_status(None, 0) == "Неуспешный"
    assert compute_call_status("service_parking", 10) == "Успешный"

    # 11. Outbound call_type, direction & cost resolution using Tariffs (ABC + full-number digits + local city override)
    tariff_index = build_tariff_lookup_index(
        [
            {"direction": r[0], "abc": r[2], "digits": r[3], "tariff_type": r[5], "price": r[6]}
            for r in INITIAL_TARIFF_RECORDS
        ]
    )
    # Outgoing mobile (0m -> 0.00, 3m -> 5.40)
    assert compute_call_tariff_fields("Исходящий", "73833000012", "79000000101", 0, tariff_index) == (
        "Мобильный",
        "Мобильные РФ",
        Decimal("0.00"),
    )
    assert compute_call_tariff_fields("Исходящий", "73833000012", "79000000101", 3, tariff_index) == (
        "Мобильный",
        "Мобильные РФ",
        Decimal("5.40"),
    )
    # Mobile -> Mobile stays Мобильный (local rule applies ONLY to city directions starting with "г. ")
    assert compute_call_tariff_fields("Исходящий", "79000000123", "79000000101", 2, tariff_index) == (
        "Мобильный",
        "Мобильные РФ",
        Decimal("3.60"),
    )
    # Local city call across different ABC prefixes of the SAME city (73832 <-> 73833 г. Новосибирск, 7495 <-> 7499 г. Москва)
    assert compute_call_tariff_fields("Исходящий", "73832000022", "73833000012", 5, tariff_index) == (
        "Местный",
        "г. Новосибирск",
        Decimal("0.00"),
    )
    assert compute_call_tariff_fields("Исходящий", "73833000012", "73832000004", 4, tariff_index) == (
        "Местный",
        "г. Новосибирск",
        Decimal("0.00"),
    )
    assert compute_call_tariff_fields("Исходящий", "74950001122", "74990004455", 3, tariff_index) == (
        "Местный",
        "г. Москва",
        Decimal("0.00"),
    )
    # City -> Oblast (г. Новосибирск -> Новосибирская область) is NOT local -> Междугородный
    assert compute_call_tariff_fields("Исходящий", "73832000022", "73835000022", 2, tariff_index) == (
        "Междугородный",
        "Новосибирская область",
        Decimal("6.00"),
    )
    # Oblast -> Oblast (direction doesn't start with "г. ") stays Междугородный
    assert compute_call_tariff_fields("Исходящий", "73835000022", "73836000022", 2, tariff_index) == (
        "Междугородный",
        "Новосибирская область",
        Decimal("6.00"),
    )
    # City -> Different City -> Междугородный
    assert compute_call_tariff_fields("Исходящий", "73833000012", "74950001122", 2, tariff_index) == (
        "Междугородный",
        "г. Москва",
        Decimal("1.40"),
    )
    # Free call 7800, International with NULL price, Invalid lengths, Non-canonical 8-prefix, Non-outgoing
    assert compute_call_tariff_fields("Исходящий", "73833000012", "78000000001", 5, tariff_index) == (
        "Бесплатный вызов",
        "Бесплатный вызов",
        Decimal("0.00"),
    )
    assert compute_call_tariff_fields("Исходящий", "73833000012", "78400000001", 2, tariff_index) == (
        "Международный",
        "Абхазия",
        None,
    )
    assert compute_call_tariff_fields("Исходящий", "73833000012", "789000000123", 2, tariff_index) == (
        None,
        None,
        None,
    )
    assert compute_call_tariff_fields("Исходящий", "73833000012", "89000000101", 2, tariff_index) == (
        None,
        None,
        None,
    )
    # Incoming & Phantom: resolve ONLY call_type by a_number (with symmetric local city override); direction & cost stay None
    assert compute_call_tariff_fields("Входящий", "79000000101", "73833000012", 2, tariff_index) == (
        "Мобильный",
        None,
        None,
    )
    assert compute_call_tariff_fields("Входящий", "73832000022", "73833000012", 2, tariff_index) == (
        "Местный",
        None,
        None,
    )
    assert compute_call_tariff_fields("Входящий", "74990004455", "74950001122", 2, tariff_index) == (
        "Местный",
        None,
        None,
    )
    assert compute_call_tariff_fields("Входящий", "74950001122", "73833000012", 2, tariff_index) == (
        "Междугородный",
        None,
        None,
    )
    assert compute_call_tariff_fields("Входящий", "73835000022", "73833000012", 2, tariff_index) == (
        "Междугородный",
        None,
        None,
    )
    assert compute_call_tariff_fields("Входящий", "73833000012", "79000000101", 2, tariff_index) == (
        "Междугородный",
        None,
        None,
    )
    assert compute_call_tariff_fields("Входящий", "77010000001", "73833000012", 2, tariff_index) == (
        "Международный",
        None,
        None,
    )
    assert compute_call_tariff_fields("Входящий", "442000000001", "73833000012", 2, tariff_index) == (
        "Международный",
        None,
        None,
    )
    # Incoming 7-digit local A-number without city prefix & non-canonical 8-prefix -> None (strict tariff match)
    assert compute_call_tariff_fields("Входящий", "2000001", "73912000027", 2, tariff_index) == (
        None,
        None,
        None,
    )
    assert compute_call_tariff_fields("Входящий", "89000000101", "73833000012", 2, tariff_index) == (
        None,
        None,
        None,
    )
    # Phantom calls: same A-number logic, preserving Бесплатный вызов and rejecting short FMC numbers
    assert compute_call_tariff_fields("Фантомный", "79000000123", "73433000099", 2, tariff_index) == (
        "Мобильный",
        None,
        None,
    )
    assert compute_call_tariff_fields("Фантомный", "73432000022", "73433000099", 2, tariff_index) == (
        "Местный",
        None,
        None,
    )
    assert compute_call_tariff_fields("Фантомный", "73833000012", "79000000101", 2, tariff_index) == (
        "Междугородный",
        None,
        None,
    )
    assert compute_call_tariff_fields("Фантомный", "78000000002", "73433000099", 2, tariff_index) == (
        "Бесплатный вызов",
        None,
        None,
    )
    assert compute_call_tariff_fields("Фантомный", "7192", "79000000342", 2, tariff_index) == (
        None,
        None,
        None,
    )


@pytest.mark.asyncio
async def test_rtu_cdr_live_ftp_pasv_upload_permissions_and_selfcheck(tmp_path: Path) -> None:
    spool_dir = tmp_path / "spool"
    ftp_root = spool_dir / "ftp_root"
    received: list[tuple[Path, str, str | None]] = []
    received_ev = threading.Event()

    def _on_file(path: Path, filename: str, remote_ip: str | None) -> None:
        received.append((path, filename, remote_ip))
        received_ev.set()

    initial_cfg = FtpRuntimeConfig(
        enabled=False,
        login="rtu_user",
        password="secret-ftp-password",
        upload_dir="/cdr",
        allowed_networks=(),
        passive_host="127.0.0.1",
    )
    store = FtpConfigStore(initial_cfg, ftp_root)
    server = create_ftp_server(
        bind_host="127.0.0.1",
        bind_port=0,
        config_store=store,
        spool_dir=spool_dir,
        pasv_min=41200,
        pasv_max=41220,
        max_file_bytes=5_000_000,
        on_completed_file=_on_file,
    )
    bound_port = int(server.socket.getsockname()[1])
    srv_thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"timeout": 0.2, "blocking": True, "handle_exit": False},
        daemon=True,
    )
    srv_thread.start()
    try:
        # 1. Disabled receiver rejects login
        with pytest.raises(ftplib.error_perm):
            with ftplib.FTP() as ftp:
                ftp.connect("127.0.0.1", bound_port, timeout=5)
                ftp.login("rtu_user", "secret-ftp-password")

        # 2. Enable receiver dynamically (no server restart!)
        store.update(
            FtpRuntimeConfig(
                enabled=True,
                login="rtu_user",
                password="secret-ftp-password",
                upload_dir="/cdr",
                allowed_networks=(),
                passive_host="127.0.0.1",
            )
        )

        # 3. Anonymous login is strictly forbidden
        with pytest.raises(ftplib.error_perm):
            with ftplib.FTP() as ftp:
                ftp.connect("127.0.0.1", bound_port, timeout=5)
                ftp.login("anonymous", "anon@example.com")

        # 4. Self-check succeeds in passive mode
        check_ok = await check_rtu_cdr_ftp_connection(
            {
                "ftp_enabled": "true",
                "ftp_login": "rtu_user",
                "ftp_password": "secret-ftp-password",
                "ftp_upload_dir": "/cdr",
            },
            host="127.0.0.1",
            port=bound_port,
        )
        assert check_ok.ok is True
        assert "PASV" in check_ok.message
        assert check_ok.details["pwd"] == "/cdr"

        # 5. Passive upload (STOR) + atomic temp rename (STOR .tmp -> RNTO) + write-only guard
        with ftplib.FTP() as ftp:
            ftp.connect("127.0.0.1", bound_port, timeout=5)
            ftp.login("rtu_user", "secret-ftp-password")
            ftp.set_pasv(True)
            ftp.cwd("/cdr")

            payload = b'"cdr_id";"cdr_date"\n"202612220000000001";"2026-12-22 06:00:00"\n'
            ftp.storbinary("STOR direct_01.csv", io.BytesIO(payload))

            ftp.storbinary("STOR staged_02.csv.tmp", io.BytesIO(payload))
            time.sleep(0.15)
            assert [name for _, name, _ in received] == ["direct_01.csv"]

            ftp.rename("staged_02.csv.tmp", "staged_02.csv")

            with pytest.raises(ftplib.error_perm):
                ftp.retrbinary("RETR direct_01.csv", lambda _b: None)
            with pytest.raises(ftplib.error_perm):
                ftp.delete("direct_01.csv")

        deadline = time.monotonic() + 2.0
        while len(received) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert [name for _, name, _ in received] == ["direct_01.csv", "staged_02.csv"]
    finally:
        server.close_all()
        srv_thread.join(timeout=3.0)


@pytest_asyncio.fixture
async def rtu_cdr_client():
    app = create_app(discover_blocks=True, run_startup_hooks=True)
    bypass_auth_for_test(app)
    async with app.router.lifespan_context(app):
        pool = app.state.db.require_pool()
        async with pool.acquire() as conn:
            saved_settings = await conn.fetch(
                "SELECT setting_key, value, is_secret FROM core.block_group_settings WHERE group_id = $1",
                RTU_CDR_GROUP_ID,
            )
            existing_file_ids = {
                int(r["id"])
                for r in await conn.fetch("SELECT id FROM block_rtu_cdr.ingested_files")
            }
            existing_eq_ids = {
                int(r["id"])
                for r in await conn.fetch("SELECT id FROM block_rtu.equipment")
            }
            saved_tariffs = await conn.fetch(
                "SELECT * FROM block_variables.tariffs ORDER BY id ASC"
            )

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            try:
                yield client, app
            finally:
                async with pool.acquire() as conn:
                    async with conn.transaction():
                        await conn.execute(
                            "DELETE FROM core.block_group_settings WHERE group_id = $1",
                            RTU_CDR_GROUP_ID,
                        )
                        for r in saved_settings:
                            await conn.execute(
                                """
                                INSERT INTO core.block_group_settings (group_id, setting_key, value, is_secret)
                                VALUES ($1, $2, $3, $4)
                                """,
                                RTU_CDR_GROUP_ID,
                                r["setting_key"],
                                r["value"],
                                r["is_secret"],
                            )
                        if not existing_file_ids:
                            await conn.execute("DELETE FROM block_rtu_cdr.ingested_files")
                        else:
                            await conn.execute(
                                "DELETE FROM block_rtu_cdr.ingested_files WHERE NOT (id = ANY($1::bigint[]))",
                                list(existing_file_ids),
                            )
                        if not existing_eq_ids:
                            await conn.execute("DELETE FROM block_rtu.equipment")
                        else:
                            await conn.execute(
                                "DELETE FROM block_rtu.equipment WHERE NOT (id = ANY($1::integer[]))",
                                list(existing_eq_ids),
                            )
                        await conn.execute("DELETE FROM block_variables.tariffs")
                        if saved_tariffs:
                            t_cols = [c for c in saved_tariffs[0].keys() if c != "id"]
                            await conn.copy_records_to_table(
                                "tariffs",
                                schema_name="block_variables",
                                records=[tuple(r[c] for c in t_cols) for r in saved_tariffs],
                                columns=t_cols,
                            )
                        await rebuild_monthly_stats(conn, view_key=VIEW_KEY_RAW)
                        await rebuild_monthly_stats(conn, view_key=VIEW_KEY_DETAILS)
                        await rebuild_monthly_stats(conn, view_key=VIEW_KEY_FILES)


@pytest.mark.asyncio
async def test_rtu_cdr_e2e_typed_partitioned_ingestion_views_and_xlsx(
    rtu_cdr_client,
    tmp_path: Path,
) -> None:
    client, app = rtu_cdr_client
    pool = app.state.db.require_pool()
    spool_dir = tmp_path / "cdr_spool"

    # 1. Verify sidebar group position & section order: Детализация first, Сырые данные second
    catalog = (await client.get("/api/blocks")).json()
    group_ids = [g["id"] for g in catalog["groups"]]
    assert group_ids.index("rtu_cdr") == group_ids.index("rtu") + 1
    cdr_blocks = [b for b in catalog["blocks"] if b["group_id"] == "rtu_cdr"]
    assert [b["id"] for b in cdr_blocks] == ["rtu_cdr_details", "rtu_cdr_marking", "rtu_cdr_raw"]
    assert [b["title"] for b in cdr_blocks] == ["Детализация", "Маркировка", "Сырые данные"]

    # 2. Verify settings API (FTP fields, secret redaction, connection test)
    s_get = await client.get("/api/block-groups/rtu_cdr/settings")
    assert s_get.status_code == 200
    s_body = s_get.json()
    assert s_body["group_title"] == "Трафик РТУ"
    field_keys = {f["key"] for f in s_body["fields"]}
    assert {
        "ftp_enabled",
        "ftp_login",
        "ftp_password",
        "ftp_upload_dir",
        "ftp_allowed_ips",
        "ftp_passive_host",
        "cdr_delimiter",
        "cdr_quotechar",
        "cdr_encoding",
        "cdr_file_retention_days",
        "voipmonitor_url",
        "voipmonitor_login",
        "voipmonitor_password",
        "voipmonitor_sensor_id",
        "voipmonitor_verify_ssl",
    }.issubset(field_keys)
    assert [ct["id"] for ct in s_body["connection_tests"]] == [
        "rtu_cdr_ftp_selfcheck",
        "rtu_cdr_voipmonitor",
    ]

    put_res = await client.put(
        "/api/block-groups/rtu_cdr/settings",
        json={
            "values": {
                "ftp_enabled": True,
                "ftp_login": "rtu_cdr",
                "ftp_password": "very-strong-password",
                "ftp_upload_dir": "/",
                "cdr_delimiter": ";",
                "cdr_quotechar": '"',
                "cdr_encoding": "auto",
                "voipmonitor_url": "https://voipmon.example.com",
                "voipmonitor_login": "oss_readonly",
                "voipmonitor_password": "vm-secret-password",
                "voipmonitor_sensor_id": 2,
                "voipmonitor_verify_ssl": True,
            }
        },
    )
    assert put_res.status_code == 200
    pw_field = next(f for f in put_res.json()["fields"] if f["key"] == "ftp_password")
    assert pw_field["has_value"] is True
    assert pw_field["value"] == ""
    vm_pw_field = next(f for f in put_res.json()["fields"] if f["key"] == "voipmonitor_password")
    assert vm_pw_field["has_value"] is True
    assert vm_pw_field["value"] == ""

    # Verify dynamic link_template on Calltrace In / Out when voipmonitor_url is configured
    det_meta_with_vm = (await client.get("/api/blocks/rtu_cdr_details/meta")).json()
    det_cols_by_key = {c["key"]: c for c in det_meta_with_vm["columns"]}
    assert det_cols_by_key["calltrace_in"]["link_template"] == "https://voipmon.example.com/admin.php?cdrId={value}"
    assert det_cols_by_key["calltrace_out"]["link_template"] == "https://voipmon.example.com/admin.php?cdrId={value}"

    # Clear VoIPmonitor credentials so the offline FTP/recalculate E2E test below makes zero external HTTP calls
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM core.block_group_settings WHERE group_id = $1 AND setting_key LIKE 'voipmonitor_%'",
            RTU_CDR_GROUP_ID,
        )

    # 3. Verify static meta: strictly 2 views ("raw", "files"), month_select scope, and 120 RTU headers
    curr_ym = current_utc_month_key()
    curr_year, curr_month = (int(p) for p in curr_ym.split("-"))
    prev_year, prev_month = (curr_year - 1, 12) if curr_month == 1 else (curr_year, curr_month - 1)
    prev_ym = f"{prev_year:04d}-{prev_month:02d}"

    meta = (await client.get("/api/blocks/rtu_cdr_raw/meta")).json()
    assert meta["dynamic_columns"] is False
    assert [v["id"] for v in meta["views"]] == ["raw", "files"]
    assert [v["label"] for v in meta["views"]] == ["Сырые данные (CDR)", "Журнал FTP-файлов"]
    assert any(
        c["id"] == "month" and c["kind"] == "month_select" and c["is_scope"] is True
        for c in meta["toolbar_controls"]
    )
    assert any(o["value"] == curr_ym and o["default"] is True for o in meta["toolbar_options"]["month"])
    col_keys = [c["key"] for c in meta["columns"]]
    col_labels = [c["label"] for c in meta["columns"]]
    col_formats = {c["key"]: c["format"] for c in meta["columns"]}
    assert col_keys[:120] == list(RTU_CDR_FIELD_KEYS)
    assert col_labels[:120] == list(RTU_CDR_FIELD_KEYS)
    assert col_keys[120:] == ["source_file", "loaded_at"]
    assert col_formats["in_ani"] == "mono"
    assert col_formats["in_dnis"] == "mono"
    assert col_formats["bill_ani"] == "mono_bold"
    assert col_formats["bill_dnis"] == "mono_bold"
    assert meta["row_highlights"][0] == {
        "column": "category",
        "equals": "Фантомный",
        "tone": "success",
    }

    # 3b. Verify "Детализация" meta: exact 20 columns, month_select scope, default sort by call_time desc
    det_meta = (await client.get("/api/blocks/rtu_cdr_details/meta")).json()
    assert det_meta["row_highlights"][0] == {
        "column": "category",
        "equals": "Фантомный",
        "tone": "success",
    }
    assert [c["label"] for c in det_meta["columns"]] == [
        "Дата",
        "Время",
        "Категория",
        "Тип",
        "Статус",
        "А-номер",
        "Сторона А",
        "Б-номер",
        "Сторона Б",
        "Переадресация",
        "Направление",
        "Секунды",
        "Минуты",
        "Стоимость",
        "Инициирующее устройство",
        "Терминирующее устройство",
        "Объект набора",
        "Код завершения",
        "Calltrace In",
        "Calltrace Out",
    ]
    assert det_meta["default_sort"] == {"column": "call_time", "direction": "desc"}
    det_col_formats = {c["key"]: c["format"] for c in det_meta["columns"]}
    assert det_col_formats["cost"] == "decimal_2"
    assert any(
        c["id"] == "month" and c["kind"] == "month_select" and c["is_scope"] is True
        for c in det_meta["toolbar_controls"]
    )
    assert any(o["value"] == curr_ym and o["default"] is True for o in det_meta["toolbar_options"]["month"])

    # Seed two test RTU equipment descriptions so Сторона А / Сторона Б & Категория can be verified
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO block_rtu.equipment (id, enabled, name, description, equipment_type_code, endpoint_number)
            VALUES
                (990001, TRUE, 'TestPBX_73833000012', 'Тест Клиент А', 6, '73833000012'),
                (990002, TRUE, 'TestPBX_73833000061', 'Тест Клиент Б', 6, '73833000061')
            ON CONFLICT (id) DO UPDATE SET description = EXCLUDED.description, endpoint_number = EXCLUDED.endpoint_number
            """
        )

    # 4. Verify partitioned DB table columns match all 120 canonical RTU keys
    async with pool.acquire() as conn:
        db_cols = {
            str(r["column_name"])
            for r in await conn.fetch(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'block_rtu_cdr' AND table_name = 'raw_cdrs'
                """
            )
        }
    assert set(RTU_CDR_FIELD_KEYS).issubset(db_cols)
    assert "extra_fields" in db_cols

    # 5. Stage realistic RTU 2.2 FTP files (including probe, reroute, multi-month, overlap dedup, extra col)
    async def _stage_file(name: str, content: bytes, ip: str = "192.0.2.55") -> int:
        tmp_f = tmp_path / f"upload_{time.monotonic_ns()}_{name}"
        tmp_f.write_bytes(content)
        sha, size = compute_file_sha256(tmp_f)
        archived = archive_incoming_file(tmp_f, spool_dir, name)
        return await register_received_file(
            pool,
            filename=name,
            spool_path=str(archived),
            remote_ip=ip,
            size_bytes=size,
            sha256=sha,
        )

    curr_d1 = f"{curr_ym}-10"
    curr_d2 = f"{curr_ym}-22"
    curr_d2_ru = f"22.{curr_month:02d}.{curr_year:04d}"
    prev_d1 = f"{prev_ym}-15"

    csv_curr = (
        '"cdr_id";"cdr_date";"in_ani";"in_dnis";"out_ani";"out_dnis";"bill_ani";"bill_dnis";'
        '"sig_node_name";"remote_src_sig_address";"conf_id";"src_name";"dst_name";"dp_name";"elapsed_time";'
        '"setup_time";"connect_time";"disconnect_time";"route_retries";"scd";"pdd";"src_media_bytes_in";'
        '"last_cdr";"in_orig_dnis";"out_orig_dnis";"disconnect_code_string";"disconnect_code_success";'
        '"src_disconnect_codes";"disconnect_code"\r\n'
        # 1. Reroute attempt 1 (last_cdr = "", unanswered, failed, Outgoing via a_party)
        f'"202612220000004113";"{curr_d2} 06:25:49";"73833000012";"79000000101";"73833000012";"79000000101";'
        '"73833000012";"79000000101";"signaling-1";"198.51.100.67:5060";"conf-test-0001";'
        '"TestPBX_73833000012";"Carrier_GW_01_LDC";"DP_Region_01_LDC";"";'
        f'"{curr_d2} 06:25:49";"";"{curr_d2} 06:26:01";"1";"";"";"0";"";"";"";'
        '"TS, 72 - Connect timeout";"0";"";"65608"\r\n'
        # 2. Reroute attempt 2 (last_cdr = "1", answered 7195ms -> 8s -> 1m, Outgoing)
        f'"202612220000004115";"{curr_d2} 06:25:49";"73833000012";"79000000101";"73833000012";"79000000101";'
        '"73833000012";"79000000101";"signaling-1";"198.51.100.67:5060";"conf-test-0001";'
        '"TestPBX_73833000012";"Service_Parking";"Service_Parking";"7195";'
        f'"{curr_d2} 06:25:49";"{curr_d2} 06:26:02";"{curr_d2} 06:26:09";"2";"10104";"4615";"106928";"1";"";"";'
        '"TS, 10 - BYE received";"1";"131088";"65546"\r\n'
        # 3. Incoming call with redirect & protective interval (2847ms -> 3s -> 0m) on earlier day (23:59:59)
        f'"202612100000004200";"{curr_d1} 23:59:59";"79000000980";"73833000061";"79000000980";"73833000061";'
        '"79000000980";"73833000061";"signaling-1";"198.51.100.67:5060";"c001";'
        '"Carrier_GW_01_Local";"TestPBX_73833000061";"TestPBX_73833000061-epdp";"2847";'
        f'"{curr_d1} 23:59:59";"{curr_d1} 23:59:59";"{curr_d1} 23:59:59";"0";"";"";"0";"1";"79000000304";"79000000304";'
        '"TS, 10 - BYE received";"1";"";"65546"\r\n'
        # 4. Outgoing local city call across different ABC prefixes of г. Новосибирск (73833 -> 73832, 2m -> Местный, 0.00)
        f'"202612150000004300";"{curr_ym}-15 12:00:00";"73833000012";"73832000022";"73833000012";"73832000022";'
        '"73833000012";"73832000022";"signaling-1";"198.51.100.67:5060";"c002";'
        '"TestPBX_73833000012";"Carrier_GW_01_Local";"DP_Region_01_Local";"75000";'
        f'"{curr_ym}-15 12:00:00";"{curr_ym}-15 12:00:01";"{curr_ym}-15 12:01:16";"0";"";"";"0";"1";"";"";'
        '"TS, 10 - BYE received";"1";"";"65546"\r\n'
    ).encode("utf-8")

    # Different month (previous UTC month) + overlapping cdr_id from curr month + unknown extra column
    # Includes 1 Phantom call and 1 Outgoing call (to verify tariff import updates ONLY current UTC month)
    csv_prev_and_overlap = (
        '"cdr_id";"cdr_date";"in_ani";"in_dnis";"elapsed_time";"last_cdr";"disconnect_code_success";"custom_rtu_tag"\r\n'
        f'"202611150000000001";"{prev_d1} 23:59:59";"73430000030";"79000000055";"61200";"1";"1";"vip-trunk"\r\n'
        f'"202611150000000002";"{prev_d1} 22:00:00";"73833000012";"79000000101";"61200";"1";"1";"prev-out"\r\n'
        f'"202612220000004115";"{curr_d2} 06:25:49";"73833000012";"79000000101";"7195";"1";"1";"dup-row"\r\n'
    ).encode("utf-8")

    await _stage_file("00000000000000000000000000000001.txt", b"Test")  # RTU FTP probe
    await _stage_file("20261222_062549", csv_curr)
    await _stage_file("20261222_062549_retry", csv_curr)  # exact SHA-256 duplicate
    await _stage_file("20261222_062600_empty0", b"")
    await _stage_file("20261222_062601_hdr", '"cdr_id";"cdr_date"\r\n'.encode("utf-8"))
    await _stage_file("20261115_235959", csv_prev_and_overlap)

    async def _noop_notify(**_kw):
        return 1

    total = await collect_pending_rtu_cdr_files(
        CollectorContext(
            block_id="rtu_cdr_raw",
            schema_name="block_rtu_cdr",
            pool=pool,
            notify_updated=_noop_notify,
        ),
        spool_dir=spool_dir,
    )
    assert total >= 4

    # 6. Verify automatic monthly partitions were created for both raw_cdrs and cdr_details
    prev_part_sfx = f"{prev_year:04d}_{prev_month:02d}"
    curr_part_sfx = f"{curr_year:04d}_{curr_month:02d}"
    async with pool.acquire() as conn:
        part_raw_prev = await conn.fetchval(
            f"SELECT to_regclass('block_rtu_cdr.raw_cdrs_{prev_part_sfx}') IS NOT NULL"
        )
        part_raw_curr = await conn.fetchval(
            f"SELECT to_regclass('block_rtu_cdr.raw_cdrs_{curr_part_sfx}') IS NOT NULL"
        )
        part_det_prev = await conn.fetchval(
            f"SELECT to_regclass('block_rtu_cdr.cdr_details_{prev_part_sfx}') IS NOT NULL"
        )
        part_det_curr = await conn.fetchval(
            f"SELECT to_regclass('block_rtu_cdr.cdr_details_{curr_part_sfx}') IS NOT NULL"
        )
        extra_raw = await conn.fetchval(
            "SELECT extra_fields FROM block_rtu_cdr.raw_cdrs WHERE cdr_id = '202611150000000001'"
        )
    assert part_raw_prev is True
    assert part_raw_curr is True
    assert part_det_prev is True
    assert part_det_curr is True
    assert json.loads(extra_raw) == {"custom_rtu_tag": "vip-trunk"}

    # 7. Default query on raw_cdrs is strictly scoped to CURRENT UTC month!
    rows_res = await client.post(
        "/api/blocks/rtu_cdr_raw/rows",
        json={
            "filters": {
                "cdr_id": {
                    "values": [
                        "202612220000004113",
                        "202612220000004115",
                        "202612100000004200",
                        "202611150000000001",
                    ]
                }
            }
        },
    )
    assert rows_res.status_code == 200
    rows_body = rows_res.json()
    # Only the 3 current-month rows appear by default (previous month is excluded by active month scope)
    assert rows_body["filtered_total"] == 3
    by_id = {r["cdr_id"]: r for r in rows_body["rows"]}
    assert "202611150000000001" not in by_id

    # Month dropdown options are returned with live counts and formatted labels
    raw_month_opts = rows_body["toolbar_options"]["month"]
    raw_opts_by_val = {o["value"]: o for o in raw_month_opts}
    assert curr_ym in raw_opts_by_val and prev_ym in raw_opts_by_val
    assert raw_opts_by_val[curr_ym]["default"] is True
    assert raw_opts_by_val[curr_ym]["count"] >= 3
    assert raw_opts_by_val[prev_ym]["count"] >= 1
    assert raw_opts_by_val[prev_ym]["label"] == format_ru_month_label(prev_ym, raw_opts_by_val[prev_ym]["count"])

    r_fail = by_id["202612220000004113"]
    assert r_fail["cdr_date"] == f"{curr_d2}T06:25:49"
    assert r_fail["elapsed_time"] is None
    assert r_fail["last_cdr"] is False
    assert r_fail["disconnect_code_success"] is False
    assert r_fail["route_retries"] == 1

    r_ok = by_id["202612220000004115"]
    assert r_ok["cdr_date"] == f"{curr_d2}T06:25:49"
    assert r_ok["connect_time"] == f"{curr_d2}T06:26:02"
    assert r_ok["elapsed_time"] == 7195
    assert r_ok["src_media_bytes_in"] == 106928
    assert r_ok["last_cdr"] is True
    assert r_ok["disconnect_code_success"] is True
    assert r_ok["disconnect_code"] == 65546

    # 8. Selecting previous UTC month via custom_filters.month returns previous month rows
    prev_res = await client.post(
        "/api/blocks/rtu_cdr_raw/rows",
        json={
            "custom_filters": {"month": prev_ym},
            "filters": {
                "cdr_id": {"values": ["202611150000000001", "202612220000004115"]},
            },
        },
    )
    assert prev_res.status_code == 200
    assert prev_res.json()["filtered_total"] == 1
    assert prev_res.json()["rows"][0]["cdr_id"] == "202611150000000001"
    assert prev_res.json()["rows"][0]["cdr_date"] == f"{prev_d1}T23:59:59"
    # Raw CDR rows expose hidden `category` from cdr_details for Phantom row highlighting
    assert prev_res.json()["rows"][0]["category"] == "Фантомный"

    # Invalid month key returns 400
    bad_month_res = await client.post(
        "/api/blocks/rtu_cdr_raw/rows",
        json={"custom_filters": {"month": "2026-13"}},
    )
    assert bad_month_res.status_code == 400

    facets_res = await client.post("/api/blocks/rtu_cdr_raw/facets/disconnect_code_success", json={})
    assert facets_res.status_code == 200
    facet_vals = {item["value"] for item in facets_res.json()["items"]}
    assert {"true", "false"}.issubset(facet_vals)

    # 9. Verify "Детализация" (rtu_cdr_details): enrichment, category, redirect, seconds/minutes, chronological call_time sort
    det_res = await client.post(
        "/api/blocks/rtu_cdr_details/rows",
        json={
            "filters": {
                "a_number": {"values": ["73833000012", "79000000980"]},
            }
        },
    )
    assert det_res.status_code == 200
    det_body = det_res.json()
    assert det_body["filtered_total"] == 4
    det_rows = det_body["rows"]

    # Chronological default sort (call_time DESC -> cdr_date DESC): day 22 (06:25:49) MUST precede day 15 and day 10 (23:59:59)!
    assert det_rows[0]["call_date"] == curr_d2
    assert det_rows[1]["call_date"] == curr_d2
    assert det_rows[2]["call_date"] == f"{curr_ym}-15"
    assert det_rows[3]["call_date"] == curr_d1
    assert det_rows[3]["call_time"] == "23:59:59"

    # Verify reroute attempt 1 (last_cdr=False, unanswered -> 0s / 0m, Outgoing via Тест Клиент А)
    det_fail = next(r for r in det_rows if r["disconnect_code"] == "TS, 72 - Connect timeout")
    assert det_fail["category"] == "Исходящий"
    assert det_fail["call_type"] == "Мобильный"
    assert det_fail["call_status"] == "Неуспешный"
    assert det_fail["a_number"] == "73833000012"
    assert det_fail["a_party"] == "Тест Клиент А"
    assert det_fail["b_party"] is None
    assert det_fail["direction"] == "Мобильные РФ"
    assert det_fail["duration_sec"] == 0
    assert det_fail["bill_minutes"] == 0
    assert det_fail["cost"] == 0.0
    assert det_fail["last_cdr"] is False
    assert det_fail["disconnect_code_success"] is False
    assert det_fail["src_device"] == "TestPBX_73833000012"
    assert det_fail["dst_device"] == "Carrier_GW_01_LDC"
    assert det_fail["dialpeer"] == "DP_Region_01_LDC"

    # Verify reroute attempt 2 (7195ms -> 8s -> 1m, Outgoing -> 1 * 1.80 = 1.80, Service_Parking -> Паркинг)
    det_ok = next(r for r in det_rows if r["dst_device"] == "Service_Parking")
    assert det_ok["category"] == "Исходящий"
    assert det_ok["call_type"] == "Мобильный"
    assert det_ok["call_status"] == "Паркинг"
    assert det_ok["direction"] == "Мобильные РФ"
    assert det_ok["duration_sec"] == 8
    assert det_ok["bill_minutes"] == 1
    assert det_ok["cost"] == 1.8
    assert det_ok["last_cdr"] is True
    assert det_ok["disconnect_code"] == "TS, 10 - BYE received"

    # Verify local city call (73833000012 -> 73832000022: both г. Новосибирск -> Местный, 0.00 despite 2 bill_minutes)
    det_local = det_rows[2]
    assert det_local["category"] == "Исходящий"
    assert det_local["call_type"] == "Местный"
    assert det_local["call_status"] == "Успешный"
    assert det_local["direction"] == "г. Новосибирск"
    assert det_local["duration_sec"] == 75
    assert det_local["bill_minutes"] == 2
    assert det_local["cost"] == 0.0

    # Verify Incoming call with redirect & 3s protective interval (2847ms -> 3s -> 0m; call_type by a_number, no direction/cost)
    det_inc = det_rows[3]
    assert det_inc["category"] == "Входящий"
    assert det_inc["call_type"] == "Мобильный"
    assert det_inc["call_status"] == "Успешный"
    assert det_inc["a_party"] is None
    assert det_inc["b_number"] == "73833000061"
    assert det_inc["b_party"] == "Тест Клиент Б"
    assert det_inc["redirect_number"] == "79000000304"
    assert det_inc["direction"] is None
    assert det_inc["duration_sec"] == 3
    assert det_inc["bill_minutes"] == 0
    assert det_inc["cost"] is None

    # Verify previous month in Детализация (Phantom -> call_type by a_number, no direction/cost; Outgoing -> 2m * 1.80 = 3.60)
    det_prev_res = await client.post(
        "/api/blocks/rtu_cdr_details/rows",
        json={
            "custom_filters": {"month": prev_ym},
            "filters": {"a_number": {"values": ["73430000030", "73833000012"]}},
        },
    )
    assert det_prev_res.status_code == 200
    det_prev_by_a = {r["a_number"]: r for r in det_prev_res.json()["rows"]}
    det_prev = det_prev_by_a["73430000030"]
    assert det_prev["category"] == "Фантомный"
    assert det_prev["call_type"] == "Междугородный"
    assert det_prev["call_status"] == "Успешный"
    assert det_prev["direction"] is None
    assert det_prev["cost"] is None

    # Verify call_status facets expose all three statuses in current month
    status_facets_res = await client.post("/api/blocks/rtu_cdr_details/facets/call_status", json={})
    assert status_facets_res.status_code == 200
    status_facet_vals = {item["value"] for item in status_facets_res.json()["items"]}
    assert {"Паркинг", "Успешный", "Неуспешный"}.issubset(status_facet_vals)
    assert det_prev["duration_sec"] == 62
    assert det_prev["bill_minutes"] == 2
    assert det_prev["call_date"] == prev_d1

    det_prev_out = det_prev_by_a["73833000012"]
    assert det_prev_out["category"] == "Исходящий"
    assert det_prev_out["call_type"] == "Мобильный"
    assert det_prev_out["direction"] == "Мобильные РФ"
    assert det_prev_out["bill_minutes"] == 2
    assert det_prev_out["cost"] == 3.6

    # Verify importing updated Tariffs XLSX queues an async worker recalculate for ONLY current UTC month
    # (preserving previous month and never blocking the HTTP request!)
    t_buf = io.BytesIO()
    t_wb = xlsxwriter.Workbook(t_buf, {"in_memory": True})
    t_ws = t_wb.add_worksheet("Тарификация")
    for ci, h in enumerate(["Направление", "Регион", "ABC", "Разрядность", "Нумерация", "Тип", "Цена"]):
        t_ws.write(0, ci, h)
    for ci, v in enumerate(["Мобильные РФ (обн.)", "Российская Федерация", "79", "11", 7, "Мобильный", 2.5]):
        t_ws.write(1, ci, v)
    t_wb.close()
    imp_res = await client.post(
        "/api/blocks/variables_tariffs/import/xlsx",
        files={
            "file": (
                "tariffs_updated.xlsx",
                t_buf.getvalue(),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        data={"mode": "replace"},
    )
    assert imp_res.status_code == 200
    imp_body = imp_res.json()
    assert isinstance(imp_body.get("recalculate_command_id"), int)

    from app.worker import BlockWorker

    worker = BlockWorker()
    worker.db = app.state.db
    worker.registry = app.state.registry
    await worker._process_pending_commands(wait=True)

    det_curr_after_tariff = await client.post(
        "/api/blocks/rtu_cdr_details/rows",
        json={"filters": {"a_number": {"values": ["73833000012"]}}},
    )
    curr_ok_after = next(
        r for r in det_curr_after_tariff.json()["rows"] if r["dst_device"] == "Service_Parking"
    )
    curr_fail_after = next(
        r for r in det_curr_after_tariff.json()["rows"] if r["disconnect_code"] == "TS, 72 - Connect timeout"
    )
    assert curr_ok_after["direction"] == "Мобильные РФ (обн.)"
    assert curr_ok_after["cost"] == 2.5
    assert curr_fail_after["direction"] == "Мобильные РФ (обн.)"
    assert curr_fail_after["cost"] == 0.0

    # Previous month MUST remain untouched with its historical tariff!
    det_prev_after_tariff = await client.post(
        "/api/blocks/rtu_cdr_details/rows",
        json={
            "custom_filters": {"month": prev_ym},
            "filters": {"a_number": {"values": ["73833000012"]}},
        },
    )
    assert det_prev_after_tariff.json()["rows"][0]["direction"] == "Мобильные РФ"
    assert det_prev_after_tariff.json()["rows"][0]["cost"] == 3.6

    # Verify DD.MM.YYYY search and range filter on call_date
    det_date_search = await client.post(
        "/api/blocks/rtu_cdr_details/rows",
        json={
            "filters": {
                "call_date": {"contains": curr_d2_ru},
                "a_number": {"values": ["73833000012", "79000000980"]},
            }
        },
    )
    assert det_date_search.status_code == 200
    assert det_date_search.json()["filtered_total"] == 2

    # Verify recalculate action queues to worker and updates party description when RTU equipment changes
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE block_rtu.equipment SET description = 'Обновлённый Клиент А' WHERE id = 990001"
        )
    recalc_res = await client.post(
        "/api/blocks/rtu_cdr_details/actions/recalculate",
        json={"payload": {"month": curr_ym}},
    )
    assert recalc_res.status_code == 200
    recalc_body = recalc_res.json()
    assert recalc_body["status"] == "queued"
    assert recalc_body["mode"] == "worker"

    await worker._process_pending_commands(wait=True)

    det_after = await client.post(
        "/api/blocks/rtu_cdr_details/rows",
        json={"filters": {"a_number": {"values": ["73833000012"]}}},
    )
    assert det_after.json()["rows"][0]["a_party"] == "Обновлённый Клиент А"

    # Verify startup backfill recovers deleted detail rows cleanly
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM block_rtu_cdr.cdr_details WHERE cdr_id = '202612220000004115'")
    await backfill_missing_cdr_details(pool)
    async with pool.acquire() as conn:
        restored = await conn.fetchval(
            "SELECT COUNT(*) FROM block_rtu_cdr.cdr_details WHERE cdr_id = '202612220000004115'"
        )
    assert restored == 1

    # 10. XLSX export for raw_cdrs and cdr_details uses DD.MM.YYYY format
    xlsx_res = await client.post(
        "/api/blocks/rtu_cdr_raw/export/xlsx",
        json={"filters": {"cdr_id": {"values": ["202612220000004115"]}}},
    )
    assert xlsx_res.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_res.content))
    ws = wb.active
    assert ws is not None
    exported_headers = [ws.cell(row=1, column=idx).value for idx in range(1, 123)]
    assert exported_headers[:120] == list(RTU_CDR_FIELD_KEYS)
    assert exported_headers[120:] == ["Файл", "Загружено"]
    assert ws.max_row == 2
    assert ws.cell(row=2, column=1).value == "202612220000004115"
    assert ws.cell(row=2, column=2).value == f"{curr_d2_ru} 06:25:49"

    det_xlsx_res = await client.post(
        "/api/blocks/rtu_cdr_details/export/xlsx",
        json={"filters": {"a_number": {"values": ["73833000012"]}}},
    )
    assert det_xlsx_res.status_code == 200
    det_wb = openpyxl.load_workbook(io.BytesIO(det_xlsx_res.content))
    det_ws = det_wb.active
    assert det_ws is not None
    assert det_ws.cell(row=1, column=1).value == "Дата"
    assert det_ws.cell(row=1, column=11).value == "Направление"
    assert det_ws.cell(row=1, column=14).value == "Стоимость"
    assert det_ws.cell(row=2, column=1).value == curr_d2_ru
    assert det_ws.cell(row=2, column=2).value == "06:25:49"
    assert det_ws.cell(row=2, column=11).value == "Мобильные РФ (обн.)"
    assert det_ws.cell(row=2, column=14).number_format == "#,##0.00"

    # 11. Secondary view "files" shows probe/loaded/duplicate/empty with monthly UTC scope
    files_res = await client.post("/api/blocks/rtu_cdr_raw/rows", json={"view": "files"})
    assert files_res.status_code == 200
    files_body = files_res.json()
    assert any(o["value"] == curr_ym and o["default"] is True for o in files_body["toolbar_options"]["month"])
    files_by_name = {r["filename"]: r for r in files_body["rows"]}
    assert files_by_name["00000000000000000000000000000001.txt"]["status"] == "probe"
    assert files_by_name["20261222_062549"]["status"] == "loaded"
    assert files_by_name["20261222_062549"]["rows_inserted"] == 4
    assert files_by_name["20261222_062549_retry"]["status"] == "duplicate"
    assert files_by_name["20261222_062600_empty0"]["status"] == "empty"
    assert files_by_name["20261222_062601_hdr"]["status"] == "empty"
    assert files_by_name["20261115_235959"]["status"] == "loaded"
    assert files_by_name["20261115_235959"]["rows_total"] == 3
    assert files_by_name["20261115_235959"]["rows_inserted"] == 2  # 2 new + 1 deduped by cdr_id


@pytest.mark.asyncio
async def test_voipmonitor_client_validation_and_connection_test() -> None:
    # 1. URL normalization strips GUI/API suffixes while preserving subpath & port
    assert normalize_voipmonitor_base_url("http://voipmon.example.com/") == "http://voipmon.example.com"
    assert (
        normalize_voipmonitor_base_url("http://voipmon.example.com/admin.php")
        == "http://voipmon.example.com"
    )
    assert (
        normalize_voipmonitor_base_url("https://vm.example.com:8443/voipmon/php/api.php")
        == "https://vm.example.com:8443/voipmon"
    )
    assert normalize_voipmonitor_base_url("10.20.30.40") == "https://10.20.30.40"

    # SSRF / malformed URL rejections
    for bad_url in (
        "",
        "http://localhost/php/api.php",
        "http://127.0.0.1",
        "http://169.254.169.254/latest/meta-data",
        "http://backend:8000",
        "http://user:pass@voipmon.example.com",
        "ftp://voipmon.example.com",
    ):
        with pytest.raises(VoipmonitorConfigError):
            normalize_voipmonitor_base_url(bad_url)

    # 2. Strictly read-only task allowlist
    assert assert_read_only_voipmonitor_task("getVoipCalls") == "getVoipCalls"
    assert assert_read_only_voipmonitor_task("listCdrIds") == "listCdrIds"
    for forbidden in ("getShareURL", "handleActiveCall", "deleteCdr", ""):
        with pytest.raises(VoipmonitorReadOnlyViolation):
            assert_read_only_voipmonitor_task(forbidden)

    # 3. Config validation (missing fields & invalid sensor_id)
    missing_res = await check_voipmonitor_connection({"voipmonitor_url": "http://voipmon.example.com"})
    assert missing_res.ok is False
    assert "Логин" in missing_res.message and "Пароль" in missing_res.message

    with pytest.raises(VoipmonitorConfigError):
        parse_voipmonitor_config(
            {
                "voipmonitor_url": "http://voipmon.example.com",
                "voipmonitor_login": "ro",
                "voipmonitor_password": "secret",
                "voipmonitor_sensor_id": "0",
            }
        )

    # 4. Successful read-only connection check with JSON list + sensor auto-discovery
    captured_requests: list[dict] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == "http://voipmon.example.com/php/api.php"
        parsed_form = parse_qs(request.content.decode("utf-8"), keep_blank_values=True)
        payload = {
            "task": parsed_form["task"][0],
            "user": parsed_form["user"][0],
            "password": parsed_form["password"][0],
            "params": json.loads(parsed_form["params"][0]),
        }
        captured_requests.append(payload)
        assert payload["task"] == "getVoipCalls"
        assert payload["user"] == "oss_ro"
        assert payload["password"] == "super-secret"
        return httpx.Response(
            200,
            json={
                "cdr": [
                    {"cdrId": "1001", "id_sensor": "2", "callId": "cid-1"},
                    {"cdrId": "1002", "id_sensor": "5", "callId": "cid-2"},
                ],
                "success": True,
            },
        )

    ok_res = await check_voipmonitor_connection(
        {
            "voipmonitor_url": "http://voipmon.example.com/admin.php",
            "voipmonitor_login": "oss_ro",
            "voipmonitor_password": "super-secret",
        },
        transport=httpx.MockTransport(ok_handler),
    )
    assert ok_res.ok is True
    assert "получено CDR: 2" in ok_res.message
    assert "2, 5" in ok_res.message
    assert ok_res.details["seen_sensors"] == ["2", "5"]
    assert "id_sensor" not in captured_requests[0]["params"]

    # 5. Sensor ID filter passed when configured
    ok_sensor_res = await check_voipmonitor_connection(
        {
            "voipmonitor_url": "http://voipmon.example.com",
            "voipmonitor_login": "oss_ro",
            "voipmonitor_password": "super-secret",
            "voipmonitor_sensor_id": "2",
        },
        transport=httpx.MockTransport(ok_handler),
    )
    assert ok_sensor_res.ok is True
    assert "id_sensor=2" in ok_sensor_res.message
    assert captured_requests[1]["params"]["id_sensor"] == 2

    # 6. Auth failure (JSON success=false), HTTP 401, and HTTP 301 redirect hints
    err_json_res = await check_voipmonitor_connection(
        {
            "voipmonitor_url": "http://voipmon.example.com",
            "voipmonitor_login": "oss_ro",
            "voipmonitor_password": "bad",
        },
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                json={"success": False, "errors": {"reason": "Invalid username or password"}},
            )
        ),
    )
    assert err_json_res.ok is False
    assert "Invalid username or password" in err_json_res.message

    denied_res = await check_voipmonitor_connection(
        {
            "voipmonitor_url": "http://voipmon.example.com",
            "voipmonitor_login": "oss_ro",
            "voipmonitor_password": "bad",
        },
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                json={"error": "access denied", "success": False},
            )
        ),
    )
    assert denied_res.ok is False
    assert "access denied" in denied_res.message and "Username" in denied_res.message

    redirect_res = await check_voipmonitor_connection(
        {
            "voipmonitor_url": "http://voipmon.example.com",
            "voipmonitor_login": "oss_ro",
            "voipmonitor_password": "secret",
        },
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                301,
                headers={"Location": "https://voipmon.example.com/php/api.php"},
            )
        ),
    )
    assert redirect_res.ok is False
    assert "HTTP 301" in redirect_res.message and "https://" in redirect_res.message

    html_res = await check_voipmonitor_connection(
        {
            "voipmonitor_url": "http://voipmon.example.com",
            "voipmonitor_login": "oss_ro",
            "voipmonitor_password": "secret",
        },
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, text="<html><body>Login</body></html>")
        ),
    )
    assert html_res.ok is False
    assert "HTML вместо JSON" in html_res.message


def test_calltrace_four_factor_strict_matcher_and_window_grouping() -> None:
    ref = datetime(2026, 12, 22, 11, 5, 55)
    valid_cand = {
        "cdrId": "3398119",
        "id_sensor": "10",
        "callId": "5df7d440@198.51.100.67:5060",
        "sipcallerip": "198.51.100.67",
        "sipcalledip": "203.0.113.180",
        "calldate": "2026-12-22 11:05:55.412",
    }

    # Exact 4-factor match succeeds (strips :port from RTU sig addresses)
    assert (
        match_voipmonitor_leg(
            expected_call_id="5df7d440@198.51.100.67:5060",
            expected_src_ip="198.51.100.67:5060",
            expected_dst_ip="203.0.113.180:5060",
            ref_time=ref,
            candidates=[valid_cand],
        )
        == "3398119"
    )

    # Identical cdrId repeated across overlap boundary deduplicates cleanly
    assert (
        match_voipmonitor_leg(
            expected_call_id="5df7d440@198.51.100.67:5060",
            expected_src_ip="198.51.100.67:5060",
            expected_dst_ip="203.0.113.180:5060",
            ref_time=ref,
            candidates=[valid_cand, dict(valid_cand)],
        )
        == "3398119"
    )

    # Ambiguity (>1 distinct cdrId) returns None (zero guessing!)
    dup_cand = {**valid_cand, "cdrId": "3398120", "id_sensor": "13"}
    assert (
        match_voipmonitor_leg(
            expected_call_id="5df7d440@198.51.100.67:5060",
            expected_src_ip="198.51.100.67:5060",
            expected_dst_ip="203.0.113.180:5060",
            ref_time=ref,
            candidates=[valid_cand, dup_cand],
        )
        is None
    )

    # Optional required_sensor_id resolves ambiguity cleanly
    assert (
        match_voipmonitor_leg(
            expected_call_id="5df7d440@198.51.100.67:5060",
            expected_src_ip="198.51.100.67:5060",
            expected_dst_ip="203.0.113.180:5060",
            ref_time=ref,
            candidates=[valid_cand, dup_cand],
            required_sensor_id=10,
        )
        == "3398119"
    )

    # Wrong IP direction / wrong IP / time > 15s / missing inputs all rejected
    assert (
        match_voipmonitor_leg(
            expected_call_id="5df7d440@198.51.100.67:5060",
            expected_src_ip="203.0.113.180:5060",
            expected_dst_ip="198.51.100.67:5060",
            ref_time=ref,
            candidates=[valid_cand],
        )
        is None
    )
    assert (
        match_voipmonitor_leg(
            expected_call_id="5df7d440@198.51.100.67:5060",
            expected_src_ip="198.51.100.67:5060",
            expected_dst_ip="203.0.113.180:5060",
            ref_time=ref + timedelta(seconds=20),
            candidates=[valid_cand],
        )
        is None
    )
    assert (
        match_voipmonitor_leg(
            expected_call_id=None,
            expected_src_ip="198.51.100.67:5060",
            expected_dst_ip="203.0.113.180:5060",
            ref_time=ref,
            candidates=[valid_cand],
        )
        is None
    )

    # Window grouping splits gaps > 30 minutes into minimal chunks
    def _mk_row(idx: int, dt: datetime) -> PendingCalltraceRow:
        return PendingCalltraceRow(
            cdr_date=dt,
            cdr_id=f"c{idx}",
            calltrace_in=None,
            calltrace_out=None,
            calltrace_attempts=0,
            setup_time=dt,
            term_setup_time=dt,
            src_in_leg_call_id=f"in-{idx}",
            src_out_leg_call_id=f"out-{idx}",
            remote_src_sig_address="192.0.2.1:5060",
            local_src_sig_address="203.0.113.180:5060",
            local_dst_sig_address="203.0.113.180:5060",
            remote_dst_sig_address="192.0.2.2:5060",
        )

    t0 = datetime(2026, 12, 22, 8, 0, 0)
    windows = group_pending_rows_into_windows(
        [
            _mk_row(1, t0),
            _mk_row(2, t0 + timedelta(minutes=10)),
            _mk_row(3, t0 + timedelta(minutes=29)),
            _mk_row(4, t0 + timedelta(hours=2)),
        ]
    )
    assert [len(w) for w in windows] == [3, 1]


@pytest.mark.asyncio
async def test_voipmonitor_calltrace_e2e_enrichment_links_and_recalculate_preservation(
    rtu_cdr_client,
    tmp_path: Path,
) -> None:
    client, app = rtu_cdr_client
    pool = app.state.db.require_pool()
    spool_dir = tmp_path / "ct_spool"

    curr_ym = current_utc_month_key()
    curr_year, curr_month = (int(p) for p in curr_ym.split("-"))
    call_dt_str = f"{curr_year:04d}-{curr_month:02d}-10 10:00:00"
    # Failover outgoing leg starts 45 seconds after incoming setup_time!
    term_dt_str = f"{curr_year:04d}-{curr_month:02d}-10 10:00:45"

    # Configure VoIPmonitor settings (no sensor_id filter -> matches sensors 10 and 14)
    put_res = await client.put(
        "/api/block-groups/rtu_cdr/settings",
        json={
            "values": {
                "voipmonitor_url": "https://voipmon.example.com",
                "voipmonitor_login": "oss_ro",
                "voipmonitor_password": "vm-secret-password",
                "voipmonitor_verify_ssl": True,
            }
        },
    )
    assert put_res.status_code == 200

    # Ingest 2 RTU CDRs:
    # 1) Normal call (Service_Parking failover: In on sensor 10, Out on sensor 14, +45s term_setup_time)
    # 2) Failed call before outgoing leg created (src_out_leg_call_id empty -> Out stays NULL, attempts=MAX)
    csv_body = (
        '"cdr_id";"cdr_date";"setup_time";"term_setup_time";"bill_ani";"bill_dnis";'
        '"src_in_leg_call_id";"src_out_leg_call_id";'
        '"remote_src_sig_address";"local_src_sig_address";'
        '"local_dst_sig_address";"remote_dst_sig_address";'
        '"dp_name";"elapsed_time";"last_cdr";"disconnect_code_success"\n'
        f'"ct_call_1";"{call_dt_str}";"{call_dt_str}";"{term_dt_str}";"73430000030";"79000000950";'
        '"in-cid-1@198.51.100.67:5060";"out-cid-0001";'
        '"198.51.100.67:5060";"203.0.113.180:5060";'
        '"203.0.113.180:5060";"203.0.113.183:5060";'
        '"Service_Parking";"12000";"1";"1"\n'
        f'"ct_call_2";"{call_dt_str}";"{call_dt_str}";"";"73430000030";"79000000951";'
        '"in-cid-2@198.51.100.67:5060";"";'
        '"198.51.100.67:5060";"203.0.113.180:5060";'
        '"203.0.113.180:5060";"";'
        '"Route_Failed";"0";"1";"0"\n'
    ).encode("utf-8")

    in_path = tmp_path / "ct_batch.csv"
    in_path.write_bytes(csv_body)
    sha, size = compute_file_sha256(in_path)
    archived = archive_incoming_file(in_path, spool_dir, "ct_batch.csv")
    fid = await register_received_file(
        pool,
        filename="ct_batch.csv",
        spool_path=str(archived),
        remote_ip="10.0.0.1",
        size_bytes=size,
        sha256=sha,
    )

    from blocks.rtu_cdr.ingest import ingest_file_record

    res_ing = await ingest_file_record(pool, fid, CsvParseOptions())
    assert res_ing["rows_inserted"] == 2

    vm_calls_seen = 0

    def mock_vm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal vm_calls_seen
        vm_calls_seen += 1
        return httpx.Response(
            200,
            json={
                "cdr": [
                    {
                        "cdrId": "3398119",
                        "id_sensor": "10",
                        "callId": "in-cid-1@198.51.100.67:5060",
                        "sipcallerip": "198.51.100.67",
                        "sipcalledip": "203.0.113.180",
                        "calldate": f"{call_dt_str}.566",
                    },
                    {
                        "cdrId": "3398225",
                        "id_sensor": "14",
                        "callId": "out-cid-0001",
                        "sipcallerip": "203.0.113.180",
                        "sipcalledip": "203.0.113.183",
                        "calldate": f"{term_dt_str}.210",
                    },
                    {
                        "cdrId": "3398120",
                        "id_sensor": "10",
                        "callId": "in-cid-2@198.51.100.67:5060",
                        "sipcallerip": "198.51.100.67",
                        "sipcalledip": "203.0.113.180",
                        "calldate": f"{call_dt_str}.800",
                    },
                ],
                "success": True,
            },
        )

    enrich_stats = await enrich_missing_calltraces(
        pool,
        transport=httpx.MockTransport(mock_vm_handler),
        notify=False,
    )
    assert vm_calls_seen == 1
    assert enrich_stats["updated_rows"] == 2
    assert enrich_stats["matched_in"] == 2
    assert enrich_stats["matched_out"] == 1

    # Second pass immediately skips both rows (call 1 fully resolved, call 2 has NULL out Call-ID -> marked done)
    enrich_stats_2 = await enrich_missing_calltraces(
        pool,
        transport=httpx.MockTransport(mock_vm_handler),
        notify=False,
    )
    assert vm_calls_seen == 1
    assert enrich_stats_2["checked"] == 0

    async with pool.acquire() as conn:
        db_rows = {
            r["cdr_id"]: dict(r)
            for r in await conn.fetch(
                """
                SELECT cdr_id, calltrace_in, calltrace_out, calltrace_attempts
                FROM block_rtu_cdr.cdr_details
                WHERE cdr_id IN ('ct_call_1', 'ct_call_2')
                """
            )
        }
    assert db_rows["ct_call_1"]["calltrace_in"] == "3398119"
    assert db_rows["ct_call_1"]["calltrace_out"] == "3398225"
    assert db_rows["ct_call_1"]["calltrace_attempts"] == MAX_CALLTRACE_ATTEMPTS
    assert db_rows["ct_call_2"]["calltrace_in"] == "3398120"
    assert db_rows["ct_call_2"]["calltrace_out"] is None
    assert db_rows["ct_call_2"]["calltrace_attempts"] == MAX_CALLTRACE_ATTEMPTS

    # Recalculate preserves already verified calltrace_in / calltrace_out!
    await recalculate_cdr_details(pool, month_key=curr_ym)
    async with pool.acquire() as conn:
        kept = await conn.fetchrow(
            "SELECT calltrace_in, calltrace_out FROM block_rtu_cdr.cdr_details WHERE cdr_id = 'ct_call_1'"
        )
    assert kept["calltrace_in"] == "3398119"
    assert kept["calltrace_out"] == "3398225"

    # XLSX export writes clickable VoIPmonitor hyperlinks for Calltrace In and Calltrace Out
    xlsx_res = await client.post(
        "/api/blocks/rtu_cdr_details/export/xlsx",
        json={"filters": {"b_number": {"values": ["79000000950"]}}},
    )
    assert xlsx_res.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_res.content))
    ws = wb.active
    assert ws is not None
    headers = {ws.cell(row=1, column=idx).value: idx for idx in range(1, ws.max_column + 1)}
    ct_in_cell = ws.cell(row=2, column=headers["Calltrace In"])
    ct_out_cell = ws.cell(row=2, column=headers["Calltrace Out"])
    assert ct_in_cell.value == "3398119"
    assert ct_in_cell.hyperlink is not None
    assert ct_in_cell.hyperlink.target == "https://voipmon.example.com/admin.php?cdrId=3398119"
    assert ct_out_cell.value == "3398225"
    assert ct_out_cell.hyperlink is not None
    assert ct_out_cell.hyperlink.target == "https://voipmon.example.com/admin.php?cdrId=3398225"


def test_cdr_decompress_size_limit_and_secret_repr_redaction() -> None:
    from blocks.itoolabs.client import ItooLabsConfig, ItooLabsConfigError, normalize_itoolabs_base_url
    from blocks.rtu.client import RtuConfigError, normalize_rtu_wsdl_url
    from blocks.rtu_cdr.ingest import decompress_cdr_payload
    from blocks.rtu_cdr.voipmonitor_client import VoipmonitorConfig

    # 1. Bounded gzip and zip decompression rejects payloads exceeding max_bytes
    big_text = b"A" * 4096
    gz_big = gzip.compress(big_text)
    with pytest.raises(ValueError, match="лимит"):
        decompress_cdr_payload(gz_big, "bomb.csv.gz", max_bytes=1024)

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bomb.csv", big_text)
    with pytest.raises(ValueError, match="лимит"):
        decompress_cdr_payload(zip_buf.getvalue(), "bomb.zip", max_bytes=1024)

    # 2. Passwords are excluded from repr() of config dataclasses
    vm_cfg = VoipmonitorConfig(
        base_url="https://voipmon.example.com",
        login="ro",
        password="super-secret-vm-password",
    )
    assert "super-secret-vm-password" not in repr(vm_cfg)

    ftp_cfg = FtpRuntimeConfig(
        enabled=True,
        login="rtu_user",
        password="super-secret-ftp-password",
        upload_dir="/",
        allowed_networks=(),
        passive_host="",
    )
    assert "super-secret-ftp-password" not in repr(ftp_cfg)

    itoo_cfg = ItooLabsConfig(
        base_url="https://pbx.example.com/sys/boss/v1",
        login="sysop",
        password="super-secret-itoolabs-password",
    )
    assert "super-secret-itoolabs-password" not in repr(itoo_cfg)

    # 3. SSRF hardening: credentials in RTU URL + CGNAT/NAT64/site-local blocked
    with pytest.raises(RtuConfigError):
        normalize_rtu_wsdl_url("https://user:pass@rtu.example.com:8445")
    for blocked_ip in ("100.64.0.1", "[64:ff9b::1]", "[fec0::1]"):
        with pytest.raises(RtuConfigError):
            normalize_rtu_wsdl_url(f"https://{blocked_ip}:8445")
        with pytest.raises(ItooLabsConfigError):
            normalize_itoolabs_base_url(f"https://{blocked_ip}")
        with pytest.raises(VoipmonitorConfigError):
            normalize_voipmonitor_base_url(f"https://{blocked_ip}")


def test_mintsifry_range_index_and_marking_resolver_unit() -> None:
    from blocks.rtu_cdr.marking_enrichment import (
        EXTERNAL_NETWORK_LABEL,
        MISSING_MINTSIFRY_LABEL,
        MintsifryRangeIndex,
        resolve_call_marking_fields,
    )

    idx = MintsifryRangeIndex.from_rows(
        [
            {
                "id": 1,
                "code": "900",
                "full_from": 9000000000,
                "full_to": 9009999999,
                "operator": "ООО Широкий Диапазон",
                "inn": "0100000001",
            },
            {
                "id": 2,
                "code": "900",
                "full_from": 9001000000,
                "full_to": 9001009999,
                "operator": "ПАО Узкий Диапазон",
                "inn": "0100000002",
            },
        ]
    )
    # Narrower nested range wins over broader enclosing range
    assert idx.lookup("9001005555") == ("ПАО Узкий Диапазон", "0100000002")
    assert idx.lookup("9002000000") == ("ООО Широкий Диапазон", "0100000001")
    assert idx.lookup("9010000000") is None

    # Exhaustive sweep-line verification against brute-force SQL oracle (overlapping, nested,
    # touching same/different ops, equal-span id tie-break, single-number range, gaps)
    complex_rows = [
        {"id": 10, "code": "910", "full_from": 9100000000, "full_to": 9100000050, "operator": "OpWide", "inn": "1000000001"},
        {"id": 20, "code": "910", "full_from": 9100000010, "full_to": 9100000020, "operator": "OpA", "inn": "1000000002"},
        {"id": 15, "code": "910", "full_from": 9100000015, "full_to": 9100000025, "operator": "OpB", "inn": "1000000003"},
        {"id": 30, "code": "910", "full_from": 9100000018, "full_to": 9100000018, "operator": "OpSingle", "inn": "1000000004"},
        {"id": 40, "code": "910", "full_from": 9100000051, "full_to": 9100000060, "operator": "OpWide", "inn": "1000000001"},
        {"id": 50, "code": "910", "full_from": 9100000070, "full_to": 9100000075, "operator": "OpAfterGap", "inn": "1000000005"},
    ]
    complex_idx = MintsifryRangeIndex.from_rows(complex_rows)
    for num in range(9100000000 - 1, 9100000077):
        n10 = f"{num:010d}"
        candidates = [
            (r["full_to"] - r["full_from"], r["id"], r["operator"], r["inn"])
            for r in complex_rows
            if r["full_from"] <= num <= r["full_to"]
        ]
        expected = (min(candidates)[2], min(candidates)[3]) if candidates else None
        assert complex_idx.lookup(n10) == expected, f"Mismatch at {n10}"

    net_by_inn = {"0100000002": "МегаФон"}
    marking_by_phone = {
        "74950000001": {
            "mts": ("МТС-1", "МАВ-МТС"),
            "megafon": ("Мега-1", "МАВ-Мега"),
            "beeline": ("Билайн-1", "МАВ-Билайн"),
            "t2": ("Т2-1", "МАВ-Т2"),
        }
    }

    # Eligible + matched Mintsifry + matched OPRS + matched Marking (case-insensitive МегаФон)
    assert resolve_call_marking_fields(
        category="Исходящий",
        call_type="Мобильный",
        call_status="Успешный",
        a_number="74950000001",
        b_number="79001005555",
        mintsifry_has_rows=True,
        mintsifry_lookup=idx.lookup,
        network_by_inn=net_by_inn,
        marking_by_phone=marking_by_phone,
    ) == ("ПАО Узкий Диапазон", "МегаФон", "Мега-1", "МАВ-Мега")

    # 8XXXXXXXXXX <-> 7XXXXXXXXXX equivalence on a_number matches block_variables.marking
    assert resolve_call_marking_fields(
        category="Исходящий",
        call_type="Мобильный",
        call_status="Успешный",
        a_number="84950000001",
        b_number="79001005555",
        mintsifry_has_rows=True,
        mintsifry_lookup=idx.lookup,
        network_by_inn=net_by_inn,
        marking_by_phone=marking_by_phone,
    ) == ("ПАО Узкий Диапазон", "МегаФон", "Мега-1", "МАВ-Мега")

    # Operator found in Mintsifry but INN absent in oprs_networks -> "Внешние сети" (no marking/MAV)
    assert resolve_call_marking_fields(
        category="Исходящий",
        call_type="Мобильный",
        call_status="Успешный",
        a_number="74950000001",
        b_number="79002000000",
        mintsifry_has_rows=True,
        mintsifry_lookup=idx.lookup,
        network_by_inn=net_by_inn,
        marking_by_phone=marking_by_phone,
    ) == ("ООО Широкий Диапазон", EXTERNAL_NETWORK_LABEL, None, None)

    # Missing in non-empty Mintsifry -> MISSING_MINTSIFRY_LABEL
    assert resolve_call_marking_fields(
        category="Исходящий",
        call_type="Мобильный",
        call_status="Неуспешный",
        a_number="74950000001",
        b_number="79010000000",
        mintsifry_has_rows=True,
        mintsifry_lookup=idx.lookup,
        network_by_inn=net_by_inn,
        marking_by_phone=marking_by_phone,
    ) == (MISSING_MINTSIFRY_LABEL, None, None, None)

    # Empty Mintsifry directory -> stays None (never falsely writes MISSING_MINTSIFRY_LABEL)
    assert resolve_call_marking_fields(
        category="Исходящий",
        call_type="Мобильный",
        call_status="Успешный",
        a_number="74950000001",
        b_number="79010000000",
        mintsifry_has_rows=False,
        mintsifry_lookup=idx.lookup,
        network_by_inn=net_by_inn,
        marking_by_phone=marking_by_phone,
    ) == (None, None, None, None)

    # Non-eligible (Паркинг / Входящий / Городской) -> always 4x None
    assert resolve_call_marking_fields(
        category="Исходящий",
        call_type="Мобильный",
        call_status="Паркинг",
        a_number="74950000001",
        b_number="79001005555",
        mintsifry_has_rows=True,
        mintsifry_lookup=idx.lookup,
        network_by_inn=net_by_inn,
        marking_by_phone=marking_by_phone,
    ) == (None, None, None, None)


@pytest.mark.asyncio
async def test_rtu_cdr_marking_section_e2e_enrichment_filtering_recalc_and_xlsx(
    rtu_cdr_client,
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock

    import openpyxl

    from blocks.rtu_cdr.calltrace_service import invalidate_voipmonitor_url_cache
    from blocks.rtu_cdr.details_service import (
        RTU_CDR_MARKING_BLOCK_ID,
        handle_recalculate_marking_action,
        recalculate_cdr_marking,
    )
    from blocks.rtu_cdr.marking_enrichment import EXTERNAL_NETWORK_LABEL, MISSING_MINTSIFRY_LABEL

    client, app = rtu_cdr_client
    pool = app.state.db.require_pool()
    spool_dir = tmp_path / "marking_spool"

    curr_ym = current_utc_month_key()
    curr_year, curr_month = (int(p) for p in curr_ym.split("-"))
    prev_year, prev_month = (curr_year - 1, 12) if curr_month == 1 else (curr_year, curr_month - 1)
    prev_ym = f"{prev_year:04d}-{prev_month:02d}"

    # 1. Verify metadata: exact 18 columns, row highlights priority, and dynamic VoIPmonitor links
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO core.block_group_settings (group_id, setting_key, value, is_secret)
            VALUES ($1, 'voipmonitor_url', 'https://voipmon.example.com', FALSE)
            ON CONFLICT (group_id, setting_key) DO UPDATE SET value = EXCLUDED.value
            """,
            RTU_CDR_GROUP_ID,
        )
    meta = (await client.get("/api/blocks/rtu_cdr_marking/meta")).json()
    assert meta["title"] == "Маркировка"
    assert meta["export_xlsx_enabled"] is True
    assert [c["label"] for c in meta["columns"]] == [
        "Дата",
        "Время",
        "Статус",
        "А-номер",
        "Сторона А",
        "Б-номер",
        "Переадресация",
        "Сеть",
        "Оператор связи",
        "Маркировка",
        "МАВ",
        "Секунды",
        "Инициирующее устройство",
        "Терминирующее устройство",
        "Объект набора",
        "Код завершения",
        "Calltrace In",
        "Calltrace Out",
    ]
    assert meta["row_highlights"] == [
        {"column": "b_operator", "equals": MISSING_MINTSIFRY_LABEL, "tone": "critical"},
        {"column": "oprs_network", "equals": "Билайн", "tone": "warning", "case_insensitive": True},
        {"column": "oprs_network", "equals": "МТС", "tone": "danger", "case_insensitive": True},
        {"column": "oprs_network", "equals": "Мегафон", "tone": "success", "case_insensitive": True},
        {"column": "oprs_network", "equals": "Т2", "tone": "neutral", "case_insensitive": True},
        {"column": "oprs_network", "equals": "T2", "tone": "neutral", "case_insensitive": True},
    ]
    cols_by_key = {c["key"]: c for c in meta["columns"]}
    assert cols_by_key["calltrace_in"]["link_template"] == "https://voipmon.example.com/admin.php?cdrId={value}"
    assert cols_by_key["calltrace_out"]["link_template"] == "https://voipmon.example.com/admin.php?cdrId={value}"
    recalc_action = next(a for a in meta["actions"] if a["id"] == "recalculate")
    assert recalc_action["confirm"]

    # Verify 012_optimize_cdr_marking_indexes.sql cleaned up redundant/high-overhead indexes
    async with pool.acquire() as conn:
        marking_indexes = {
            str(r["indexname"])
            for r in await conn.fetch(
                """
                SELECT c.relname AS indexname
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'block_rtu_cdr'
                  AND c.relkind IN ('i', 'I')
                  AND c.relname LIKE 'idx_rtu_cdr_details_marking_%'
                """
            )
        }
    assert "idx_rtu_cdr_details_marking_oprs_network" not in marking_indexes
    assert "idx_rtu_cdr_details_marking_b_operator_trgm" not in marking_indexes
    assert {
        "idx_rtu_cdr_details_marking_date_id",
        "idx_rtu_cdr_details_marking_b_operator",
        "idx_rtu_cdr_details_marking_value",
        "idx_rtu_cdr_details_marking_mav_value",
    }.issubset(marking_indexes)

    # 2. Seed RTU equipment, Mintsifry numbering ranges, OPRS networks, and Marking rows
    saved_nr: list[Any] = []
    saved_oprs: list[Any] = []
    saved_marking: list[Any] = []
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM core.block_group_settings WHERE group_id = $1 AND setting_key LIKE 'voipmonitor_%'", RTU_CDR_GROUP_ID)
        invalidate_voipmonitor_url_cache(pool)
        await conn.execute("DELETE FROM block_rtu_cdr.cdr_details")
        await conn.execute("DELETE FROM block_rtu_cdr.raw_cdrs")
        await conn.execute("DELETE FROM block_rtu_cdr.ingested_files")
        await conn.execute("DELETE FROM block_rtu_cdr.monthly_stats")

        saved_nr = await conn.fetch(
            "SELECT code, range_from, range_to, capacity, operator, gar_territory, inn, full_from, full_to, source_file FROM block_directories.numbering_resource"
        )
        saved_oprs = await conn.fetch("SELECT network, inn, operator FROM block_variables.oprs_networks")
        saved_marking = await conn.fetch("SELECT * FROM block_variables.marking")

        await conn.execute("DELETE FROM block_directories.numbering_resource")
        await conn.execute("DELETE FROM block_variables.oprs_networks")
        await conn.execute("DELETE FROM block_variables.marking")
        await conn.execute(
            """
            INSERT INTO block_rtu.equipment (
                id, enabled, name, description, equipment_type_code, endpoint_number
            )
            VALUES (990001, TRUE, 'TestPBX_74950000777', 'Клиент Тест Маркировка', 6, '74950000777')
            ON CONFLICT (id) DO UPDATE SET
                name = EXCLUDED.name,
                endpoint_number = EXCLUDED.endpoint_number,
                description = EXCLUDED.description,
                enabled = TRUE
            """
        )
        await conn.executemany(
            """
            INSERT INTO block_directories.numbering_resource (
                code, range_from, range_to, capacity, operator, gar_territory, inn, full_from, full_to, source_file
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, 'DEF-9xx.csv')
            """,
            [
                ("900", "1000000", "1009999", 10000, "ПАО МТС Тест", "РФ", "0100000001", 9001000000, 9001009999),
                ("900", "2000000", "2009999", 10000, "ПАО Билайн Тест", "РФ", "0100000002", 9002000000, 9002009999),
                ("900", "3000000", "3009999", 10000, "ПАО Мегафон Тест", "РФ", "0100000003", 9003000000, 9003009999),
                ("900", "4000000", "4009999", 10000, "ООО Т2 Тест", "РФ", "0100000004", 9004000000, 9004009999),
                ("900", "5000000", "5009999", 10000, "ООО Прочий Оператор", "РФ", "0100000099", 9005000000, 9005009999),
            ],
        )
        await conn.executemany(
            "INSERT INTO block_variables.oprs_networks (network, inn, operator) VALUES ($1, $2, $3)",
            [
                ("МТС", "0100000001", "ПАО МТС Тест"),
                ("Билайн", "0100000002", "ПАО Билайн Тест"),
                ("МегаФон", "0100000003", "ПАО Мегафон Тест"),
                ("T2", "0100000004", "ООО Т2 Тест"),
            ],
        )
        await conn.execute(
            """
            INSERT INTO block_variables.marking (
                phone_number, equipment_id, enabled, client,
                marking_mts, marking_megafon, marking_beeline, marking_t2,
                mav_mts, mav_megafon, mav_beeline, mav_t2
            )
            VALUES (
                '74950000777', 990001, TRUE, 'Клиент Тест Маркировка',
                'МТС-Марк', 'Мега-Марк', 'Билайн-Марк', 'Т2-Марк',
                'МТС-МАВ', 'Мега-МАВ', 'Билайн-МАВ', 'Т2-МАВ'
            )
            """
        )

    try:
        # 3. Ingest current-month and previous-month CDRs mixing eligible and excluded calls
        hdr = (
            "cdr_id;cdr_date;bill_ani;bill_dnis;out_orig_dnis;elapsed_time;"
            "src_name;dst_name;dp_name;disconnect_code;disconnect_code_string;disconnect_code_success;last_cdr"
        )
        csv_lines = [
            hdr,
            # Eligible current month (6 rows):
            f"mk_mts;{curr_ym}-10 10:00:01;74950000777;79001000001;;45000;src1;dst1;dp_out;16;Normal;true;true",
            f"mk_bee;{curr_ym}-10 10:00:02;74950000777;79002000002;74950000888;0;src1;dst1;dp_out;17;Busy;false;true",
            f"mk_meg;{curr_ym}-10 10:00:03;74950000777;79003000003;;12000;src1;dst1;dp_out;16;Normal;true;true",
            f"mk_t2;{curr_ym}-10 10:00:04;74950000777;79004000004;;8000;src1;dst1;dp_out;16;Normal;true;true",
            f"mk_oth;{curr_ym}-10 10:00:05;74950000777;79005000005;;5000;src1;dst1;dp_out;16;Normal;true;true",
            f"mk_miss;{curr_ym}-10 10:00:06;74950000777;79009999999;;9000;src1;dst1;dp_out;16;Normal;true;true",
            # Excluded current month (3 rows: Parking, Incoming mobile, Outgoing city):
            f"ex_park;{curr_ym}-10 10:00:07;74950000777;79001000001;;10000;src1;dst1;Service_Parking;16;Normal;true;true",
            f"ex_inc;{curr_ym}-10 10:00:08;79001000001;74950000777;;10000;src1;dst1;dp_in;16;Normal;true;true",
            f"ex_city;{curr_ym}-10 10:00:09;74950000777;74951234567;;10000;src1;dst1;dp_out;16;Normal;true;true",
            # Eligible previous month (1 row, to verify historical snapshot preservation):
            f"mk_prev;{prev_ym}-15 09:00:00;74950000777;79001000001;;20000;src1;dst1;dp_out;16;Normal;true;true",
        ]
        tmp_csv = tmp_path / "marking_mix.csv"
        tmp_csv.write_bytes(("\n".join(csv_lines) + "\n").encode("utf-8"))
        sha, size = compute_file_sha256(tmp_csv)
        archived = archive_incoming_file(tmp_csv, spool_dir, "marking_mix.csv")
        await register_received_file(
            pool,
            filename="marking_mix.csv",
            spool_path=str(archived),
            remote_ip="127.0.0.1",
            size_bytes=size,
            sha256=sha,
        )
        ctx = CollectorContext(
            block_id="rtu_cdr_raw",
            schema_name="block_rtu_cdr",
            pool=pool,
            notify_updated=AsyncMock(return_value=1),
        )
        await collect_pending_rtu_cdr_files(ctx, spool_dir=spool_dir)

        # 4. Verify current-month marking view returns strictly the 6 eligible rows with exact enrichment
        res = await client.post(
            "/api/blocks/rtu_cdr_marking/rows",
            json={"custom_filters": {"month": curr_ym}, "limit": 50},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["table_total"] == 6
        assert body["filtered_total"] == 6
        by_b = {r["b_number"]: r for r in body["rows"]}

        assert by_b["79001000001"]["call_status"] == "Успешный"
        assert by_b["79001000001"]["oprs_network"] == "МТС"
        assert by_b["79001000001"]["b_operator"] == "ПАО МТС Тест"
        assert by_b["79001000001"]["marking_value"] == "МТС-Марк"
        assert by_b["79001000001"]["mav_value"] == "МТС-МАВ"

        assert by_b["79002000002"]["call_status"] == "Неуспешный"
        assert by_b["79002000002"]["oprs_network"] == "Билайн"
        assert by_b["79002000002"]["marking_value"] == "Билайн-Марк"
        assert by_b["79002000002"]["mav_value"] == "Билайн-МАВ"
        assert by_b["79002000002"]["redirect_number"] == "74950000888"

        assert by_b["79003000003"]["oprs_network"] == "МегаФон"
        assert by_b["79003000003"]["marking_value"] == "Мега-Марк"
        assert by_b["79003000003"]["mav_value"] == "Мега-МАВ"

        assert by_b["79004000004"]["oprs_network"] == "T2"
        assert by_b["79004000004"]["marking_value"] == "Т2-Марк"
        assert by_b["79004000004"]["mav_value"] == "Т2-МАВ"

        # Operator in Mintsifry but INN absent from OPRS Networks -> operator shown, network="Внешние сети", marking/mav NULL
        assert by_b["79005000005"]["b_operator"] == "ООО Прочий Оператор"
        assert by_b["79005000005"]["oprs_network"] == EXTERNAL_NETWORK_LABEL
        assert by_b["79005000005"]["marking_value"] is None
        assert by_b["79005000005"]["mav_value"] is None

        # Mobile B-number missing from Mintsifry -> MISSING_MINTSIFRY_LABEL (triggers critical red row)
        assert by_b["79009999999"]["b_operator"] == MISSING_MINTSIFRY_LABEL
        assert by_b["79009999999"]["oprs_network"] is None
        assert by_b["79009999999"]["marking_value"] is None
        assert by_b["79009999999"]["mav_value"] is None

        # 5. Historical preservation (Variant A): update marking & recalculate ONLY current month
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE block_variables.marking
                SET marking_mts = 'МТС-Новая', mav_mts = 'МАВ-Новая'
                WHERE phone_number = '74950000777'
                """
            )
        recalc_stats = await recalculate_cdr_marking(pool, month_key=curr_ym)
        assert recalc_stats["updated"] == 1

        curr_after = (
            await client.post(
                "/api/blocks/rtu_cdr_marking/rows",
                json={"custom_filters": {"month": curr_ym}, "filters": {"b_number": {"values": ["79001000001"]}}},
            )
        ).json()["rows"]
        assert curr_after[0]["marking_value"] == "МТС-Новая"
        assert curr_after[0]["mav_value"] == "МАВ-Новая"

        prev_after = (
            await client.post(
                "/api/blocks/rtu_cdr_marking/rows",
                json={"custom_filters": {"month": prev_ym}},
            )
        ).json()
        assert prev_after["table_total"] == 1
        assert prev_after["rows"][0]["marking_value"] == "МТС-Марк"
        assert prev_after["rows"][0]["mav_value"] == "МТС-МАВ"

        # 5b. Manual recalculate action for curr_ym reports month-scoped `updated` (6) vs all-months `total` (7)
        action_ctx = CollectorContext(
            block_id=RTU_CDR_MARKING_BLOCK_ID,
            schema_name="block_rtu_cdr",
            pool=pool,
            notify_updated=AsyncMock(return_value=2),
        )
        full_recalc_res = await handle_recalculate_marking_action(
            {"month": curr_ym, "marking_only": False, "skip_calltrace": True},
            action_ctx,
        )
        assert full_recalc_res["updated"] == 6
        assert full_recalc_res["total"] == 7

        # 6. XLSX export works cleanly with all 18 headers
        xlsx_res = await client.post(
            "/api/blocks/rtu_cdr_marking/export/xlsx",
            json={"custom_filters": {"month": curr_ym}},
        )
        assert xlsx_res.status_code == 200
        wb = openpyxl.load_workbook(io.BytesIO(xlsx_res.content))
        ws = wb.active
        assert ws is not None
        assert ws.max_column == 18
        assert ws.max_row == 7  # 1 header + 6 rows
    finally:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM block_rtu.equipment WHERE id = 990001")
            await conn.execute("DELETE FROM block_directories.numbering_resource")
            if saved_nr:
                await conn.copy_records_to_table(
                    "numbering_resource",
                    schema_name="block_directories",
                    records=[tuple(r) for r in saved_nr],
                    columns=(
                        "code",
                        "range_from",
                        "range_to",
                        "capacity",
                        "operator",
                        "gar_territory",
                        "inn",
                        "full_from",
                        "full_to",
                        "source_file",
                    ),
                )
            await conn.execute("DELETE FROM block_variables.oprs_networks")
            if saved_oprs:
                await conn.copy_records_to_table(
                    "oprs_networks",
                    schema_name="block_variables",
                    records=[tuple(r) for r in saved_oprs],
                    columns=("network", "inn", "operator"),
                )
            await conn.execute("DELETE FROM block_variables.marking")
            if saved_marking:
                cols = list(saved_marking[0].keys())
                await conn.copy_records_to_table(
                    "marking",
                    schema_name="block_variables",
                    records=[tuple(r[c] for c in cols) for r in saved_marking],
                    columns=cols,
                )


@pytest.mark.asyncio
async def test_rtu_cdr_marking_hardening_dedup_backfill_calltrace_and_actions(
    rtu_cdr_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from app.db import enqueue_worker_command_with_pool
    from blocks.rtu_cdr.calltrace_service import collect_rtu_cdr_calltraces
    from blocks.rtu_cdr.details_service import (
        RTU_CDR_MARKING_BLOCK_ID,
        _MARKING_BACKFILL_VERSION,
        _TARIFFS_BACKFILL_SCOPE,
        _ensure_marking_fields_backfill_once,
        enqueue_rtu_cdr_marking_current_month_recalc,
        handle_recalculate_marking_action,
        recalculate_cdr_marking,
        startup_sync_rtu_cdr_marking,
    )
    from blocks.rtu_cdr.marking_enrichment import (
        build_mintsifry_lookup_for_n10s,
        fetch_marking_enrichment_context,
    )

    client, app = rtu_cdr_client
    pool = app.state.db.require_pool()
    spool_dir = tmp_path / "marking_harden_spool"
    curr_ym = current_utc_month_key()

    # 1. Verify pending-only deduplication (`deduplicate_running=False`) vs default (`deduplicate_running=True`)
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM core.sync_commands WHERE block_id = $1", RTU_CDR_MARKING_BLOCK_ID)
    cmd1, dedup1 = await enqueue_worker_command_with_pool(
        pool,
        RTU_CDR_MARKING_BLOCK_ID,
        "recalculate",
        {"month": curr_ym, "marking_only": True},
        deduplicate=True,
        deduplicate_running=False,
    )
    assert dedup1 is False
    # Simulate worker picking up cmd1 into 'running'
    async with pool.acquire() as conn:
        await conn.execute("UPDATE core.sync_commands SET status = 'running' WHERE id = $1", cmd1)

    # Default deduplicate_running=True deduplicates against running
    cmd_same, dedup_running = await enqueue_worker_command_with_pool(
        pool,
        RTU_CDR_MARKING_BLOCK_ID,
        "recalculate",
        {"month": curr_ym, "marking_only": True},
        deduplicate=True,
        deduplicate_running=True,
    )
    assert dedup_running is True
    assert cmd_same == cmd1

    # Enqueueing a new data-change marking recalc while cmd1 is 'running' MUST queue a follow-up 'pending'
    cmd2 = await enqueue_rtu_cdr_marking_current_month_recalc(pool, reason="test follow-up")
    assert cmd2 is not None and cmd2 != cmd1
    # A second rapid data-change coalesces into the existing 'pending' cmd2
    cmd3 = await enqueue_rtu_cdr_marking_current_month_recalc(pool, reason="test coalesce")
    assert cmd3 == cmd2
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM core.sync_commands WHERE block_id = $1", RTU_CDR_MARKING_BLOCK_ID)

    # 2. Seed controlled tables (saving & restoring original state)
    saved_nr: list[Any] = []
    saved_oprs: list[Any] = []
    saved_marking: list[Any] = []
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM block_rtu_cdr.cdr_details")
        await conn.execute("DELETE FROM block_rtu_cdr.raw_cdrs")
        await conn.execute("DELETE FROM block_rtu_cdr.ingested_files")
        await conn.execute("DELETE FROM block_rtu_cdr.monthly_stats")
        await conn.execute(
            "DELETE FROM core.schema_migrations WHERE scope = $1 AND version = $2",
            _TARIFFS_BACKFILL_SCOPE,
            _MARKING_BACKFILL_VERSION,
        )
        saved_nr = await conn.fetch(
            "SELECT code, range_from, range_to, capacity, operator, gar_territory, inn, full_from, full_to, source_file FROM block_directories.numbering_resource"
        )
        saved_oprs = await conn.fetch("SELECT network, inn, operator FROM block_variables.oprs_networks")
        saved_marking = await conn.fetch("SELECT * FROM block_variables.marking")

        await conn.execute("DELETE FROM block_directories.numbering_resource")
        await conn.execute("DELETE FROM block_variables.oprs_networks")
        await conn.execute("DELETE FROM block_variables.marking")
        await conn.execute(
            """
            INSERT INTO block_rtu.equipment (
                id, enabled, name, description, equipment_type_code, endpoint_number
            )
            VALUES (990002, TRUE, 'TestPBX_74950000888', 'Клиент Тест Харденинг', 6, '74950000888')
            ON CONFLICT (id) DO UPDATE SET
                name = EXCLUDED.name,
                endpoint_number = EXCLUDED.endpoint_number,
                description = EXCLUDED.description,
                enabled = TRUE
            """
        )

    try:
        # Ingest 3 eligible mobile CDR rows while Mintsifry is EMPTY
        hdr = (
            "cdr_id;cdr_date;bill_ani;bill_dnis;elapsed_time;"
            "src_name;dst_name;dp_name;disconnect_code;disconnect_code_string;disconnect_code_success;last_cdr"
        )
        csv_lines = [
            hdr,
            f"hk_1;{curr_ym}-11 10:00:01;74950000888;79101000001;10000;s1;d1;dp1;16;Normal;true;true",
            f"hk_2;{curr_ym}-11 10:00:02;74950000888;79101000002;10000;s1;d1;dp1;16;Normal;true;true",
            f"hk_3;{curr_ym}-11 10:00:03;74950000888;79101000003;10000;s1;d1;dp1;16;Normal;true;true",
        ]
        tmp_csv = tmp_path / "marking_harden.csv"
        tmp_csv.write_bytes(("\n".join(csv_lines) + "\n").encode("utf-8"))
        sha, size = compute_file_sha256(tmp_csv)
        archived = archive_incoming_file(tmp_csv, spool_dir, "marking_harden.csv")
        await register_received_file(
            pool,
            filename="marking_harden.csv",
            spool_path=str(archived),
            remote_ip="127.0.0.1",
            size_bytes=size,
            sha256=sha,
        )
        ingest_ctx = CollectorContext(
            block_id="rtu_cdr_raw",
            schema_name="block_rtu_cdr",
            pool=pool,
            notify_updated=AsyncMock(return_value=1),
        )
        await collect_pending_rtu_cdr_files(ingest_ctx, spool_dir=spool_dir)

        # 3. _ensure_marking_fields_backfill_once MUST NOT mark done while numbering_resource is empty
        await _ensure_marking_fields_backfill_once(pool)
        async with pool.acquire() as conn:
            marked = await conn.fetchval(
                "SELECT 1 FROM core.schema_migrations WHERE scope = $1 AND version = $2",
                _TARIFFS_BACKFILL_SCOPE,
                _MARKING_BACKFILL_VERSION,
            )
            assert marked is None

        # Populate numbering_resource + duplicate INN in oprs_networks (newer id must win!) + marking
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO block_directories.numbering_resource (
                    code, range_from, range_to, capacity, operator, gar_territory, inn, full_from, full_to, source_file
                )
                VALUES ('910', '1000000', '1009999', 10000, 'ПАО Оператор Тест', 'РФ', '0200000001', 9101000000, 9101009999, 'DEF-9xx.csv')
                """
            )
            await conn.executemany(
                "INSERT INTO block_variables.oprs_networks (network, inn, operator) VALUES ($1, $2, $3)",
                [
                    ("Билайн", "0200000001", "Старая запись"),
                    ("МТС", "0200000001", "Новая запись после append"),
                ],
            )
            await conn.execute(
                """
                INSERT INTO block_variables.marking (
                    phone_number, equipment_id, enabled, client, marking_mts, mav_mts, marking_beeline, mav_beeline
                )
                VALUES ('74950000888', 990002, TRUE, 'Клиент Тест Харденинг', 'МТС-Ок', 'МАВ-Ок', 'Бил-Стар', 'МАВ-Стар')
                """
            )
            # Reset block_state for rtu_cdr_marking to idle/0 to verify backfill initializes it
            await conn.execute(
                """
                UPDATE core.block_state
                SET data_version = 0, sync_status = 'idle', last_synced_at = NULL, row_count_estimate = 0
                WHERE block_id = $1
                """,
                RTU_CDR_MARKING_BLOCK_ID,
            )

        # Force tiny chunk size = 1 to verify multi-chunk DESC/ASC keyset pagination visits all 3 rows exactly
        monkeypatch.setattr("blocks.rtu_cdr.details_service._BACKFILL_CHUNK_SIZE", 1)
        await _ensure_marking_fields_backfill_once(pool)

        async with pool.acquire() as conn:
            marked_after = await conn.fetchval(
                "SELECT 1 FROM core.schema_migrations WHERE scope = $1 AND version = $2",
                _TARIFFS_BACKFILL_SCOPE,
                _MARKING_BACKFILL_VERSION,
            )
            assert marked_after == 1
            st = await conn.fetchrow(
                "SELECT data_version, sync_status, row_count_estimate FROM core.block_state WHERE block_id = $1",
                RTU_CDR_MARKING_BLOCK_ID,
            )
            assert st is not None
            assert int(st["data_version"]) >= 1
            assert st["sync_status"] == "ok"
            assert int(st["row_count_estimate"]) == 3

            enriched = await conn.fetch(
                "SELECT cdr_id, b_operator, oprs_network, marking_value, mav_value FROM block_rtu_cdr.cdr_marking_view ORDER BY cdr_id"
            )
            assert len(enriched) == 3
            for r in enriched:
                assert r["b_operator"] == "ПАО Оператор Тест"
                # Latest oprs_networks row (ORDER BY id DESC) wins on duplicate INN
                assert r["oprs_network"] == "МТС"
                assert r["marking_value"] == "МТС-Ок"
                assert r["mav_value"] == "МАВ-Ок"

        # 4. Guard: recalculate_cdr_marking AND recalculate_cdr_details with empty numbering_resource
        # MUST NOT wipe existing marking values on eligible rows (while still clearing non-eligible rows)
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM block_directories.numbering_resource")
        empty_stats = await recalculate_cdr_marking(pool, month_key=curr_ym)
        assert empty_stats["updated"] == 0
        # Also turn hk_3 into Service_Parking in raw_cdrs and run full recalculate_cdr_details with empty Mintsifry:
        # hk_1 & hk_2 must keep their existing marking values; hk_3 must lose them because it left the marking slice.
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE block_rtu_cdr.raw_cdrs SET dp_name = 'Service_Parking' WHERE cdr_id = 'hk_3'"
            )
        from blocks.rtu_cdr.details_service import recalculate_cdr_details

        await recalculate_cdr_details(pool, month_key=curr_ym)
        async with pool.acquire() as conn:
            still_set = await conn.fetchval(
                "SELECT COUNT(*) FROM block_rtu_cdr.cdr_marking_view WHERE marking_value = 'МТС-Ок'"
            )
            assert int(still_set) == 2
            hk3_row = await conn.fetchrow(
                "SELECT call_status, b_operator, oprs_network, marking_value, mav_value FROM block_rtu_cdr.cdr_details WHERE cdr_id = 'hk_3'"
            )
            assert hk3_row is not None
            assert hk3_row["call_status"] == "Паркинг"
            assert hk3_row["b_operator"] is None
            assert hk3_row["oprs_network"] is None
            assert hk3_row["marking_value"] is None
            assert hk3_row["mav_value"] is None

            # Restore hk_3 and numbering_resource for subsequent checks
            await conn.execute(
                "UPDATE block_rtu_cdr.raw_cdrs SET dp_name = 'dp1' WHERE cdr_id = 'hk_3'"
            )
            await conn.execute(
                """
                INSERT INTO block_directories.numbering_resource (
                    code, range_from, range_to, capacity, operator, gar_territory, inn, full_from, full_to, source_file
                )
                VALUES ('910', '1000000', '1009999', 10000, 'ПАО Оператор Тест', 'РФ', '0200000001', 9101000000, 9101009999, 'DEF-9xx.csv')
                """
            )
        await recalculate_cdr_details(pool, month_key=curr_ym)

        # 5. Bulk in-memory branch (>500 unique n10) + memoization works identically to SQL branch
        bulk_ctx = await fetch_marking_enrichment_context(pool)
        many_n10 = [f"910100{i:04d}" for i in range(520)]
        async with pool.acquire() as conn:
            bulk_lookup = await build_mintsifry_lookup_for_n10s(conn, many_n10, bulk_ctx)
        assert bulk_ctx.mintsifry_index is not None
        assert bulk_lookup("9101000001") == ("ПАО Оператор Тест", "0200000001")
        assert bulk_lookup("9101000519") == ("ПАО Оператор Тест", "0200000001")
        assert bulk_lookup("9990000000") is None

        # 6. startup_sync_rtu_cdr_marking guarantees data_version >= 1
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE core.block_state SET data_version = 0, sync_status = 'idle' WHERE block_id = $1",
                RTU_CDR_MARKING_BLOCK_ID,
            )
        synced_total = await startup_sync_rtu_cdr_marking(pool)
        assert synced_total == 3
        async with pool.acquire() as conn:
            ver_after_hook = await conn.fetchval(
                "SELECT data_version FROM core.block_state WHERE block_id = $1",
                RTU_CDR_MARKING_BLOCK_ID,
            )
            assert int(ver_after_hook) >= 1

        # 7. handle_recalculate_marking_action (marking_only=True & False)
        mock_notify = AsyncMock(return_value=2)
        marking_ctx_cb = CollectorContext(
            block_id=RTU_CDR_MARKING_BLOCK_ID,
            schema_name="block_rtu_cdr",
            pool=pool,
            notify_updated=mock_notify,
        )
        res_only = await handle_recalculate_marking_action(
            {"month": curr_ym, "marking_only": True},
            marking_ctx_cb,
        )
        assert res_only["total"] == 3
        assert mock_notify.await_count == 1

        res_full = await handle_recalculate_marking_action(
            {"month": curr_ym, "marking_only": False, "skip_calltrace": True},
            marking_ctx_cb,
        )
        assert res_full["total"] == 3
        assert res_full["details_updated"] == 3
        assert mock_notify.await_count == 2

        # 8. collect_rtu_cdr_calltraces notifies rtu_cdr_marking when Calltrace rows are updated
        async with pool.acquire() as conn:
            ver_before_ct = int(
                await conn.fetchval(
                    "SELECT data_version FROM core.block_state WHERE block_id = $1",
                    RTU_CDR_MARKING_BLOCK_ID,
                )
                or 0
            )
        monkeypatch.setattr(
            "blocks.rtu_cdr.calltrace_service.enrich_missing_calltraces",
            AsyncMock(return_value={"checked": 3, "updated_rows": 2, "matched_in": 2, "matched_out": 0, "windows": 1}),
        )
        ct_ctx = CollectorContext(
            block_id="rtu_cdr_details",
            schema_name="block_rtu_cdr",
            pool=pool,
            notify_updated=AsyncMock(return_value=1),
        )
        await collect_rtu_cdr_calltraces(ct_ctx)
        assert ct_ctx.data_changed is True
        async with pool.acquire() as conn:
            ver_after_ct = int(
                await conn.fetchval(
                    "SELECT data_version FROM core.block_state WHERE block_id = $1",
                    RTU_CDR_MARKING_BLOCK_ID,
                )
                or 0
            )
            assert ver_after_ct == ver_before_ct + 1
    finally:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM block_rtu.equipment WHERE id = 990002")
            await conn.execute("DELETE FROM block_directories.numbering_resource")
            if saved_nr:
                await conn.copy_records_to_table(
                    "numbering_resource",
                    schema_name="block_directories",
                    records=[tuple(r) for r in saved_nr],
                    columns=(
                        "code",
                        "range_from",
                        "range_to",
                        "capacity",
                        "operator",
                        "gar_territory",
                        "inn",
                        "full_from",
                        "full_to",
                        "source_file",
                    ),
                )
            await conn.execute("DELETE FROM block_variables.oprs_networks")
            if saved_oprs:
                await conn.copy_records_to_table(
                    "oprs_networks",
                    schema_name="block_variables",
                    records=[tuple(r) for r in saved_oprs],
                    columns=("network", "inn", "operator"),
                )
            await conn.execute("DELETE FROM block_variables.marking")
            if saved_marking:
                cols = list(saved_marking[0].keys())
                await conn.copy_records_to_table(
                    "marking",
                    schema_name="block_variables",
                    records=[tuple(r[c] for c in cols) for r in saved_marking],
                    columns=cols,
                )
