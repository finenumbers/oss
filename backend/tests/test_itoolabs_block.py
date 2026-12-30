from __future__ import annotations

import base64
import io
import json
from datetime import datetime, timezone
from typing import Any

import httpx
import openpyxl
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.core.block_contract import CollectorContext
from app.main import create_app
from blocks.itoolabs.client import (
    ITOOLABS_GROUP_ID,
    ItooLabsApiError,
    ItooLabsBossClient,
    ItooLabsConfig,
    ItooLabsConfigError,
    ItooLabsReadOnlyViolation,
    assert_read_only_http_method,
    check_itoolabs_connection,
    normalize_itoolabs_base_url,
    parse_itoolabs_config,
)
from blocks.itoolabs.domains_collector import (
    STATUS_ACTIVE,
    STATUS_DISABLED,
    STATUS_FROZEN,
    collect_itoolabs_domains,
    resolve_named_values,
    transform_domain_record,
)
from blocks.itoolabs.numbers_collector import (
    BLOCKED_ALL,
    BLOCKED_NO,
    BLOCKED_YES,
    MISSING_IN_RTU_LABEL,
    NUMBER_STATUS_ACTIVE,
    NUMBER_STATUS_BLOCKED,
    NUMBER_STATUS_DISABLED,
    NUMBER_STATUS_FREE,
    NUMBER_STATUS_FULL_BLOCK,
    collect_itoolabs_numbers,
    normalize_blocked_status,
    transform_number_record,
)
from blocks.rtu.equipment_collector import load_rtu_equipment_into_db
from tests.conftest import bypass_auth_for_test


def _basic_auth_header(login: str, password: str) -> str:
    raw = f"{login}:{password}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def _make_mock_itoolabs_transport(
    *,
    expected_login: str = "sysop",
    expected_password: str = "top-secret",
) -> tuple[httpx.MockTransport, list[tuple[str, str]]]:
    """Mock iTooLabs OPERATOR's REST API (`/sys/boss/v1/*`) matching the official specification."""
    expected_auth = _basic_auth_header(expected_login, expected_password)
    seen_requests: list[tuple[str, str]] = []

    routes = [
        {"id": "00000000-0000-0000-0000-000000000001", "name": "default_route"},
        {"id": "route-2", "name": "vip_route"},
    ]
    dialplans = [
        {"id": "00000000-0000-0000-0000-000000000002", "name": "default_dialplan"},
    ]
    gateways = [
        {"id": "00000000-0000-0000-0000-000000000003", "name": "default_gw"},
    ]

    domains_data: dict[str, dict[str, Any]] = {
        "sysadmin.pbx.example.com": {
            "name": "sysadmin.pbx.example.com",
            "accessURL": "https://sysadmin.pbx.example.com",
            "billingType": "system",
            "frozen": False,
            "sysdomain": True,
            "client": "System Operator",
        },
        "alpha.pbx.example.com": {
            "name": "alpha.pbx.example.com",
            "accessURL": "https://alpha.pbx.example.com",
            "billingType": "commercial",
            "extDigits": 3,
            "maxLines": 20,
            "accountsLimit": 50,
            "accountsCount": 14,
            "frozen": False,
            "dialplan": "00000000-0000-0000-0000-000000000002",
            "route": "00000000-0000-0000-0000-000000000001",
            "services": ["autocaller", "record"],
            "allowedCallDirections": ["LOCAL", "RU"],
            "client": "ООО Альфа",
            "ownRegion": "MSK",
            "sysdomain": False,
            "countSIP": 18,
        },
        "beta.pbx.example.com": {
            "name": "beta.pbx.example.com",
            "accessURL": "https://beta.pbx.example.com",
            "billingType": "demo",
            "extDigits": 4,
            "maxLines": 5,
            "accountsLimit": 10,
            "accountsCount": 2,
            "frozen": True,
            "dialplan": "00000000-0000-0000-0000-000000000002",
            "route": ["00000000-0000-0000-0000-000000000001", "route-2"],
            "services": [],
            "allowedCallDirections": ["LOCAL"],
            "client": "ИП Бета",
            "ownRegion": "SPB",
            "sysdomain": False,
            "countSIP": 2,
        },
    }

    domain_stats: dict[str, dict[str, Any]] = {
        "alpha.pbx.example.com": {
            "name": "alpha.pbx.example.com",
            "billingType": "commercial",
            "created": 1700000000,
            "state": True,
            "disabled": 0,
            "accountsLimit": 50,
            "accountsCount": 14,
            "groupCount": 3,
            "telnumsCount": 2,
            "RSIPCount": 1,
            "SIPTransferCount": 0,
            "activeCRM": ["amocrm"],
            "services": ["autocaller", "record"],
            "recordExpirationDays": 90,
        },
        "beta.pbx.example.com": {
            "name": "beta.pbx.example.com",
            "billingType": "demo",
            "created": 1710000000,
            "state": True,
            "disabled": 0,
            "accountsLimit": 10,
            "accountsCount": 2,
            "groupCount": 1,
            "telnumsCount": 1,
            "activeCRM": [],
            "recordExpirationDays": 30,
        },
    }

    global_telnums: dict[str, dict[str, Any]] = {
        "74950000010": {
            "gateways": ["00000000-0000-0000-0000-000000000003"],
            "allocatedTo": "alpha.pbx.example.com",
            "isFmc": False,
        },
        "74950000099": {
            "gateways": ["GW_POOL"],
            "allocatedTo": None,
            "isFmc": False,
        },
        "78120000022": {
            "gateways": ["00000000-0000-0000-0000-000000000003"],
            "allocatedTo": "beta.pbx.example.com",
            "isFmc": True,
        },
        "74950000001": {
            "gateways": ["GW_SYS"],
            "allocatedTo": "sysadmin.pbx.example.com",
            "isFmc": False,
        },
    }

    domain_telnum_lists: dict[str, list[str]] = {
        "alpha.pbx.example.com": ["74950000010", "79000000010"],  # 79000000010 is external-operator (local=true)
        "beta.pbx.example.com": ["78120000022"],
    }

    domain_telnum_details: dict[tuple[str, str], dict[str, Any]] = {
        ("alpha.pbx.example.com", "74950000010"): {
            "tn": "74950000010",
            "mainPhone": True,
            "location": "Москва",
            "local": False,
            "crm": "amocrm",
            "responsible": "admin@alpha.pbx.example.com",
            "type": "scheduler",
            "disabled": False,
            "blocked": False,
            "work": {
                "type": "account",
                "target": "admin@alpha.pbx.example.com",
                "targetName": "Иванов Иван",
            },
            "other": {
                "type": "group",
                "target": "support",
                "targetName": "Поддержка",
            },
        },
        ("alpha.pbx.example.com", "79000000010"): {
            "tn": "79000000010",
            "mainPhone": False,
            "location": "Мобильные",
            "local": True,
            "crm": None,
            "responsible": "sales@alpha.pbx.example.com",
            "type": "account",
            "disabled": True,
            "blocked": False,
            "work": {"type": "account", "target": "sales@alpha.pbx.example.com"},
            "other": None,
        },
        ("beta.pbx.example.com", "78120000022"): {
            "tn": "78120000022",
            "mainPhone": True,
            "location": "Санкт-Петербург",
            "local": False,
            "crm": "bitrix24",
            "responsible": "dir@beta.pbx.example.com",
            "type": "group",
            "disabled": False,
            "blocked": "all",
            "work": {"type": "group", "target": "sales", "targetName": "Отдел продаж"},
            "other": None,
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((request.method, request.url.path))
        if request.headers.get("authorization") != expected_auth:
            return httpx.Response(401, json={"error": "Unauthorized"})

        path = request.url.path
        if path == "/sys/boss/v1/domains":
            return httpx.Response(200, json=list(domains_data.keys()))
        if path == "/sys/boss/v1/routes":
            return httpx.Response(200, json=routes)
        if path == "/sys/boss/v1/dialplans":
            return httpx.Response(200, json=dialplans)
        if path == "/sys/boss/v1/gateways":
            return httpx.Response(200, json=gateways)
        if path == "/sys/boss/v1/telnums":
            return httpx.Response(200, json=list(global_telnums.keys()))

        if path.startswith("/sys/boss/v1/telnums/"):
            num = path.removeprefix("/sys/boss/v1/telnums/")
            if num in global_telnums:
                return httpx.Response(200, json=global_telnums[num])
            return httpx.Response(404)

        if path.startswith("/sys/boss/v1/domains/"):
            rest = path.removeprefix("/sys/boss/v1/domains/")
            parts = rest.split("/")
            dom = parts[0]
            if len(parts) == 1:
                if dom in domains_data:
                    return httpx.Response(200, json=domains_data[dom])
                return httpx.Response(404)
            if len(parts) == 2 and parts[1] == "stat":
                if dom in domain_stats:
                    return httpx.Response(200, json=domain_stats[dom])
                return httpx.Response(404)
            if len(parts) == 2 and parts[1] == "telnums":
                if dom in domain_telnum_lists:
                    return httpx.Response(200, json=domain_telnum_lists[dom])
                return httpx.Response(200, json=[])
            if len(parts) == 3 and parts[1] == "telnums":
                num = parts[2]
                if (dom, num) in domain_telnum_details:
                    return httpx.Response(200, json=domain_telnum_details[(dom, num)])
                return httpx.Response(404)

        return httpx.Response(404)

    return httpx.MockTransport(handler), seen_requests


def test_itoolabs_url_normalization_ssrf_and_readonly_guards() -> None:
    assert normalize_itoolabs_base_url("https://pbx.example.com") == "https://pbx.example.com/sys/boss/v1"
    assert normalize_itoolabs_base_url("https://pbx.example.com/") == "https://pbx.example.com/sys/boss/v1"
    assert (
        normalize_itoolabs_base_url("https://pbx.example.com:8443/sys/boss/v1/")
        == "https://pbx.example.com:8443/sys/boss/v1"
    )
    assert normalize_itoolabs_base_url("pbx.example.com") == "https://pbx.example.com/sys/boss/v1"
    assert normalize_itoolabs_base_url("https://10.20.30.40") == "https://10.20.30.40/sys/boss/v1"

    for bad_url in (
        "",
        "https://user:pass@pbx.example.com",
        "https://localhost",
        "https://127.0.0.1",
        "https://169.254.169.254",
        "https://backend:8000",
        "ftp://pbx.example.com",
    ):
        with pytest.raises(ItooLabsConfigError):
            normalize_itoolabs_base_url(bad_url)

    assert assert_read_only_http_method("get") == "GET"
    assert assert_read_only_http_method("HEAD") == "HEAD"
    for forbidden in ("POST", "PUT", "DELETE", "PATCH"):
        with pytest.raises(ItooLabsReadOnlyViolation):
            assert_read_only_http_method(forbidden)


@pytest.mark.asyncio
async def test_itoolabs_client_readonly_and_connection_check() -> None:
    transport, seen = _make_mock_itoolabs_transport()

    # Connection check succeeds with valid credentials
    ok_res = await check_itoolabs_connection(
        {
            "itoolabs_api_url": "https://pbx.example.com",
            "itoolabs_api_login": "sysop",
            "itoolabs_api_password": "top-secret",
            "itoolabs_verify_ssl": "true",
        },
        transport=transport,
    )
    assert ok_res.ok is True
    assert ok_res.details["domains_count"] == 3
    assert seen[-1] == ("GET", "/sys/boss/v1/domains")

    # Connection check fails cleanly on 401
    bad_res = await check_itoolabs_connection(
        {
            "itoolabs_api_url": "https://pbx.example.com",
            "itoolabs_api_login": "sysop",
            "itoolabs_api_password": "wrong",
        },
        transport=transport,
    )
    assert bad_res.ok is False
    assert "401" in bad_res.message

    # Missing fields rejected gracefully
    empty_res = await check_itoolabs_connection({}, transport=transport)
    assert empty_res.ok is False
    assert "Хост" in empty_res.message

    # Client unconditionally blocks mutating HTTP methods before hitting transport
    cfg = parse_itoolabs_config(
        {
            "itoolabs_api_url": "https://pbx.example.com",
            "itoolabs_api_login": "sysop",
            "itoolabs_api_password": "top-secret",
        }
    )
    before_count = len(seen)
    async with ItooLabsBossClient(cfg, transport=transport) as client:
        with pytest.raises(ItooLabsReadOnlyViolation):
            await client.request_json("DELETE", "domains/alpha.pbx.example.com")
        with pytest.raises(ItooLabsReadOnlyViolation):
            await client.request_json("PUT", "domains/alpha.pbx.example.com/freeze")
        with pytest.raises(ItooLabsReadOnlyViolation):
            await client.request_json("POST", "domains/new.pbx.example.com")
    assert len(seen) == before_count


def test_itoolabs_pure_transform_helpers() -> None:
    # System domain excluded
    assert transform_domain_record("sys.pbx.example.com", {"sysdomain": True}, None) is None

    # Regular domain with stat + UUID resolution
    rec = transform_domain_record(
        "d1.pbx.example.com",
        {
            "name": "d1.pbx.example.com",
            "client": "Клиент 1",
            "frozen": False,
            "route": "r-1",
            "dialplan": "dp-1",
            "allowedCallDirections": ["LOCAL", "RU"],
            "services": ["autocaller"],
            "sysdomain": False,
        },
        {"state": False, "created": 1700000000, "disabled": 1705000000, "telnumsCount": 4},
        routes_map={"r-1": "Route One"},
        dialplans_map={"dp-1": "Dialplan One"},
    )
    assert rec is not None
    assert len(rec) == 12
    assert rec[0] == "d1.pbx.example.com"
    assert rec[2] == STATUS_DISABLED
    assert rec[3] == 4
    assert rec[8] == "Route One"
    assert rec[9] == "Dialplan One"
    assert rec[11] == datetime.fromtimestamp(1700000000, tz=timezone.utc)

    frozen_rec = transform_domain_record("d2.pbx.example.com", {"frozen": True, "sysdomain": False}, {"state": True})
    assert frozen_rec is not None and frozen_rec[2] == STATUS_FROZEN

    active_rec = transform_domain_record("d3.pbx.example.com", {"frozen": False, "sysdomain": False}, {"state": True})
    assert active_rec is not None and active_rec[2] == STATUS_ACTIVE

    assert resolve_named_values(["a", "b"], {"a": "Alpha"}) == "Alpha, b"
    assert normalize_blocked_status(False) == BLOCKED_NO
    assert normalize_blocked_status(True) == BLOCKED_YES
    assert normalize_blocked_status("all") == BLOCKED_ALL

    # Number statuses (10 DB columns: row_key + 9 visible columns)
    free_num = transform_number_record(
        telnum="74950000000",
        domain=None,
        client_name=None,
        global_info={"gateways": ["gw-1"], "isFmc": False},
        domain_info=None,
        gateways_map={"gw-1": "Main GW"},
    )
    assert len(free_num) == 10
    assert free_num[4] == NUMBER_STATUS_FREE
    assert free_num[5] == "Main GW"

    blocked_num = transform_number_record(
        telnum="74950000002",
        domain="d1.pbx.example.com",
        client_name="Клиент 1",
        global_info=None,
        domain_info={"blocked": "all", "disabled": False},
    )
    assert blocked_num[4] == NUMBER_STATUS_FULL_BLOCK

    partial_blocked = transform_number_record(
        telnum="74950000003",
        domain="d1.pbx.example.com",
        client_name="Клиент 1",
        global_info=None,
        domain_info={"blocked": True, "disabled": False},
    )
    assert partial_blocked[4] == NUMBER_STATUS_BLOCKED

    disabled_num = transform_number_record(
        telnum="74950000004",
        domain="d1.pbx.example.com",
        client_name="Клиент 1",
        global_info=None,
        domain_info={"blocked": False, "disabled": True},
    )
    assert disabled_num[4] == NUMBER_STATUS_DISABLED

    active_num = transform_number_record(
        telnum="74950000005",
        domain="d1.pbx.example.com",
        client_name="Клиент 1",
        global_info=None,
        domain_info={"blocked": False, "disabled": False},
    )
    assert active_num[4] == NUMBER_STATUS_ACTIVE


@pytest_asyncio.fixture
async def itoolabs_client():
    app = create_app(discover_blocks=True)
    bypass_auth_for_test(app)
    async with app.router.lifespan_context(app):
        pool = app.state.db.require_pool()
        async with pool.acquire() as conn:
            saved_settings = await conn.fetch(
                """
                SELECT setting_key, value, is_secret, updated_at
                FROM core.block_group_settings
                WHERE group_id = $1
                """,
                ITOOLABS_GROUP_ID,
            )
            saved_domains = await conn.fetch("SELECT * FROM block_itoolabs.domains ORDER BY name ASC")
            saved_numbers = await conn.fetch("SELECT * FROM block_itoolabs.numbers ORDER BY row_key ASC")
            saved_rtu_groups = await conn.fetch("SELECT * FROM block_rtu.incoming_groups")
            saved_rtu_equipment = await conn.fetch("SELECT * FROM block_rtu.equipment")
            saved_marking = await conn.fetch("SELECT * FROM block_variables.marking")
            saved_rtu_numbers = await conn.fetch("SELECT * FROM block_management.rtu_numbers")
            saved_rtu_descriptions = await conn.fetch("SELECT * FROM block_management.rtu_descriptions")

        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                yield client, app
        finally:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute(
                        "DELETE FROM core.block_group_settings WHERE group_id = $1",
                        ITOOLABS_GROUP_ID,
                    )
                    for row in saved_settings:
                        await conn.execute(
                            """
                            INSERT INTO core.block_group_settings (group_id, setting_key, value, is_secret, updated_at)
                            VALUES ($1, $2, $3, $4, $5)
                            """,
                            ITOOLABS_GROUP_ID,
                            row["setting_key"],
                            row["value"],
                            row["is_secret"],
                            row["updated_at"],
                        )

                    await conn.execute("DELETE FROM block_itoolabs.domains")
                    if saved_domains:
                        cols = list(saved_domains[0].keys())
                        await conn.copy_records_to_table(
                            "domains",
                            schema_name="block_itoolabs",
                            records=[tuple(r[c] for c in cols) for r in saved_domains],
                            columns=cols,
                        )

                    await conn.execute("DELETE FROM block_itoolabs.numbers")
                    if saved_numbers:
                        cols = list(saved_numbers[0].keys())
                        await conn.copy_records_to_table(
                            "numbers",
                            schema_name="block_itoolabs",
                            records=[tuple(r[c] for c in cols) for r in saved_numbers],
                            columns=cols,
                        )

                    await conn.execute("TRUNCATE TABLE block_rtu.incoming_groups, block_rtu.equipment")
                    if saved_rtu_groups:
                        cols = list(saved_rtu_groups[0].keys())
                        await conn.copy_records_to_table(
                            "incoming_groups",
                            schema_name="block_rtu",
                            records=[tuple(r[c] for c in cols) for r in saved_rtu_groups],
                            columns=cols,
                        )
                    if saved_rtu_equipment:
                        cols = list(saved_rtu_equipment[0].keys())
                        await conn.copy_records_to_table(
                            "equipment",
                            schema_name="block_rtu",
                            records=[tuple(r[c] for c in cols) for r in saved_rtu_equipment],
                            columns=cols,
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

                    await conn.execute("DELETE FROM block_management.rtu_numbers")
                    if saved_rtu_numbers:
                        cols = list(saved_rtu_numbers[0].keys())
                        await conn.copy_records_to_table(
                            "rtu_numbers",
                            schema_name="block_management",
                            records=[tuple(r[c] for c in cols) for r in saved_rtu_numbers],
                            columns=cols,
                        )

                    await conn.execute("DELETE FROM block_management.rtu_descriptions")
                    if saved_rtu_descriptions:
                        cols = list(saved_rtu_descriptions[0].keys())
                        await conn.copy_records_to_table(
                            "rtu_descriptions",
                            schema_name="block_management",
                            records=[tuple(r[c] for c in cols) for r in saved_rtu_descriptions],
                            columns=cols,
                        )


@pytest.mark.asyncio
async def test_itoolabs_discovery_settings_collectors_query_and_xlsx(itoolabs_client) -> None:
    client, app = itoolabs_client
    pool = app.state.db.require_pool()

    # 1. Verify catalog registration & sidebar position right after Трафик SMG
    catalog = (await client.get("/api/blocks")).json()
    group_ids = [g["id"] for g in catalog["groups"]]
    assert group_ids.index("smg_cdr") == group_ids.index("rtu_cdr") + 1
    assert group_ids.index("itoolabs") == group_ids.index("numbering") + 1
    itoolabs_blocks = [b for b in catalog["blocks"] if b["group_id"] == "itoolabs"]
    assert [b["id"] for b in itoolabs_blocks] == ["itoolabs_domains", "itoolabs_numbers"]
    assert [b["title"] for b in itoolabs_blocks] == ["Домены ВАТС", "Номера ВАТС"]

    # 2. Verify group settings API (auth fields, secret redaction, connection test, schedules)
    get_set = await client.get("/api/block-groups/itoolabs/settings")
    assert get_set.status_code == 200
    s_data = get_set.json()
    assert s_data["group_title"] == "iTooLabs"
    field_keys = [f["key"] for f in s_data["fields"]]
    for expected_key in (
        "itoolabs_api_url",
        "itoolabs_api_login",
        "itoolabs_api_password",
        "itoolabs_verify_ssl",
    ):
        assert expected_key in field_keys
    assert [ct["id"] for ct in s_data["connection_tests"]] == ["itoolabs_boss_rest"]
    assert {sc["block_id"] for sc in s_data["schedules"]} == {"itoolabs_domains", "itoolabs_numbers"}

    # Save credentials via API
    put_res = await client.put(
        "/api/block-groups/itoolabs/settings",
        json={
            "values": {
                "itoolabs_api_url": "https://pbx.example.com",
                "itoolabs_api_login": "sysop",
                "itoolabs_api_password": "top-secret",
                "itoolabs_verify_ssl": True,
            },
            "clear_keys": [],
        },
        headers={"Origin": "http://test"},
    )
    assert put_res.status_code == 200
    pw_field = next(f for f in put_res.json()["fields"] if f["key"] == "itoolabs_api_password")
    assert pw_field["has_value"] is True
    assert pw_field["value"] == ""  # redacted!

    # 3. Run both collectors against mocked iTooLabs BOSS REST API
    mock_transport, seen = _make_mock_itoolabs_transport()

    async def _noop_notify(**_kwargs: Any) -> int:
        return 1

    dom_count = await collect_itoolabs_domains(
        CollectorContext(
            block_id="itoolabs_domains",
            schema_name="block_itoolabs",
            pool=pool,
            notify_updated=_noop_notify,
        ),
        transport=mock_transport,
    )
    # sysadmin.pbx.example.com (sysdomain=true) MUST be excluded!
    assert dom_count == 2

    num_count = await collect_itoolabs_numbers(
        CollectorContext(
            block_id="itoolabs_numbers",
            schema_name="block_itoolabs",
            pool=pool,
            notify_updated=_noop_notify,
        ),
        transport=mock_transport,
    )
    # 74950000010 (alpha), 79000000010 (alpha, local=true), 78120000022 (beta, blocked=all), 74950000099 (free)
    # 74950000001 (allocated to sysadmin.pbx.example.com) MUST be excluded!
    assert num_count == 4
    assert all(method in ("GET", "HEAD") for method, _path in seen)

    # 4. Verify removed columns & indexes are gone from PostgreSQL
    async with pool.acquire() as conn:
        dom_db_cols = {
            r["column_name"]
            for r in await conn.fetch(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'block_itoolabs' AND table_name = 'domains'
                """
            )
        }
        assert {
            "billing_type",
            "own_region",
            "max_lines",
            "count_sip",
            "allowed_call_directions",
            "services",
            "active_crm",
            "disabled_at",
            "access_url",
        }.isdisjoint(dom_db_cols)

        num_db_cols = {
            r["column_name"]
            for r in await conn.fetch(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'block_itoolabs' AND table_name = 'numbers'
                """
            )
        }
        assert {
            "route_type",
            "work_target",
            "other_target",
            "responsible",
            "crm",
            "blocked_status",
            "disabled",
        }.isdisjoint(num_db_cols)

        for dropped_idx in (
            "idx_itoolabs_domains_billing_type",
            "idx_itoolabs_domains_own_region",
            "idx_itoolabs_domains_services_trgm",
            "idx_itoolabs_domains_active_crm_trgm",
            "idx_itoolabs_domains_access_url_trgm",
            "idx_itoolabs_numbers_route_type",
            "idx_itoolabs_numbers_crm",
            "idx_itoolabs_numbers_blocked_status",
            "idx_itoolabs_numbers_responsible_trgm",
            "idx_itoolabs_numbers_work_target_trgm",
            "idx_itoolabs_numbers_other_target_trgm",
        ):
            assert (
                await conn.fetchval(
                    "SELECT to_regclass($1) IS NULL",
                    f"block_itoolabs.{dropped_idx}",
                )
                is True
            )

    # 5. Query Домены ВАТС via API + verify exact 12 columns, bold key column & values
    dom_meta = (await client.get("/api/blocks/itoolabs_domains/meta")).json()
    dom_col_keys = [c["key"] for c in dom_meta["columns"]]
    assert dom_col_keys == [
        "name",
        "client",
        "status",
        "telnums_count",
        "accounts_count",
        "accounts_limit",
        "group_count",
        "ext_digits",
        "route",
        "dialplan",
        "record_expiration_days",
        "created_at",
    ]
    dom_cols = {c["key"]: c for c in dom_meta["columns"]}
    assert dom_cols["name"]["format"] == "mono_bold"

    dom_rows = (await client.post("/api/blocks/itoolabs_domains/rows", json={})).json()["rows"]
    assert [r["name"] for r in dom_rows] == ["alpha.pbx.example.com", "beta.pbx.example.com"]
    assert dom_rows[0]["client"] == "ООО Альфа"
    assert dom_rows[0]["status"] == STATUS_ACTIVE
    assert dom_rows[0]["route"] == "default_route"
    assert dom_rows[0]["dialplan"] == "default_dialplan"
    assert dom_rows[0]["telnums_count"] == 2
    assert "active_crm" not in dom_rows[0]
    assert "billing_type" not in dom_rows[0]
    assert "access_url" not in dom_rows[0]
    assert dom_rows[1]["status"] == STATUS_FROZEN
    assert dom_rows[1]["route"] == "default_route, vip_route"

    # 6. Query Номера ВАТС via API + verify exact 10 columns, bold key column & enriched fields
    num_meta = (await client.get("/api/blocks/itoolabs_numbers/meta")).json()
    num_col_keys = [c["key"] for c in num_meta["columns"]]
    assert num_col_keys == [
        "telnum",
        "domain",
        "client",
        "status",
        "gateways",
        "location",
        "main_phone",
        "is_fmc",
        "is_local",
        "missing_in_rtu",
    ]
    num_cols = {c["key"]: c for c in num_meta["columns"]}
    assert num_cols["telnum"]["format"] == "mono_bold"
    assert num_cols["missing_in_rtu"]["label"] == "Нет в РТУ"
    assert num_cols["missing_in_rtu"]["type"] == "enum"
    assert num_cols["missing_in_rtu"]["align"] == "left"
    assert num_meta["row_highlights"][0] == {
        "column": "missing_in_rtu",
        "equals": MISSING_IN_RTU_LABEL,
        "tone": "critical",
    }
    assert num_meta["toolbar_controls"] == [
        {
            "id": "missing_in_rtu_only",
            "kind": "checkbox_toggle",
            "label": "Нет в РТУ",
            "placeholder": None,
            "tone": "danger",
            "is_scope": False,
        }
    ]

    num_rows = (await client.post("/api/blocks/itoolabs_numbers/rows", json={})).json()["rows"]
    by_num = {r["telnum"]: r for r in num_rows}
    assert set(by_num.keys()) == {"74950000010", "74950000099", "78120000022", "79000000010"}
    assert "74950000001" not in by_num

    assert by_num["74950000010"]["domain"] == "alpha.pbx.example.com"
    assert by_num["74950000010"]["client"] == "ООО Альфа"
    assert by_num["74950000010"]["status"] == NUMBER_STATUS_ACTIVE
    assert by_num["74950000010"]["gateways"] == "default_gw"
    assert by_num["74950000010"]["main_phone"] is True
    assert "work_target" not in by_num["74950000010"]
    assert "route_type" not in by_num["74950000010"]
    assert "blocked_status" not in by_num["74950000010"]
    assert "disabled" not in by_num["74950000010"]

    assert by_num["74950000099"]["domain"] is None
    assert by_num["74950000099"]["status"] == NUMBER_STATUS_FREE
    assert by_num["74950000099"]["gateways"] == "GW_POOL"

    assert by_num["79000000010"]["domain"] == "alpha.pbx.example.com"
    assert by_num["79000000010"]["is_local"] is True
    assert by_num["79000000010"]["status"] == NUMBER_STATUS_DISABLED

    assert by_num["78120000022"]["domain"] == "beta.pbx.example.com"
    assert by_num["78120000022"]["client"] == "ИП Бета"
    assert by_num["78120000022"]["is_fmc"] is True
    assert by_num["78120000022"]["status"] == NUMBER_STATUS_FULL_BLOCK

    # 7. Verify XLSX export for both sections (exact column counts and bold key columns)
    for block_id, expected_rows, expected_cols in (
        ("itoolabs_domains", 2, 12),
        ("itoolabs_numbers", 4, 10),
    ):
        exp = await client.post(
            f"/api/blocks/{block_id}/export/xlsx",
            json={},
            headers={"Origin": "http://test"},
        )
        assert exp.status_code == 200
        wb = openpyxl.load_workbook(io.BytesIO(exp.content))
        ws = wb.active
        assert ws is not None
        assert ws.max_row == expected_rows + 1
        assert ws.max_column == expected_cols
        assert ws.cell(row=2, column=1).font.bold is True


@pytest.mark.asyncio
async def test_itoolabs_numbers_sync_automatically_updates_management_description(
    itoolabs_client,
) -> None:
    """Collecting `itoolabs_numbers` must automatically rebuild `management_description.itoolabs`."""
    client, app = itoolabs_client
    pool = app.state.db.require_pool()

    put_res = await client.put(
        "/api/block-groups/itoolabs/settings",
        json={
            "values": {
                "itoolabs_api_url": "https://pbx.example.com",
                "itoolabs_api_login": "sysop",
                "itoolabs_api_password": "top-secret",
                "itoolabs_verify_ssl": True,
            },
            "clear_keys": [],
        },
        headers={"Origin": "http://test"},
    )
    assert put_res.status_code == 200

    # Seed RTU numbers covering all iTooLabs statuses + sysdomain-only + unlisted
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM block_itoolabs.numbers")
        await conn.execute("DELETE FROM block_management.rtu_numbers")
        await conn.execute(
            """
            INSERT INTO block_management.rtu_numbers (
                sort_key, equipment_id, full_number, abc, local_number, equipment_name, status
            ) VALUES
                ('+7 (495)|0000010|0000000001', 1, '74950000010', '+7 (495)', '000-00-10', 'EQ_Active_ITL', 'Активно'),
                ('+7 (900)|0000010|0000000002', 2, '79000000010', '+7 (900)', '000-00-10', 'EQ_Disabled_ITL', 'Активно'),
                ('+7 (812)|0000022|0000000003', 3, '78120000022', '+7 (812)', '000-00-22', 'EQ_FullBlock_ITL', 'Активно'),
                ('+7 (495)|0000099|0000000004', 4, '74950000099', '+7 (495)', '000-00-99', 'EQ_Free_ITL', 'Активно'),
                ('+7 (495)|0000001|0000000005', 5, '74950000001', '+7 (495)', '000-00-01', 'EQ_SysDomain', 'Активно'),
                ('+7 (495)|9999999|0000000006', 6, '74959999999', '+7 (495)', '999-99-99', 'EQ_NotInITL', 'Активно')
            """
        )

    mock_transport, _seen = _make_mock_itoolabs_transport()

    async def _noop_notify(**_kwargs: Any) -> int:
        return 1

    loaded = await collect_itoolabs_numbers(
        CollectorContext(
            block_id="itoolabs_numbers",
            schema_name="block_itoolabs",
            pool=pool,
            notify_updated=_noop_notify,
        ),
        transport=mock_transport,
    )
    assert loaded == 4

    rows = (await client.post("/api/blocks/management_description/rows", json={})).json()["rows"]
    by_eq = {r["equipment_name"]: r["itoolabs"] for r in rows}
    assert by_eq == {
        "EQ_Active_ITL": "Включено",
        "EQ_Disabled_ITL": "Включено",
        "EQ_FullBlock_ITL": "Включено",
        "EQ_Free_ITL": "Включено",
        "EQ_SysDomain": None,
        "EQ_NotInITL": None,
    }


@pytest.mark.asyncio
async def test_itoolabs_numbers_missing_in_rtu_and_auto_sync_with_rtu_equipment(
    itoolabs_client,
) -> None:
    """`itoolabs_numbers.missing_in_rtu` marks numbers absent in RTU terminal equipment and auto-syncs on RTU load."""
    client, app = itoolabs_client
    pool = app.state.db.require_pool()

    put_res = await client.put(
        "/api/block-groups/itoolabs/settings",
        json={
            "values": {
                "itoolabs_api_url": "https://pbx.example.com",
                "itoolabs_api_login": "sysop",
                "itoolabs_api_password": "top-secret",
                "itoolabs_verify_ssl": True,
            },
            "clear_keys": [],
        },
        headers={"Origin": "http://test"},
    )
    assert put_res.status_code == 200

    def _eq_row(eq_id: int, enabled: bool, name: str, ep: str, eq_type_code: int = 6):
        return (
            eq_id,
            enabled,
            name,
            f"Клиент {name}",
            eq_type_code,
            "Оконечное оборудование" if eq_type_code == 6 else "Транк",
            ep,
            True,
            True,
            1,
            "SIP",
            True,
            "external",
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            10,
            ep,
            "pw",
            None,
            None,
        )

    # 1. Seed RTU equipment:
    # - 74950000010 (type=6, active) -> found in RTU (NULL)
    # - 89000000010 (type=6, disabled, leading '8' normalization test) -> found in RTU (NULL)
    # - 78120000022 (type=1, non-terminal equipment) -> NOT terminal equipment -> 'Нет в РТУ'
    # - 74950000099 (absent from RTU) -> 'Нет в РТУ'
    await load_rtu_equipment_into_db(
        pool,
        incoming_group_records=[],
        equipment_records=[
            _eq_row(501, True, "Term_Active", "74950000010", eq_type_code=6),
            _eq_row(502, False, "Term_Disabled_8", "89000000010", eq_type_code=6),
            _eq_row(503, True, "Trunk_NotTerminal", "78120000022", eq_type_code=1),
        ],
    )

    mock_transport, _seen = _make_mock_itoolabs_transport()

    async def _noop_notify(**_kwargs: Any) -> int:
        return 1

    loaded = await collect_itoolabs_numbers(
        CollectorContext(
            block_id="itoolabs_numbers",
            schema_name="block_itoolabs",
            pool=pool,
            notify_updated=_noop_notify,
        ),
        transport=mock_transport,
    )
    assert loaded == 4

    rows = (await client.post("/api/blocks/itoolabs_numbers/rows", json={})).json()["rows"]
    missing_by_num = {r["telnum"]: r["missing_in_rtu"] for r in rows}
    assert missing_by_num == {
        "74950000010": None,
        "79000000010": None,
        "78120000022": MISSING_IN_RTU_LABEL,
        "74950000099": MISSING_IN_RTU_LABEL,
    }

    # 2. Verify toolbar checkbox "Нет в РТУ" badge count & custom_filters, plus enum column filtering
    unfiltered_resp = (await client.post("/api/blocks/itoolabs_numbers/rows", json={})).json()
    assert unfiltered_resp["toolbar_badges"] == {"missing_in_rtu_only": 2}

    checkbox_missing = (
        await client.post(
            "/api/blocks/itoolabs_numbers/rows",
            json={"custom_filters": {"missing_in_rtu_only": "1"}},
        )
    ).json()
    assert checkbox_missing["filtered_total"] == 2
    assert checkbox_missing["table_total"] == 4
    assert checkbox_missing["toolbar_badges"] == {"missing_in_rtu_only": 2}
    assert {r["telnum"] for r in checkbox_missing["rows"]} == {"78120000022", "74950000099"}
    assert all(r["missing_in_rtu"] == MISSING_IN_RTU_LABEL for r in checkbox_missing["rows"])

    only_missing = (
        await client.post(
            "/api/blocks/itoolabs_numbers/rows",
            json={"filters": {"missing_in_rtu": {"values": [MISSING_IN_RTU_LABEL]}}},
        )
    ).json()
    assert only_missing["filtered_total"] == 2
    assert {r["telnum"] for r in only_missing["rows"]} == {"78120000022", "74950000099"}

    only_present = (
        await client.post(
            "/api/blocks/itoolabs_numbers/rows",
            json={"filters": {"missing_in_rtu": {"include_null": True}}},
        )
    ).json()
    assert only_present["filtered_total"] == 2
    assert {r["telnum"] for r in only_present["rows"]} == {"74950000010", "79000000010"}

    # 3. Update RTU equipment (add 74950000099 as type=6, remove 74950000010):
    # `block_itoolabs.numbers.missing_in_rtu` must refresh automatically without re-running iTooLabs collector!
    await load_rtu_equipment_into_db(
        pool,
        incoming_group_records=[],
        equipment_records=[
            _eq_row(502, False, "Term_Disabled_8", "89000000010", eq_type_code=6),
            _eq_row(504, True, "Term_Added", "74950000099", eq_type_code=6),
        ],
    )
    rows_after = (await client.post("/api/blocks/itoolabs_numbers/rows", json={})).json()["rows"]
    assert {r["telnum"]: r["missing_in_rtu"] for r in rows_after} == {
        "74950000010": MISSING_IN_RTU_LABEL,
        "79000000010": None,
        "78120000022": MISSING_IN_RTU_LABEL,
        "74950000099": None,
    }

    # 4. When RTU equipment is empty (no terminal endpoints), clear `missing_in_rtu` to NULL (no false flags)
    await load_rtu_equipment_into_db(
        pool,
        incoming_group_records=[],
        equipment_records=[],
    )
    rows_empty_rtu_resp = (await client.post("/api/blocks/itoolabs_numbers/rows", json={})).json()
    assert all(r["missing_in_rtu"] is None for r in rows_empty_rtu_resp["rows"])
    assert rows_empty_rtu_resp["toolbar_badges"] == {"missing_in_rtu_only": 0}
