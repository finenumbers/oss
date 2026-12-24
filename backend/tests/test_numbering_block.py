from __future__ import annotations

import asyncio
import io
import json
import logging
import socket
from decimal import Decimal
from typing import Any

import httpx
import openpyxl
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.core.settings_store import save_group_settings
from app.main import create_app
from app.worker import CANCELLED_SYNC_ERROR, STALE_SYNC_ERROR
from blocks.numbering.config import (
    NUMBERING_FREE_BLOCK_ID,
    NUMBERING_GROUP_ID,
    NUMBERING_PURCHASED_BLOCK_ID,
    NUMBERING_SYNC_BLOCK_ID,
    STAGE_STATUS_DONE,
    STAGE_STATUS_ERROR,
    STAGE_STATUS_IDLE,
    STAGE_STATUS_RUNNING,
    STAGE_STATUS_SKIPPED,
    VIEW_SYNC_HISTORY,
    VIEW_SYNC_STAGES,
)
from blocks.numbering.enrichment import (
    MISSING_RTU_CLIENT_LABEL,
    delete_provider_numbers_in_db,
    match_mintsifry_ranges_sweep,
    reenrich_numbering_table,
    refresh_purchased_clients_from_rtu,
    replace_provider_numbers_in_db,
)
from blocks.numbering.providers.base import (
    ProviderFetchResult,
    RawNumberItem,
    first_non_none,
    make_request_timeout,
    normalize_ru_phone,
    redact_secrets,
    to_decimal_price,
    validate_resolved_host_ssrf,
)
from blocks.numbering.providers.exolve import (
    EXOLVE_DEFAULT_URL,
    EXOLVE_PROVIDER_ID,
    EXOLVE_PROVIDER_LABEL,
    ExolveApiClient,
    ExolveApiError,
    ExolveConfig,
    ExolveConfigError,
    ExolveProvider,
    build_exolve_config,
    check_exolve_connection,
    normalize_exolve_base_url,
)
from blocks.numbering.providers.mcn import (
    MCN_PROVIDER_ID,
    MCN_PROVIDER_LABEL,
    MCN_SHOP_DEFAULT_URL,
    MCN_VPBX_DEFAULT_URL,
    McnApiClient,
    McnApiError,
    McnConfig,
    McnConfigError,
    McnProvider,
    build_mcn_config,
    check_mcn_connection,
    normalize_mcn_base_url,
)
from blocks.numbering.providers.runexis import (
    RUNEXIS_DEFAULT_URL,
    RUNEXIS_PROVIDER_LABEL,
    RunexisApiClient,
    RunexisApiError,
    RunexisConfig,
    RunexisConfigError,
    RunexisProvider,
    TariffPriceMatrix,
    _parse_management_json_item,
    check_runexis_connection,
    normalize_runexis_base_url,
)
from blocks.numbering.providers.finenumbers import (
    FINENUMBERS_PROVIDER_ID,
    FINENUMBERS_PROVIDER_LABEL,
    FinenumbersConfigError,
    FinenumbersProvider,
    check_finenumbers_connection,
    compute_effective_own_intervals,
    parse_finenumbers_inns,
)
from blocks.numbering.providers.sipout import (
    SIPOUT_DEFAULT_URL,
    SIPOUT_PROVIDER_ID,
    SIPOUT_PROVIDER_LABEL,
    SipoutApiClient,
    SipoutApiError,
    SipoutConfig,
    SipoutConfigError,
    SipoutProvider,
    build_sipout_config,
    check_sipout_connection,
    normalize_sipout_api_url,
)
from blocks.numbering.providers.uis import (
    UIS_DEFAULT_URL,
    UIS_PROVIDER_ID,
    UIS_PROVIDER_LABEL,
    UisApiClient,
    UisApiError,
    UisConfig,
    UisConfigError,
    UisProvider,
    check_uis_connection,
    normalize_uis_api_url,
)
from blocks.numbering.settings import NUMBERING_SETTINGS
from blocks.numbering.sync_service import (
    clear_disabled_providers,
    enqueue_finenumbers_sync_if_configured,
    enqueue_numbering_reenrich_if_nonempty,
    recover_stale_numbering_sync_stages,
    reenrich_all_numbering_tables,
    refresh_purchased_clients_and_notify,
    run_numbering_sync,
    startup_refresh_purchased_clients,
    startup_seed_numbering_sync_stages,
)
from blocks.rtu.equipment_collector import load_rtu_equipment_into_db_with_status
from tests.conftest import bypass_auth_for_test


def _make_mock_runexis_transport(
    *,
    expected_email: str = "partner@example.com",
    expected_password: str = "secret-pass",
    reject_limit_over: int | None = None,
    management_status_code: int = 200,
    expire_first_token_once: bool = False,
    extra_showcase_count: int = 0,
) -> tuple[httpx.MockTransport, list[tuple[str, str]]]:
    """Synthetic Runexis DID API mock transport using RFC 2606 / example.com test data."""
    seen: list[tuple[str, str]] = []
    state = {"token_version": 0, "expired_once": False}

    project_uuid = "11111111-1111-1111-1111-111111111111"
    tariff_uuid = "22222222-2222-2222-2222-222222222222"

    showcase_items = [
        {
            "id": "01999f43-6500-70f5-8e53-000000000001",
            "code": "495",
            "number": "1112233",
            "number_type": "abc",
            "city": {"id": 58, "name": "Москва"},
            "class": {"id": 2, "name": "Золотой", "mnemonic": "gold"},
            "tariff": None,
            "purchase_price": 1500,
            "rent_price": 450.5,
            "mera_price": None,
        },
        {
            "id": "01999f43-6500-70f5-8e53-000000000002",
            "code": "901",
            "number": "7770000",
            "number_type": "def",
            "city": {"id": 58, "name": "Москва"},
            "class": {"id": 0, "name": "Простой", "mnemonic": "simple"},
            "tariff": None,
            "mera_price": 250,
        },
    ]
    for idx in range(extra_showcase_count):
        showcase_items.append(
            {
                "id": f"01999f43-6500-70f5-8e53-{idx + 100:012d}",
                "code": "495",
                "number": f"{2000000 + idx:07d}",
                "number_type": "abc",
                "city": {"id": 58, "name": "Москва"},
                "class": {"id": 0, "name": "Простой", "mnemonic": "simple"},
                "tariff": None,
                "purchase_price": 350,
                "rent_price": 150,
            }
        )

    management_items = [
        {
            "id": "8ace264b-a78e-488e-b411-000000000001",
            "code": "495",
            "number": "5556677",
            "status": {"id": 3, "name": "Отрулен", "mnemonic": "allocated"},
            "project": {"id": project_uuid, "name": "Основной проект"},
            "city": {"id": 58, "name": "Москва"},
            "tariff": {"id": tariff_uuid, "name": "Base", "purchase_price": 1000, "rent_price": 300},
            "installationCost": 1200,
            "subscriptionFee": 350.25,
            "class": {"id": 2, "name": "Золотой", "mnemonic": "gold"},
            "meraPrice": 1200,
        },
        {
            "id": "8ace264b-a78e-488e-b411-000000000002",
            "code": "495",
            "number": "9998877",
            "status": {"id": 1, "name": "Free", "mnemonic": "free"},
            "project": {"id": project_uuid, "name": "Основной проект"},
            "city": {"id": 58, "name": "Москва"},
            "installationCost": 500,
            "subscriptionFee": 200,
            "class": {"id": 0, "name": "Простой", "mnemonic": "simple"},
        },
    ]

    numbers_fallback_items = [
        {
            "region_code": "495",
            "phone_number": "5556677",
            "region_name": "Московская область",
            "city_name": "Москва",
            "city_id": 58,
            "class": {"id": 2, "name": "Золотой", "mnemonic": "gold"},
            "project": {"id": project_uuid, "name": "Основной проект"},
            "status": {"id": 3, "name": "Отрулен", "mnemonic": "allocated"},
            "block_status": "active",
        }
    ]

    def _current_token() -> str:
        return f"jwt-token-v{state['token_version']}"

    def _check_auth(request: httpx.Request) -> httpx.Response | None:
        auth = request.headers.get("Authorization", "")
        if auth != f"Bearer {_current_token()}":
            return httpx.Response(401, json={"code": 401, "message": "Unauthenticated", "success": False})
        if expire_first_token_once and not state["expired_once"] and request.url.path != "/api/v1/me":
            state["expired_once"] = True
            return httpx.Response(401, json={"code": 401, "message": "Token expired", "success": False})
        return None

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        seen.append((request.method, path))

        if request.method == "POST" and path == "/api/v1/login":
            payload = json.loads(request.content.decode("utf-8"))
            if payload.get("email") != expected_email or payload.get("password") != expected_password:
                return httpx.Response(
                    401,
                    json={"code": 401, "message": "Invalid credentials", "success": False},
                )
            state["token_version"] += 1
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "token": _current_token(),
                        "refresh_token": f"refresh-v{state['token_version']}",
                        "token_expire": "2099-01-01T00:00:00.000Z",
                        "refresh_token_expire": "2099-02-01T00:00:00.000Z",
                    },
                },
            )

        if request.method == "POST" and path == "/api/v1/refresh":
            payload = json.loads(request.content.decode("utf-8"))
            if not str(payload.get("token") or "").startswith("refresh-"):
                return httpx.Response(401, json={"code": 401, "message": "Invalid refresh", "success": False})
            state["token_version"] += 1
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "token": _current_token(),
                        "refresh_token": f"refresh-v{state['token_version']}",
                        "token_expire": "2099-01-01T00:00:00.000Z",
                        "refresh_token_expire": "2099-02-01T00:00:00.000Z",
                    },
                },
            )

        auth_err = _check_auth(request)
        if auth_err is not None:
            return auth_err

        if request.method == "GET" and path == "/api/v1/me":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "name": "Test Partner",
                        "email": expected_email,
                    },
                },
            )

        if request.method == "GET" and path == "/api/v1/tariffs":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": [
                        {
                            "id": tariff_uuid,
                            "name": "Base Plan",
                            "public_id": 1,
                            "project_id": project_uuid,
                            "project_name": "Основной проект",
                        }
                    ],
                    "meta": {"total": 1, "page": 1, "limit": 100},
                },
            )

        if request.method == "GET" and path == f"/api/v1/tariffs/{tariff_uuid}":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "id": tariff_uuid,
                        "name": "Base Plan",
                        "currency": "RUB",
                        "subscription_type": "month",
                        "file_json": [
                            {
                                "city_id": 58,
                                "city_name": "Москва",
                                "city_code": "495",
                                "class": {"id": 2, "name": "Золотой", "mnemonic": "gold"},
                                "purchase_price": 1500,
                                "rent_price": 450.5,
                            },
                            {
                                "city_id": 58,
                                "city_name": "Москва",
                                "city_code": "901",
                                "class": {"id": 0, "name": "Простой", "mnemonic": "simple"},
                                "purchase_price": 300,
                                "rent_price": 199.9,
                            },
                        ],
                    },
                },
            )

        if request.method == "GET" and path == "/api/v1/numbers/showcase":
            limit = int(request.url.params.get("limit", "30"))
            page = int(request.url.params.get("page", "1"))
            if reject_limit_over is not None and limit > reject_limit_over:
                return httpx.Response(
                    400,
                    json={"code": 400, "message": "limit is too large", "success": False},
                )
            start = (page - 1) * limit
            chunk = showcase_items[start : start + limit]
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": chunk,
                    "meta": {"total": len(showcase_items), "page": page, "limit": limit},
                },
            )

        if request.method == "GET" and path == "/api/v1/numbers/management":
            if management_status_code != 200:
                return httpx.Response(
                    management_status_code,
                    json={"code": management_status_code, "message": "Forbidden", "success": False},
                )
            limit = int(request.url.params.get("limit", "30"))
            page = int(request.url.params.get("page", "1"))
            start = (page - 1) * limit
            chunk = management_items[start : start + limit]
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": chunk,
                    "meta": {"total": len(management_items), "page": page, "limit": limit},
                },
            )

        if request.method == "GET" and path == "/api/v1/numbers":
            limit = int(request.url.params.get("limit", "30"))
            page = int(request.url.params.get("page", "1"))
            start = (page - 1) * limit
            chunk = numbers_fallback_items[start : start + limit]
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": chunk,
                    "meta": {"total": len(numbers_fallback_items), "page": page, "limit": limit},
                },
            )

        return httpx.Response(404, json={"code": 404, "message": f"Not found: {path}", "success": False})

    return httpx.MockTransport(handler), seen


def test_normalize_ru_phone_and_decimal_price() -> None:
    assert normalize_ru_phone("495", "1234567") == "74951234567"
    assert normalize_ru_phone("7495", "123-45-67") == "74951234567"
    assert normalize_ru_phone(None, "8 (901) 111-22-33") == "79011112233"
    assert normalize_ru_phone("495", "4951234567") == "74951234567"
    assert normalize_ru_phone("", "") is None

    assert to_decimal_price(1500) == Decimal("1500.00")
    assert to_decimal_price("450,5 руб.") == Decimal("450.50")
    assert to_decimal_price("1 200.25") == Decimal("1200.25")
    assert to_decimal_price("") is None
    assert to_decimal_price(True) is None


def test_normalize_runexis_base_url_and_ssrf_guards() -> None:
    assert normalize_runexis_base_url(None) == RUNEXIS_DEFAULT_URL
    assert normalize_runexis_base_url("https://didapi.example.com/api/v1/") == "https://didapi.example.com"
    assert normalize_runexis_base_url("https://didapi.example.com/docs/index.html") == "https://didapi.example.com"

    with pytest.raises(RunexisConfigError):
        normalize_runexis_base_url("http://127.0.0.1:8080")
    with pytest.raises(RunexisConfigError):
        normalize_runexis_base_url("http://169.254.169.254/latest")
    with pytest.raises(RunexisConfigError):
        normalize_runexis_base_url("http://localhost/api/v1")
    with pytest.raises(RunexisConfigError):
        normalize_runexis_base_url("https://user:pass@didapi.example.com")


def test_match_mintsifry_ranges_sweep_accuracy() -> None:
    # Ranges sorted by full_from ASC: (id, full_from, full_to, operator, geography)
    ranges = [
        (1, 4950000000, 4959999999, "Большой оператор", "г. Москва"),
        (2, 4951000000, 4951000999, "Узкий оператор", "г. Москва (локальный)"),
        (3, 4951000000, 4951000999, "Дубль с большим ID", "не должен победить"),
        (4, 4952000000, 4952000005, "Короткий диапазон", "г. Химки"),
        (5, 9010000000, 9010000100, "Мобайл Тест", "Московская область"),
    ]
    n10_list = [
        3010000000,  # before all ranges
        4950000000,  # exact start of broad range 1
        4951000500,  # inside nested range 2 & 3 -> narrowest + smallest id (id=2)
        4951001000,  # just after nested range -> falls back to broad range 1
        4952000005,  # exact end of short range 4 -> id=4
        4952000006,  # just after short range 4 -> falls back to broad range 1
        9010000050,  # inside range 5
        9010000101,  # after all ranges
    ]
    matched = match_mintsifry_ranges_sweep(n10_list, ranges)
    assert "3010000000" not in matched
    assert matched["4950000000"] == ("Большой оператор", "г. Москва")
    assert matched["4951000500"] == ("Узкий оператор", "г. Москва (локальный)")
    assert matched["4951001000"] == ("Большой оператор", "г. Москва")
    assert matched["4952000005"] == ("Короткий диапазон", "г. Химки")
    assert matched["4952000006"] == ("Большой оператор", "г. Москва")
    assert matched["9010000050"] == ("Мобайл Тест", "Московская область")
    assert "9010000101" not in matched
    assert match_mintsifry_ranges_sweep([], ranges) == {}
    assert match_mintsifry_ranges_sweep(n10_list, []) == {}


@pytest.mark.asyncio
async def test_runexis_client_enforces_strict_read_only_get() -> None:
    transport, seen = _make_mock_runexis_transport()
    cfg = RunexisConfig(
        base_url="https://didapi.example.com",
        email="partner@example.com",
        password="secret-pass",
    )
    async with RunexisApiClient(cfg, transport=transport) as client:
        for forbidden_method in ("POST", "PUT", "PATCH", "DELETE"):
            with pytest.raises(RunexisApiError, match="строго в режиме чтения"):
                await client.request_json(forbidden_method, "/numbers/buy")
    assert seen == []


@pytest.mark.asyncio
async def test_runexis_connection_check_and_fallback() -> None:
    transport, _ = _make_mock_runexis_transport()
    res = await check_runexis_connection(
        {
            "runexis_api_url": "https://didapi.example.com",
            "runexis_email": "partner@example.com",
            "runexis_password": "secret-pass",
        },
        transport=transport,
    )
    assert res.ok is True
    assert "Test Partner" in res.message
    assert "свободных на витрине: 2" in res.message
    assert "/numbers/management" in res.message

    # Forbidden management -> falls back cleanly to /numbers probe
    transport_fb, _ = _make_mock_runexis_transport(management_status_code=403)
    res_fb = await check_runexis_connection(
        {
            "runexis_api_url": "https://didapi.example.com",
            "runexis_email": "partner@example.com",
            "runexis_password": "secret-pass",
        },
        transport=transport_fb,
    )
    assert res_fb.ok is True
    assert "/numbers, management: HTTP 403" in res_fb.message

    # Invalid password -> ok=False
    res_bad = await check_runexis_connection(
        {
            "runexis_api_url": "https://didapi.example.com",
            "runexis_email": "partner@example.com",
            "runexis_password": "wrong",
        },
        transport=transport,
    )
    assert res_bad.ok is False
    assert "401" in res_bad.message


@pytest.mark.asyncio
async def test_runexis_provider_multipage_get_fallbacks_and_token_refresh() -> None:
    transport, seen = _make_mock_runexis_transport(
        reject_limit_over=30,
        management_status_code=403,
        expire_first_token_once=True,
        extra_showcase_count=73,  # total = 75 -> 3 pages at limit=30 (pages 2 & 3 fetched concurrently)
    )
    provider = RunexisProvider(transport=transport)

    async def _noop_progress(_p: str, _r: int | None, _d: str | None) -> None:
        return None

    session, details = await provider.open_session(
        {
            "runexis_api_url": "https://didapi.example.com",
            "runexis_email": "partner@example.com",
            "runexis_password": "secret-pass",
        },
        _noop_progress,
    )
    try:
        assert "partner@example.com" in details
        assert ("POST", "/api/v1/refresh") in seen

        free_res = await provider.fetch_free_numbers(session, _noop_progress)
        by_num = {it.full_number: it for it in free_res.items}
        assert len(by_num) == 75
        assert "74951112233" in by_num
        assert "79017770000" in by_num
        assert "74952000072" in by_num
        assert by_num["74951112233"].purchase_price == Decimal("1500.00")
        assert by_num["74951112233"].monthly_fee == Decimal("450.50")
        # Tariff matrix filled missing prices on 79017770000
        assert by_num["79017770000"].purchase_price == Decimal("300.00")
        assert by_num["79017770000"].monthly_fee == Decimal("199.90")
        assert by_num["74952000072"].purchase_price == Decimal("350.00")
        assert by_num["74952000072"].monthly_fee == Decimal("150.00")

        purchased_res = await provider.fetch_purchased_numbers(session, _noop_progress)
        assert len(purchased_res.items) == 1
        assert purchased_res.items[0].full_number == "74955556677"
        # Filled via tariff matrix because /numbers/management returned 403
        assert purchased_res.items[0].purchase_price == Decimal("1500.00")
        assert purchased_res.items[0].monthly_fee == Decimal("450.50")

        # Strict read-only audit: only POST allowed is /login and /refresh; all data endpoints are pure GET
        non_get = [(m, p) for m, p in seen if m != "GET"]
        assert all(m == "POST" and p in ("/api/v1/login", "/api/v1/refresh") for m, p in non_get)
        assert ("POST", "/api/v1/numbers/showcase/file") not in seen
    finally:
        await provider.close_session(session)


@pytest_asyncio.fixture
async def numbering_app() -> tuple[AsyncClient, Any]:
    app = create_app(discover_blocks=True)
    bypass_auth_for_test(app)
    async with app.router.lifespan_context(app):
        pool = app.state.db.require_pool()
        async with pool.acquire() as conn:
            saved_masks = await conn.fetch("SELECT * FROM block_variables.masks ORDER BY id ASC")
            saved_tariffs = await conn.fetch("SELECT * FROM block_variables.tariffs ORDER BY id ASC")
            saved_nr = await conn.fetch("SELECT * FROM block_directories.numbering_resource ORDER BY id ASC")

        try:
            async with pool.acquire() as conn:
                await conn.execute("TRUNCATE block_numbering.free_numbers")
                await conn.execute("TRUNCATE block_numbering.purchased_numbers")
                await conn.execute("TRUNCATE block_numbering.sync_stages")
                await conn.execute("TRUNCATE block_numbering.sync_history")
                await conn.execute(
                    "DELETE FROM core.block_group_settings WHERE group_id = $1",
                    NUMBERING_GROUP_ID,
                )
                await conn.execute(
                    "DELETE FROM core.sync_commands WHERE block_id = ANY($1::text[])",
                    [NUMBERING_SYNC_BLOCK_ID, NUMBERING_FREE_BLOCK_ID, NUMBERING_PURCHASED_BLOCK_ID],
                )
                await conn.execute("TRUNCATE block_variables.tariffs RESTART IDENTITY")
                await conn.execute("TRUNCATE block_variables.masks RESTART IDENTITY")
                await conn.execute("TRUNCATE block_directories.numbering_resource RESTART IDENTITY")

                # Seed Tariffs, Masks, and Mintsifry Numbering for enrichment verification
                await conn.execute(
                    """
                    INSERT INTO block_variables.tariffs
                        (direction, region, abc, digits, numbering, tariff_type, price)
                    VALUES
                        ('Москва', 'Москва', '7495', '11', 7, 'Городской', 1.20),
                        ('Москва (моб.)', 'Москва', '7901', '11', 7, 'Мобильный', 2.00)
                    """
                )
                await conn.execute(
                    """
                    INSERT INTO block_variables.masks
                        (digits, category, abc, mask, mask_type, purchase_price, premium_price)
                    VALUES
                        (7, 'Городской', '', 'XXXYYZZ', 'Золотой', '15 000', 5000),
                        (7, 'Мобильный', '', 'XXX0000', 'Платиновый', '30 000', 10000)
                    """
                )
                await conn.execute(
                    """
                    INSERT INTO block_directories.numbering_resource
                        (code, range_from, range_to, full_from, full_to, capacity, operator, gar_territory, inn, source_file)
                    VALUES
                        ('495', '0000000', '9999999', 4950000000, 4959999999, 10000000, 'ООО Тест Телеком', 'г. Москва', '7700000001', 'ABC-4xx'),
                        ('800', '0000000', '9999999', 8000000000, 8009999999, 10000000, 'ООО Тест 800', 'Российская Федерация', '7700000003', 'ABC-8xx'),
                        ('804', '0000000', '9999999', 8040000000, 8049999999, 10000000, 'ООО Тест 804', 'Российская Федерация', '7700000004', 'ABC-8xx'),
                        ('812', '0000000', '9999999', 8120000000, 8129999999, 10000000, 'ООО Тест СПб', 'г. Санкт-Петербург', '7800000005', 'ABC-8xx'),
                        ('901', '0000000', '9999999', 9010000000, 9019999999, 10000000, 'ООО Тест Мобайл', 'г. Москва и область', '7700000002', 'DEF-9xx')
                    """
                )

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                yield client, app
        finally:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute("TRUNCATE block_numbering.free_numbers")
                    await conn.execute("TRUNCATE block_numbering.purchased_numbers")
                    await conn.execute("TRUNCATE block_numbering.sync_stages")
                    await conn.execute("TRUNCATE block_numbering.sync_history")
                    await conn.execute(
                        "DELETE FROM core.block_group_settings WHERE group_id = $1",
                        NUMBERING_GROUP_ID,
                    )
                    await conn.execute(
                        "DELETE FROM core.sync_commands WHERE block_id = $1",
                        NUMBERING_SYNC_BLOCK_ID,
                    )
                    await conn.execute("DELETE FROM block_variables.masks")
                    if saved_masks:
                        cols = [c for c in saved_masks[0].keys() if c != "id"]
                        await conn.copy_records_to_table(
                            "masks",
                            schema_name="block_variables",
                            records=[tuple(r[c] for c in cols) for r in saved_masks],
                            columns=cols,
                        )
                    await conn.execute("DELETE FROM block_variables.tariffs")
                    if saved_tariffs:
                        cols = [c for c in saved_tariffs[0].keys() if c != "id"]
                        await conn.copy_records_to_table(
                            "tariffs",
                            schema_name="block_variables",
                            records=[tuple(r[c] for c in cols) for r in saved_tariffs],
                            columns=cols,
                        )
                    await conn.execute("TRUNCATE TABLE block_directories.numbering_resource RESTART IDENTITY")
                    if saved_nr:
                        cols = [c for c in saved_nr[0].keys() if c != "id"]
                        await conn.copy_records_to_table(
                            "numbering_resource",
                            schema_name="block_directories",
                            records=[tuple(r[c] for c in cols) for r in saved_nr],
                            columns=cols,
                        )


@pytest.mark.asyncio
async def test_numbering_group_registration_order_and_columns(numbering_app: tuple[AsyncClient, Any]) -> None:
    client, _app = numbering_app

    resp = await client.get("/api/blocks")
    assert resp.status_code == 200
    payload = resp.json()

    groups = payload["groups"]
    group_ids = [g["id"] for g in groups]
    assert "smg_cdr" in group_ids
    assert "itoolabs" in group_ids
    assert NUMBERING_GROUP_ID in group_ids
    assert group_ids.index(NUMBERING_GROUP_ID) == group_ids.index("smg_cdr") + 1
    assert group_ids.index("itoolabs") == group_ids.index(NUMBERING_GROUP_ID) + 1

    expected_free_labels = [
        "Источник",
        "Город",
        "Регион",
        "ABC",
        "Номер",
        "Покупка",
        "Абонплата",
        "Маска",
        "Тип",
        "Продажа",
        "Премиум",
        "Оператор связи",
        "География",
    ]
    expected_purchased_labels = [
        "Источник",
        "Город",
        "Регион",
        "ABC",
        "Номер",
        "Клиент",
        "Покупка",
        "Абонплата",
        "Маска",
        "Тип",
        "Продажа",
        "Премиум",
        "Оператор связи",
        "География",
    ]
    for bid, expected_labels in (
        (NUMBERING_FREE_BLOCK_ID, expected_free_labels),
        (NUMBERING_PURCHASED_BLOCK_ID, expected_purchased_labels),
    ):
        meta_resp = await client.get(f"/api/blocks/{bid}/meta")
        assert meta_resp.status_code == 200
        meta_body = meta_resp.json()
        cols = meta_body["columns"]
        assert [c["label"] for c in cols] == expected_labels
        assert [a["id"] for a in meta_body["actions"]] == [
            "sync_now",
            "sync_provider_runexis",
            "sync_provider_uis",
            "sync_provider_mcn",
            "sync_provider_exolve",
            "sync_provider_sipout",
            "sync_provider_finenumbers",
        ]
        if bid == NUMBERING_PURCHASED_BLOCK_ID:
            assert meta_body["row_highlights"] == [
                {
                    "column": "client",
                    "equals": MISSING_RTU_CLIENT_LABEL,
                    "tone": "critical",
                }
            ]
        else:
            assert meta_body["row_highlights"] == []

    sync_meta_resp = await client.get(f"/api/blocks/{NUMBERING_SYNC_BLOCK_ID}/meta")
    assert sync_meta_resp.status_code == 200
    sync_meta = sync_meta_resp.json()
    assert [v["id"] for v in sync_meta["views"]] == [VIEW_SYNC_STAGES, VIEW_SYNC_HISTORY]
    assert [a["id"] for a in sync_meta["actions"]] == [
        "sync_all",
        "sync_free",
        "sync_purchased",
        "sync_provider_runexis",
        "sync_provider_uis",
        "sync_provider_mcn",
        "sync_provider_exolve",
        "sync_provider_sipout",
        "sync_provider_finenumbers",
        "recalculate",
        "clear_disabled_providers",
    ]

    settings_resp = await client.get(f"/api/block-groups/{NUMBERING_GROUP_ID}/settings")
    assert settings_resp.status_code == 200
    settings_body = settings_resp.json()
    test_ids = [ct["id"] for ct in settings_body["connection_tests"]]
    assert test_ids == [
        "runexis_did_api",
        "uis_data_api",
        "mcn_telecom_api",
        "exolve_numbering_api",
        "sipout_api",
        "finenumbers_local",
    ]


@pytest.mark.asyncio
async def test_numbering_full_sync_enrichment_multi_source_and_export(
    numbering_app: tuple[AsyncClient, Any],
) -> None:
    client, app = numbering_app
    pool = app.state.db.require_pool()

    # 1. Unconfigured run marks stages skipped without error (5 stages per registered provider)
    skip_res = await run_numbering_sync(pool, scope="all")
    assert skip_res["errors"] == []
    assert skip_res["configured_providers"] == 0
    stages_q = await client.post(f"/api/blocks/{NUMBERING_SYNC_BLOCK_ID}/rows", json={})
    assert stages_q.status_code == 200
    assert len(stages_q.json()["rows"]) == 30
    assert all(r["status"] == STAGE_STATUS_SKIPPED for r in stages_q.json()["rows"])

    # 2. Seed another source row to ensure Runexis sync only touches source='Runexis'
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO block_numbering.free_numbers (sort_key, source, full_number, abc, local_number)
            VALUES ('+7 (812)|1234567|OtherOp|78121234567', 'OtherOp', '78121234567', '+7 (812)', '123-45-67')
            """
        )

    # 3. Save Runexis settings and run full sync with mock transport
    await save_group_settings(
        pool,
        app.state.registry.get_group_settings(NUMBERING_GROUP_ID),
        {
            "runexis_enabled": True,
            "runexis_api_url": "https://didapi.example.com",
            "runexis_email": "partner@example.com",
            "runexis_password": "secret-pass",
        },
    )

    transport, _ = _make_mock_runexis_transport()
    provider = RunexisProvider(transport=transport)
    sync_res = await run_numbering_sync(pool, scope="all", providers=(provider,))
    assert sync_res["errors"] == []
    assert sync_res["free_updated"] is True
    assert sync_res["purchased_updated"] is True
    assert sync_res["free_total"] == 3  # 2 Runexis + 1 OtherOp
    assert sync_res["purchased_total"] == 1  # 1 allocated (free status excluded!)

    # 4. Verify enriched Free numbers via query API
    free_q = await client.post(
        f"/api/blocks/{NUMBERING_FREE_BLOCK_ID}/rows",
        json={"global_search": "74951112233"},
    )
    assert free_q.status_code == 200
    free_rows = free_q.json()["rows"]
    assert len(free_rows) == 1
    row = free_rows[0]
    assert row["source"] == RUNEXIS_PROVIDER_LABEL
    assert row["city"] == "Москва"
    assert row["region"] == "Москва"
    assert row["abc"] == "+7 (495)"
    assert row["local_number"] == "111-22-33"
    assert float(row["purchase_price"]) == 1500.0
    assert float(row["monthly_fee"]) == 450.5
    assert row["mask"] == "XXXYYZZ"
    assert row["mask_type"] == "Золотой"
    assert row["sale_price"] == "15 000"
    assert row["premium_price"] == 5000
    assert row["operator"] == "ООО Тест Телеком"
    assert row["geography"] == "г. Москва"

    # OtherOp row is preserved
    other_q = await client.post(
        f"/api/blocks/{NUMBERING_FREE_BLOCK_ID}/rows",
        json={"filters": {"source": {"values": ["OtherOp"]}}},
    )
    assert other_q.status_code == 200
    assert len(other_q.json()["rows"]) == 1

    # 5. Verify enriched Purchased numbers via query API
    purch_q = await client.post(f"/api/blocks/{NUMBERING_PURCHASED_BLOCK_ID}/rows", json={})
    assert purch_q.status_code == 200
    purch_rows = purch_q.json()["rows"]
    assert len(purch_rows) == 1
    prow = purch_rows[0]
    assert prow["source"] == RUNEXIS_PROVIDER_LABEL
    assert prow["abc"] == "+7 (495)"
    assert prow["local_number"] == "555-66-77"
    assert float(prow["purchase_price"]) == 1200.0
    assert float(prow["monthly_fee"]) == 350.25
    assert prow["mask"] == "XXXYYZZ"
    assert prow["mask_type"] == "Золотой"
    assert prow["operator"] == "ООО Тест Телеком"

    # 6. Verify Sync stages board & history view (Runexis stages done, other providers untouched/skipped)
    stages_after = await client.post(f"/api/blocks/{NUMBERING_SYNC_BLOCK_ID}/rows", json={})
    assert stages_after.status_code == 200
    stage_rows = stages_after.json()["rows"]
    assert len(stage_rows) == 30
    runexis_stages = [r for r in stage_rows if r["source"] == RUNEXIS_PROVIDER_LABEL]
    assert len(runexis_stages) == 5
    assert all(r["status"] == STAGE_STATUS_DONE for r in runexis_stages)
    assert runexis_stages[0]["stage"].startswith("1.")
    assert runexis_stages[4]["stage"].startswith("5.")

    hist_after = await client.post(
        f"/api/blocks/{NUMBERING_SYNC_BLOCK_ID}/rows",
        json={"view": VIEW_SYNC_HISTORY},
    )
    assert hist_after.status_code == 200
    assert len(hist_after.json()["rows"]) >= 5

    # 7. Verify re-enrichment without API calls after updating Masks
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE block_variables.masks SET purchase_price = '25 000' WHERE mask = 'XXXYYZZ'"
        )
    reenrich_stats = await reenrich_all_numbering_tables(pool)
    assert reenrich_stats["free_total"] == 3
    assert reenrich_stats["purchased_total"] == 1

    purch_after = await client.post(f"/api/blocks/{NUMBERING_PURCHASED_BLOCK_ID}/rows", json={})
    assert purch_after.json()["rows"][0]["sale_price"] == "25 000"

    # 8. Verify deduplicated re-enrichment command enqueue
    cmd1 = await enqueue_numbering_reenrich_if_nonempty(pool)
    cmd2 = await enqueue_numbering_reenrich_if_nonempty(pool)
    assert cmd1 is not None
    assert cmd1 == cmd2

    # 9. Verify XLSX export of Free numbers
    xlsx_resp = await client.post(f"/api/blocks/{NUMBERING_FREE_BLOCK_ID}/export/xlsx", json={})
    assert xlsx_resp.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_resp.content))
    ws = wb.active
    headers = [cell.value for cell in ws[1]]
    assert headers[:7] == ["Источник", "Город", "Регион", "ABC", "Номер", "Покупка", "Абонплата"]
    assert ws.max_row == 4  # header + 3 rows


def _make_mock_uis_transport(
    *,
    expected_token: str = "test-uis-token-123",
    ip_blocked: bool = False,
    reject_limit_over: int | None = None,
    reject_keyset_filter: bool = False,
    rate_limit_once: bool = False,
    extra_available_count: int = 0,
) -> tuple[httpx.MockTransport, list[dict[str, Any]]]:
    """Synthetic UIS Data API v2.0 JSON-RPC mock transport using RFC 2606 / synthetic test data."""
    seen: list[dict[str, Any]] = []
    state = {"rate_limited": False}

    available_items: list[dict[str, Any]] = [
        {
            "phone_number": "74951112233",
            "category": "gold",
            "location_mnemonic": "moscow",
            "location_name": "Москва",
            "onetime_payment": 2000,
            "monthly_charge": 500,
            "min_charge": 1500,
        },
        {
            "phone_number": "79017770000",
            "category": "usual",
            "location_mnemonic": "moscow",
            "location_name": "Москва",
            "onetime_payment": 300,
            "monthly_charge": 0,
            "min_charge": 900,
        },
    ]
    for idx in range(extra_available_count):
        available_items.append(
            {
                "phone_number": f"7495{3000000 + idx:07d}",
                "category": "usual",
                "location_mnemonic": "moscow",
                "location_name": "Москва",
                "onetime_payment": 400,
                "monthly_charge": 200,
                "min_charge": 0,
            }
        )
    available_items.sort(key=lambda r: r["phone_number"])

    virtual_items: list[dict[str, Any]] = [
        {
            "id": 1001,
            "virtual_phone_number": "74955556677",
            "status": "active",
            "category": "gold",
            "type": "va",
            "activation_date": "2026-01-10 10:00:00",
        },
        {
            "id": 1002,
            "virtual_phone_number": "79017770000",
            "status": "reserved",
            "category": "usual",
            "type": "call_tracking",
            "activation_date": "2026-01-11 10:00:00",
        },
        {
            "id": 1003,
            "virtual_phone_number": "74959990001",
            "status": "cleaning",
            "category": "usual",
            "type": "va",
            "activation_date": "2026-01-01 10:00:00",
        },
    ]

    default_limits = {
        "day_limit": 10000,
        "day_remaining": 9950,
        "day_reset": 36000,
        "minute_limit": 60,
        "minute_remaining": 55,
        "minute_reset": 40,
    }

    def _rpc_err(
        req_id: Any,
        code: int,
        message: str,
        mnemonic: str,
        *,
        field: str | None = None,
        limits: dict[str, Any] | None = None,
    ) -> httpx.Response:
        data: dict[str, Any] = {"mnemonic": mnemonic}
        if field:
            data["field"] = field
        if limits:
            data["metadata"] = {"limits": limits}
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": code, "message": message, "data": data},
            },
        )

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen.append(body)
        req_id = body.get("id")
        method = body.get("method")
        params = body.get("params") or {}

        if ip_blocked:
            return _rpc_err(req_id, -32003, "IP address is not whitelisted", "ip_not_whitelisted")

        if params.get("access_token") != expected_token:
            return _rpc_err(req_id, -32001, "Invalid access token", "access_token_invalid")

        if rate_limit_once and method == "get.available_virtual_numbers" and not state["rate_limited"]:
            state["rate_limited"] = True
            return _rpc_err(
                req_id,
                -32029,
                "Limit exceeded",
                "limit_exceeded",
                limits={
                    "day_limit": 10000,
                    "day_remaining": 9900,
                    "day_reset": 36000,
                    "minute_limit": 60,
                    "minute_remaining": 0,
                    "minute_reset": 0,
                },
            )

        if method == "get.account":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "data": [
                            {
                                "app_id": 4242,
                                "name": "Example Client LLC",
                                "timezone": "Europe/Moscow",
                                "balance": 12500.5,
                                "virtual_balance": 0,
                            }
                        ],
                        "metadata": {"limits": default_limits},
                    },
                },
            )

        if method == "get.available_virtual_numbers":
            limit = int(params.get("limit", 1000))
            offset = int(params.get("offset", 0))
            if reject_limit_over is not None and limit > reject_limit_over:
                return _rpc_err(req_id, -32602, "limit too large", "invalid_parameter_value", field="limit")
            if offset > 100_000:
                return _rpc_err(req_id, -32602, "offset too large", "invalid_parameter_value", field="offset")

            filtered = list(available_items)
            flt = params.get("filter")
            if isinstance(flt, dict):
                if flt.get("field") == "phone_number" and flt.get("operator") == ">":
                    if reject_keyset_filter:
                        return _rpc_err(req_id, -32602, "operator not supported", "filter_prohibited", field="filter")
                    cursor = str(flt.get("value") or "")
                    filtered = [r for r in filtered if r["phone_number"] > cursor]
                elif flt.get("field") == "category" and flt.get("operator") == "=":
                    cat = str(flt.get("value") or "")
                    filtered = [r for r in filtered if r["category"] == cat]

            chunk = filtered[offset : offset + limit]
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "data": chunk,
                        "metadata": {
                            "total_items": len(filtered),
                            "limits": default_limits,
                        },
                    },
                },
            )

        if method == "get.virtual_numbers":
            limit = int(params.get("limit", 1000))
            offset = int(params.get("offset", 0))
            chunk = virtual_items[offset : offset + limit]
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "data": chunk,
                        "metadata": {
                            "total_items": len(virtual_items),
                            "limits": default_limits,
                        },
                    },
                },
            )

        return _rpc_err(req_id, -32601, f"Method not found: {method}", "method_not_found")

    return httpx.MockTransport(handler), seen


def test_normalize_uis_api_url_and_ssrf_guards() -> None:
    assert normalize_uis_api_url(None) == UIS_DEFAULT_URL
    assert normalize_uis_api_url("https://dataapi.example.com") == "https://dataapi.example.com/v2.0"
    assert normalize_uis_api_url("https://dataapi.example.com/v2.0/") == "https://dataapi.example.com/v2.0"

    with pytest.raises(UisConfigError):
        normalize_uis_api_url("http://127.0.0.1:8080/v2.0")
    with pytest.raises(UisConfigError):
        normalize_uis_api_url("http://169.254.169.254/latest")
    with pytest.raises(UisConfigError):
        normalize_uis_api_url("http://localhost/v2.0")
    with pytest.raises(UisConfigError):
        normalize_uis_api_url("https://user:pass@dataapi.example.com/v2.0")


@pytest.mark.asyncio
async def test_uis_client_enforces_strict_read_only_allowlist() -> None:
    transport, seen = _make_mock_uis_transport()
    cfg = UisConfig(
        api_url="https://dataapi.example.com/v2.0",
        access_token="test-uis-token-123",
    )
    async with UisApiClient(cfg, transport=transport) as client:
        for forbidden_method in (
            "enable.virtual_numbers",
            "disable.virtual_numbers",
            "create.customers",
            "update.customers",
            "set.call_processing_rule_is_active",
        ):
            with pytest.raises(UisApiError, match="строго в режиме чтения"):
                await client.rpc_call(forbidden_method, {"virtual_phone_number": "74951112233"})
    assert seen == []


@pytest.mark.asyncio
async def test_uis_connection_check_success_and_errors() -> None:
    transport, _ = _make_mock_uis_transport()
    res = await check_uis_connection(
        {
            "uis_api_url": "https://dataapi.example.com/v2.0",
            "uis_access_token": "test-uis-token-123",
        },
        transport=transport,
    )
    assert res.ok is True
    assert "Example Client LLC" in res.message
    assert "Свободных номеров: 2" in res.message
    assert "подключённых: 3" in res.message
    assert "55/60" in res.message

    # Invalid token
    res_bad = await check_uis_connection(
        {
            "uis_api_url": "https://dataapi.example.com/v2.0",
            "uis_access_token": "wrong-token",
        },
        transport=transport,
    )
    assert res_bad.ok is False
    assert "access_token_invalid" in res_bad.message

    # IP not whitelisted
    transport_ip, _ = _make_mock_uis_transport(ip_blocked=True)
    res_ip = await check_uis_connection(
        {
            "uis_api_url": "https://dataapi.example.com/v2.0",
            "uis_access_token": "test-uis-token-123",
        },
        transport=transport_ip,
    )
    assert res_ip.ok is False
    assert "ip_not_whitelisted" in res_ip.message


@pytest.mark.asyncio
async def test_uis_provider_offset_pagination_rate_limit_and_status_filter() -> None:
    transport, seen = _make_mock_uis_transport(
        reject_limit_over=500,
        rate_limit_once=True,
        extra_available_count=1100,  # total = 1102 -> 3 pages at limit=500 via offset
    )
    provider = UisProvider(transport=transport, rate_limit_wait_cap=0.01)

    async def _noop_progress(_p: str, _r: int | None, _d: str | None) -> None:
        return None

    session, details = await provider.open_session(
        {
            "uis_api_url": "https://dataapi.example.com/v2.0",
            "uis_access_token": "test-uis-token-123",
        },
        _noop_progress,
    )
    try:
        assert "Example Client LLC" in details

        free_res = await provider.fetch_free_numbers(session, _noop_progress)
        by_num = {it.full_number: it for it in free_res.items}
        assert len(by_num) == 1102
        assert by_num["74951112233"].purchase_price == Decimal("2000.00")
        assert by_num["74951112233"].monthly_fee == Decimal("500.00")
        # Strictly monthly_charge (0.00), must NOT substitute min_charge (900)
        assert by_num["79017770000"].purchase_price == Decimal("300.00")
        assert by_num["79017770000"].monthly_fee == Decimal("0.00")
        assert "offset" in free_res.details

        # Verify direct offset pagination with NO wasted keyset (`phone_number >`) probe request
        avail_calls = [c for c in seen if c["method"] == "get.available_virtual_numbers"]
        assert not any(
            isinstance(c["params"].get("filter"), dict)
            and c["params"]["filter"].get("field") == "phone_number"
            and c["params"]["filter"].get("operator") == ">"
            for c in avail_calls
        )
        ok_offsets = [
            c["params"].get("offset", 0)
            for c in avail_calls
            if c["params"].get("limit") == 500
        ]
        assert ok_offsets == [0, 500, 1000]

        purch_res = await provider.fetch_purchased_numbers(session, _noop_progress)
        p_by_num = {it.full_number: it for it in purch_res.items}
        # active + reserved included, cleaning excluded
        assert set(p_by_num.keys()) == {"74955556677", "79017770000"}
        assert p_by_num["74955556677"].purchase_price is None
        assert p_by_num["74955556677"].monthly_fee is None
        assert "пропущено: cleaning=1" in purch_res.details

        # Strict read-only verification: every RPC method called starts with get.
        assert all(str(c["method"]).startswith("get.") for c in seen)
    finally:
        await provider.close_session(session)


@pytest.mark.asyncio
async def test_uis_provider_category_shards_when_total_exceeds_offset_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("blocks.numbering.providers.uis._MAX_OFFSET", 500)
    transport, seen = _make_mock_uis_transport(
        reject_limit_over=500,
        extra_available_count=1100,  # total = 1102 > _MAX_OFFSET (500) + eff_limit (500)
    )
    provider = UisProvider(transport=transport, rate_limit_wait_cap=0.01)

    async def _noop_progress(_p: str, _r: int | None, _d: str | None) -> None:
        return None

    session, _ = await provider.open_session(
        {
            "uis_api_url": "https://dataapi.example.com/v2.0",
            "uis_access_token": "test-uis-token-123",
        },
        _noop_progress,
    )
    try:
        free_res = await provider.fetch_free_numbers(session, _noop_progress)
        assert "category-shards" in free_res.details
        # In the synthetic dataset, 1 item is 'gold' and 1101 are 'usual' (1000 reachable at _MAX_OFFSET=500, limit=500).
        # Verify shards were queried cleanly with category filters and never exceeded _MAX_OFFSET.
        avail_calls = [c for c in seen if c["method"] == "get.available_virtual_numbers"]
        assert all(int(c["params"].get("offset", 0)) <= 500 for c in avail_calls)
        shard_cats = {
            c["params"]["filter"]["value"]
            for c in avail_calls
            if isinstance(c["params"].get("filter"), dict)
            and c["params"]["filter"].get("field") == "category"
        }
        assert shard_cats == {"usual", "bronze", "silver", "gold"}
        assert "74951112233" in {it.full_number for it in free_res.items}
    finally:
        await provider.close_session(session)


@pytest.mark.asyncio
async def test_numbering_multi_provider_runexis_and_uis_isolation_and_per_source_actions(
    numbering_app: tuple[AsyncClient, Any],
) -> None:
    client, app = numbering_app
    pool = app.state.db.require_pool()

    await save_group_settings(
        pool,
        app.state.registry.get_group_settings(NUMBERING_GROUP_ID),
        {
            "runexis_enabled": True,
            "runexis_api_url": "https://didapi.example.com",
            "runexis_email": "partner@example.com",
            "runexis_password": "secret-pass",
            "uis_enabled": True,
            "uis_api_url": "https://dataapi.example.com/v2.0",
            "uis_access_token": "test-uis-token-123",
        },
    )

    runexis_transport, _ = _make_mock_runexis_transport()
    uis_transport, _ = _make_mock_uis_transport()
    providers = (
        RunexisProvider(transport=runexis_transport),
        UisProvider(transport=uis_transport, rate_limit_wait_cap=0.01),
    )

    # 1. Sync ONLY UIS (both free and purchased) -> Runexis stages remain idle/untouched
    uis_only_res = await run_numbering_sync(
        pool,
        scope="all",
        providers=providers,
        provider_ids=(UIS_PROVIDER_ID,),
    )
    assert uis_only_res["errors"] == []
    assert uis_only_res["free_total"] == 2
    assert uis_only_res["purchased_total"] == 2

    uis_free_q = await client.post(
        f"/api/blocks/{NUMBERING_FREE_BLOCK_ID}/rows",
        json={"filters": {"source": {"values": [UIS_PROVIDER_LABEL]}}},
    )
    assert uis_free_q.status_code == 200
    uis_free_rows = {r["local_number"]: r for r in uis_free_q.json()["rows"]}
    assert set(uis_free_rows.keys()) == {"111-22-33", "777-00-00"}
    assert uis_free_rows["111-22-33"]["city"] == "Москва"
    assert uis_free_rows["111-22-33"]["mask_type"] == "Золотой"
    assert uis_free_rows["111-22-33"]["operator"] == "ООО Тест Телеком"
    assert float(uis_free_rows["111-22-33"]["purchase_price"]) == 2000.0
    assert float(uis_free_rows["111-22-33"]["monthly_fee"]) == 500.0

    # 2. Sync ONLY Runexis -> UIS rows stay intact, same phone numbers coexist under different sources
    runexis_only_res = await run_numbering_sync(
        pool,
        scope="all",
        providers=providers,
        provider_ids=("runexis",),
    )
    assert runexis_only_res["errors"] == []
    assert runexis_only_res["free_total"] == 4  # 2 UIS + 2 Runexis
    assert runexis_only_res["purchased_total"] == 3  # 2 UIS + 1 Runexis

    # 3. Re-enrich updates stage counters independently per provider
    await reenrich_all_numbering_tables(pool, providers=providers)
    stages_q = await client.post(f"/api/blocks/{NUMBERING_SYNC_BLOCK_ID}/rows", json={})
    stages_by_id = {r["stage_id"]: r for r in stages_q.json()["rows"]}
    assert stages_by_id["runexis:03_free_enrich"]["rows_loaded"] == 2
    assert stages_by_id["uis:03_free_enrich"]["rows_loaded"] == 2
    assert stages_by_id["runexis:05_purchased_enrich"]["rows_loaded"] == 1
    assert stages_by_id["uis:05_purchased_enrich"]["rows_loaded"] == 2

    # 4. Per-provider action endpoints enqueue deduplicated worker commands
    for block_id in (NUMBERING_SYNC_BLOCK_ID, NUMBERING_FREE_BLOCK_ID, NUMBERING_PURCHASED_BLOCK_ID):
        r1 = await client.post(f"/api/blocks/{block_id}/actions/sync_provider_uis", json={})
        assert r1.status_code == 200
        body1 = r1.json()
        assert body1["mode"] == "worker"
        assert body1["deduplicated"] is False

        r2 = await client.post(f"/api/blocks/{block_id}/actions/sync_provider_uis", json={})
        assert r2.status_code == 200
        body2 = r2.json()
        assert body2["command_id"] == body1["command_id"]
        assert body2["deduplicated"] is True


def _make_mock_mcn_transport(
    *,
    expected_token: str = "test-mcn-bearer-token",
    vpbx_settings_status: int = 200,
    forbid_vpbx: bool = False,
    reject_shop_limit_over: int | None = None,
    cap_shop_page_size: int | None = None,
    reject_vpbx_limit_over: int | None = None,
    rate_limit_once: bool = False,
    extra_showcase_count: int = 0,
    extra_purchased_count: int = 0,
) -> tuple[httpx.MockTransport, list[tuple[str, str, dict[str, str]]]]:
    """Synthetic MCN Telecom (Shop + VPBX) mock transport using example.com hosts and dummy numbers."""
    seen: list[tuple[str, str, dict[str, str]]] = []
    state = {"rate_limited": False}

    showcase_items: list[dict[str, Any]] = [
        {
            "number": 74951112233,
            "voip_number": 74951112233,
            "beauty_level": 2,
            "price": 1800,
            "currency": "RUB",
            "origin_price": 1800,
            "origin_currency": "RUB",
            "price2": 1800,
            "region": 99,
            "city_id": 1,
            "ndc_type_id": 1,
            "country_prefix": 7,
            "ndc": 495,
            "number_subscriber": "1112233",
            "common_ndc": "495",
            "common_number_subscriber": "1112233",
            "did_group_id": 10,
            "default_tariff": {
                "name": "Базовый городской",
                "tariff_period_id": 1,
                "price_setup": 250,
                "price_per_period": 390,
                "price_min": 0,
                "cost_per_period": 390,
                "lines": 2,
                "line_price": 0,
                "call_price_mobile": 2,
                "call_price_local": 1,
            },
            "calls_per_month": {},
            "source": "mcn",
            "hasWord": False,
            "isVerified": True,
            "contragentId": 1,
            "numberAddressCountryRule": {},
        },
        {
            "number": 79017770000,
            "voip_number": 79017770000,
            "beauty_level": 0,
            "price": None,
            "currency": "RUB",
            "origin_price": 0,
            "origin_currency": "RUB",
            "price2": 0,
            "region": 99,
            "city_id": 1,
            "ndc_type_id": 2,
            "country_prefix": 7,
            "ndc": 901,
            "number_subscriber": "7770000",
            "common_ndc": "901",
            "common_number_subscriber": "7770000",
            "did_group_id": 11,
            "default_tariff": {
                "name": "Мобильный",
                "tariff_period_id": 1,
                "price_setup": 400,
                "price_per_period": None,
                "price_min": 100,
                "cost_per_period": 290.5,
                "lines": 1,
                "line_price": 0,
                "call_price_mobile": 2,
                "call_price_local": 1,
            },
            "calls_per_month": {},
            "source": "mcn",
            "hasWord": False,
            "isVerified": True,
            "contragentId": 1,
            "numberAddressCountryRule": {},
        },
        {
            # Non-RU number should be ignored by Russian showcase parser
            "number": 493012345678,
            "voip_number": 493012345678,
            "price": 500,
            "default_tariff": {"price_setup": 0, "price_per_period": 200},
        },
    ]
    for i in range(extra_showcase_count):
        num_int = 74952000000 + i
        showcase_items.append(
            {
                "number": num_int,
                "voip_number": num_int,
                "price": 100,
                "currency": "RUB",
                "default_tariff": {
                    "price_setup": 0,
                    "price_per_period": 150,
                    "cost_per_period": 150,
                },
            }
        )

    purchased_items: list[dict[str, Any]] = [
        {
            "id": "did-1",
            "accountId": 98765,
            "did": "74955556677",
            "didFormatted": "+7 (495) 555-66-77",
            "callLines": 2,
            "enabled": True,
            "type": "common",
            "ndcTypeId": 1,
            "countryName": "Россия",
            "cityName": "Москва",
            "alpha3": "RUS",
            "enabledAt": "2026-01-10T10:00:00Z",
            "disabledAt": None,
        },
        {
            # Disabled -> must be excluded
            "id": "did-2",
            "accountId": 98765,
            "did": "74950000001",
            "enabled": False,
            "type": "common",
            "alpha3": "RUS",
            "disabledAt": None,
        },
        {
            # Has disabledAt timestamp -> must be excluded
            "id": "did-3",
            "accountId": 98765,
            "did": "74950000002",
            "enabled": True,
            "type": "common",
            "alpha3": "RUS",
            "disabledAt": "2026-02-01T00:00:00Z",
        },
    ]
    for i in range(extra_purchased_count):
        purchased_items.append(
            {
                "id": f"did-extra-{i}",
                "accountId": 98765,
                "did": f"7495300{i:04d}",
                "enabled": True,
                "type": "common",
                "alpha3": "RUS",
                "disabledAt": None,
            }
        )

    def handler(request: httpx.Request) -> httpx.Response:
        params_dict = dict(request.url.params)
        seen.append((request.method, f"{request.url.host}{request.url.path}", params_dict))
        auth_header = request.headers.get("Authorization") or ""

        if request.url.host == "vpbx.example.com":
            if forbid_vpbx:
                return httpx.Response(403, json={"message": "IP not in whitelist"})
            if auth_header != f"Bearer {expected_token}":
                return httpx.Response(401, json={"message": "Unauthorized"})

            if request.url.path == "/api/protected/vpbx/settings":
                if vpbx_settings_status != 200:
                    return httpx.Response(vpbx_settings_status, json={"message": "Entity not found"})
                return httpx.Response(
                    200,
                    json={
                        "data": [{"id": 101, "accountId": 98765, "name": "Main VPBX", "enabled": True}],
                        "limit": 1,
                        "offset": 0,
                        "totalCount": 1,
                    },
                )

            if request.url.path == "/api/protected/phone/composite-dids":
                limit = int(params_dict.get("limit", 100))
                offset = int(params_dict.get("offset", 0))
                if reject_vpbx_limit_over is not None and limit > reject_vpbx_limit_over:
                    return httpx.Response(400, json={"message": "limit too large"})
                chunk = purchased_items[offset : offset + limit]
                return httpx.Response(
                    200,
                    json={
                        "data": chunk,
                        "limit": limit,
                        "offset": offset,
                        "totalCount": len(purchased_items),
                    },
                )

        if request.url.host == "shop.example.com":
            if request.url.path == "/api/protected/showcase/countries":
                return httpx.Response(
                    200,
                    json={
                        "defaultCountryCode": 643,
                        "defaultCurrency": "RUB",
                        "defaultNdcType": 1,
                        "countries": [
                            # Kazakhstan appears first with country_prefix=7 to verify RUS is selected!
                            {
                                "country_code": 398,
                                "country_title": "Kazakhstan",
                                "country_rus": "Казахстан",
                                "country_prefix": 7,
                                "country_alpha_3": "KAZ",
                            },
                            {
                                "country_code": 643,
                                "country_title": "Russia",
                                "country_rus": "Россия",
                                "country_prefix": 7,
                                "country_alpha_3": "RUS",
                            },
                        ],
                    },
                )

            if request.url.path == "/api/protected/showcase/numbers":
                if rate_limit_once and not state["rate_limited"]:
                    state["rate_limited"] = True
                    return httpx.Response(429, headers={"Retry-After": "0"}, json={"message": "Too Many Requests"})
                if int(params_dict.get("countryCode", 0)) != 643:
                    return httpx.Response(200, json={"totalNumbers": 0, "numbers": []})
                req_limit = int(params_dict.get("limitPerPage", 25))
                if reject_shop_limit_over is not None and req_limit > reject_shop_limit_over:
                    return httpx.Response(400, json={"message": "limitPerPage exceeds maximum"})
                eff_limit = min(req_limit, cap_shop_page_size) if cap_shop_page_size else req_limit
                page = max(1, int(params_dict.get("pageNumber", 1)))
                start = (page - 1) * eff_limit
                chunk = showcase_items[start : start + eff_limit]
                return httpx.Response(
                    200,
                    json={
                        "totalNumbers": len(showcase_items),
                        "numbers": chunk,
                    },
                )

        return httpx.Response(404, json={"message": "Not found"})

    return httpx.MockTransport(handler), seen


def test_normalize_mcn_base_url_and_ssrf_guards() -> None:
    assert normalize_mcn_base_url(None, default_url=MCN_SHOP_DEFAULT_URL) == MCN_SHOP_DEFAULT_URL
    assert normalize_mcn_base_url(None, default_url=MCN_VPBX_DEFAULT_URL) == MCN_VPBX_DEFAULT_URL
    assert (
        normalize_mcn_base_url("https://shop.example.com/api/protected/", default_url=MCN_SHOP_DEFAULT_URL)
        == "https://shop.example.com"
    )
    assert (
        normalize_mcn_base_url(
            "https://vpbx.example.com/api/protected/swagger",
            default_url=MCN_VPBX_DEFAULT_URL,
        )
        == "https://vpbx.example.com"
    )

    cfg = build_mcn_config(
        {
            "mcn_shop_api_url": "https://shop.example.com",
            "mcn_vpbx_api_url": "https://vpbx.example.com",
            "mcn_api_token": "Bearer my-secret-token",
        }
    )
    assert cfg.api_token == "my-secret-token"

    for bad_url in (
        "http://127.0.0.1:8080",
        "http://169.254.169.254/latest",
        "http://localhost",
        "https://user:pass@shop.example.com",
    ):
        with pytest.raises(McnConfigError):
            normalize_mcn_base_url(bad_url, default_url=MCN_SHOP_DEFAULT_URL)


@pytest.mark.asyncio
async def test_mcn_client_enforces_strict_read_only_allowlist() -> None:
    transport, seen = _make_mock_mcn_transport()
    cfg = McnConfig(
        shop_api_url="https://shop.example.com",
        vpbx_api_url="https://vpbx.example.com",
        api_token="test-mcn-bearer-token",
    )
    async with McnApiClient(cfg, transport=transport) as client:
        for method_name in ("post", "put", "patch", "delete"):
            assert not hasattr(client, method_name)

        for bad_shop_path in ("/api/protected/checkout/v2", "/api/protected/cart", "/api/protected/simcard"):
            with pytest.raises(McnApiError, match="строго в режиме чтения"):
                await client.shop_get(bad_shop_path)

        for bad_vpbx_path in (
            "/api/protected/phone/composite-dids/123",
            "/api/protected/calls/vpbx/outbound",
        ):
            with pytest.raises(McnApiError, match="строго в режиме чтения"):
                await client.vpbx_get(bad_vpbx_path)
    assert seen == []


@pytest.mark.asyncio
async def test_mcn_connection_check_success_fallback_and_errors() -> None:
    base_settings = {
        "mcn_shop_api_url": "https://shop.example.com",
        "mcn_vpbx_api_url": "https://vpbx.example.com",
        "mcn_api_token": "test-mcn-bearer-token",
    }

    transport, _ = _make_mock_mcn_transport()
    res = await check_mcn_connection(base_settings, transport=transport)
    assert res.ok is True
    assert "98765" in res.message
    assert "Свободных номеров (РФ): 3" in res.message
    assert "подключённых (всего в договоре): 3" in res.message
    assert res.details["ru_country_code"] == 643

    # Account without VPBX (404 on vpbx/settings) still succeeds via composite-dids
    transport_no_vpbx, _ = _make_mock_mcn_transport(vpbx_settings_status=404)
    res_no_vpbx = await check_mcn_connection(base_settings, transport=transport_no_vpbx)
    assert res_no_vpbx.ok is True
    assert res_no_vpbx.details["account_id"] == 98765

    # Invalid token -> 401
    res_401 = await check_mcn_connection(
        {**base_settings, "mcn_api_token": "wrong-token"},
        transport=transport,
    )
    assert res_401.ok is False
    assert "HTTP 401" in res_401.message

    # IP whitelist / forbidden -> 403
    transport_403, _ = _make_mock_mcn_transport(forbid_vpbx=True)
    res_403 = await check_mcn_connection(base_settings, transport=transport_403)
    assert res_403.ok is False
    assert "HTTP 403" in res_403.message


@pytest.mark.asyncio
async def test_mcn_provider_pagination_prices_and_active_only_filter() -> None:
    transport, seen = _make_mock_mcn_transport(
        reject_shop_limit_over=100,
        cap_shop_page_size=50,
        reject_vpbx_limit_over=100,
        rate_limit_once=True,
        extra_showcase_count=120,  # 123 total in mock (122 RU + 1 non-RU) -> 3 pages of 50
        extra_purchased_count=110,  # 113 total (111 active + 2 inactive) -> 2 pages of 100
    )
    provider = McnProvider(transport=transport, rate_limit_wait_cap=0.01)

    async def _noop_progress(_p: str, _r: int | None, _d: str | None) -> None:
        return None

    session, details = await provider.open_session(
        {
            "mcn_shop_api_url": "https://shop.example.com",
            "mcn_vpbx_api_url": "https://vpbx.example.com",
            "mcn_api_token": "test-mcn-bearer-token",
        },
        _noop_progress,
    )
    try:
        assert session.ru_country_code == 643
        assert "countryCode=643" in details

        free_res = await provider.fetch_free_numbers(session, _noop_progress)
        by_num = {it.full_number: it for it in free_res.items}
        assert len(by_num) == 122  # 2 base RU + 120 extra RU (non-RU 4930... skipped)
        assert by_num["74951112233"].purchase_price == Decimal("1800.00")
        assert by_num["74951112233"].monthly_fee == Decimal("390.00")
        # Fallback when price is None -> price_setup (400), price_per_period is None -> cost_per_period (290.50)
        assert by_num["79017770000"].purchase_price == Decimal("400.00")
        assert by_num["79017770000"].monthly_fee == Decimal("290.50")
        assert "пропущено (не РФ): 1" in free_res.details

        purch_res = await provider.fetch_purchased_numbers(session, _noop_progress)
        p_by_num = {it.full_number: it for it in purch_res.items}
        assert len(p_by_num) == 111  # 1 base active + 110 extra active (disabled + disabledAt excluded)
        assert "74955556677" in p_by_num
        assert "74950000001" not in p_by_num
        assert "74950000002" not in p_by_num
        assert p_by_num["74955556677"].purchase_price is None
        assert p_by_num["74955556677"].monthly_fee is None
        assert "disabled=1" in purch_res.details
        assert "disabled_at=1" in purch_res.details

        # Strict read-only verification: every single HTTP request is GET
        assert all(method == "GET" for method, _url, _params in seen)
        # Purchased calls pass type=common & isShowAllConnectedContractPhones=true
        did_calls = [p for _m, url, p in seen if url.endswith("/api/protected/phone/composite-dids")]
        assert did_calls
        assert all(
            c.get("type") == "common" and c.get("isShowAllConnectedContractPhones") == "true"
            for c in did_calls
        )
    finally:
        await provider.close_session(session)


@pytest.mark.asyncio
async def test_numbering_multi_provider_mcn_isolation_and_per_source_actions(
    numbering_app: tuple[AsyncClient, Any],
) -> None:
    client, app = numbering_app
    pool = app.state.db.require_pool()

    await save_group_settings(
        pool,
        app.state.registry.get_group_settings(NUMBERING_GROUP_ID),
        {
            "runexis_enabled": True,
            "runexis_api_url": "https://didapi.example.com",
            "runexis_email": "partner@example.com",
            "runexis_password": "secret-pass",
            "uis_enabled": True,
            "uis_api_url": "https://dataapi.example.com/v2.0",
            "uis_access_token": "test-uis-token-123",
            "mcn_enabled": True,
            "mcn_shop_api_url": "https://shop.example.com",
            "mcn_vpbx_api_url": "https://vpbx.example.com",
            "mcn_api_token": "test-mcn-bearer-token",
        },
    )

    runexis_transport, _ = _make_mock_runexis_transport()
    uis_transport, _ = _make_mock_uis_transport()
    mcn_transport, _ = _make_mock_mcn_transport()
    providers = (
        RunexisProvider(transport=runexis_transport),
        UisProvider(transport=uis_transport, rate_limit_wait_cap=0.01),
        McnProvider(transport=mcn_transport, rate_limit_wait_cap=0.01),
    )

    # 1. Sync ONLY MCN Telecom -> Runexis and UIS stay untouched
    mcn_only_res = await run_numbering_sync(
        pool,
        scope="all",
        providers=providers,
        provider_ids=(MCN_PROVIDER_ID,),
    )
    assert mcn_only_res["errors"] == []
    assert mcn_only_res["free_total"] == 2
    assert mcn_only_res["purchased_total"] == 1

    mcn_free_q = await client.post(
        f"/api/blocks/{NUMBERING_FREE_BLOCK_ID}/rows",
        json={"filters": {"source": {"values": [MCN_PROVIDER_LABEL]}}},
    )
    assert mcn_free_q.status_code == 200
    mcn_free_rows = {r["local_number"]: r for r in mcn_free_q.json()["rows"]}
    assert set(mcn_free_rows.keys()) == {"111-22-33", "777-00-00"}
    assert mcn_free_rows["111-22-33"]["city"] == "Москва"
    assert mcn_free_rows["111-22-33"]["mask_type"] == "Золотой"
    assert mcn_free_rows["111-22-33"]["operator"] == "ООО Тест Телеком"
    assert float(mcn_free_rows["111-22-33"]["purchase_price"]) == 1800.0
    assert float(mcn_free_rows["111-22-33"]["monthly_fee"]) == 390.0

    # 2. Sync ONLY UIS -> MCN Telecom rows stay intact
    uis_res = await run_numbering_sync(
        pool,
        scope="all",
        providers=providers,
        provider_ids=(UIS_PROVIDER_ID,),
    )
    assert uis_res["errors"] == []
    assert uis_res["free_total"] == 4  # 2 MCN + 2 UIS
    assert uis_res["purchased_total"] == 3  # 1 MCN + 2 UIS

    # 3. Re-enrich updates stage counters independently for all 3 providers
    await reenrich_all_numbering_tables(pool, providers=providers)
    stages_q = await client.post(f"/api/blocks/{NUMBERING_SYNC_BLOCK_ID}/rows", json={})
    stages_by_id = {r["stage_id"]: r for r in stages_q.json()["rows"]}
    assert stages_by_id["mcn:03_free_enrich"]["rows_loaded"] == 2
    assert stages_by_id["mcn:05_purchased_enrich"]["rows_loaded"] == 1
    assert stages_by_id["uis:03_free_enrich"]["rows_loaded"] == 2

    # 4. Per-provider action endpoint works and deduplicates across all 3 numbering blocks
    for block_id in (NUMBERING_SYNC_BLOCK_ID, NUMBERING_FREE_BLOCK_ID, NUMBERING_PURCHASED_BLOCK_ID):
        r1 = await client.post(f"/api/blocks/{block_id}/actions/sync_provider_mcn", json={})
        assert r1.status_code == 200
        body1 = r1.json()
        assert body1["mode"] == "worker"
        assert body1["deduplicated"] is False

        r2 = await client.post(f"/api/blocks/{block_id}/actions/sync_provider_mcn", json={})
        assert r2.status_code == 200
        body2 = r2.json()
        assert body2["command_id"] == body1["command_id"]
        assert body2["deduplicated"] is True


@pytest.mark.asyncio
async def test_mcn_provider_default_limits_and_concurrent_pagination() -> None:
    """Verify MCN starts showcase at 2000/page, composite-dids at 200, and paginates pages 2..N concurrently."""
    transport, seen = _make_mock_mcn_transport(
        cap_shop_page_size=25,
        extra_showcase_count=100,  # 103 total (102 RU + 1 non-RU) -> 5 pages of 25
    )
    provider = McnProvider(transport=transport, rate_limit_wait_cap=0.01, shop_concurrency=2)

    progress_events: list[tuple[str, int | None]] = []

    async def _track_progress(p: str, rows: int | None, _d: str | None) -> None:
        progress_events.append((p, rows))

    session, _ = await provider.open_session(
        {
            "mcn_shop_api_url": "https://shop.example.com",
            "mcn_vpbx_api_url": "https://vpbx.example.com",
            "mcn_api_token": "test-mcn-bearer-token",
        },
        _track_progress,
    )
    try:
        free_res = await provider.fetch_free_numbers(session, _track_progress)
        assert len(free_res.items) == 102
        assert "25/стр." in free_res.details

        purch_res = await provider.fetch_purchased_numbers(session, _track_progress)
        assert len(purch_res.items) == 1

        # First showcase request uses 2000/page; subsequent pages align to server cap (25)
        shop_calls = [p for _m, url, p in seen if url.endswith("/api/protected/showcase/numbers")]
        assert shop_calls[0]["limitPerPage"] == "2000"
        assert shop_calls[0]["pageNumber"] == "1"
        assert sorted(int(c["pageNumber"]) for c in shop_calls[1:]) == [2, 3, 4, 5]
        assert all(c["limitPerPage"] == "25" for c in shop_calls[1:])

        # Purchased request starts at limit=200 (never sends rejected limit=500)
        did_calls = [p for _m, url, p in seen if url.endswith("/api/protected/phone/composite-dids")]
        assert len(did_calls) == 1
        assert did_calls[0]["limit"] == "200"

        # Strict read-only GET invariant
        assert all(method == "GET" for method, _url, _params in seen)
    finally:
        await provider.close_session(session)


def _make_mock_exolve_transport(
    *,
    expected_token: str = "test-exolve-api-key",
    forbid_all: bool = False,
    reject_free_limit_over: int | None = None,
    cap_free_page_size: int | None = None,
    max_free_offset: int | None = None,
    hard_cap_first_page_size: int | None = None,
    reject_purchased_limit_over: int | None = None,
    include_extra_reference_types: bool = False,
    price_not_found_category_id: int | None = None,
    rate_limit_once: bool = False,
    extra_def_count: int = 0,
    extra_purchased_count: int = 0,
) -> tuple[httpx.MockTransport, list[tuple[str, str, dict[str, Any]]]]:
    seen: list[tuple[str, str, dict[str, Any]]] = []
    rate_limited = {"done": False}

    def_rows: list[dict[str, Any]] = [
        {
            "number_code": "79017770000",
            "type_name": "DEF",
            "region_id": 10230,
            "region_name": "Moscow",
            "category_name": "REGULAR",
            "category_id": 10000,
            "subscription_fee": 150,
            "install_fee": 590,
            "number_options": {"incoming_calls": True, "outgoing_calls": True},
        },
        # Non-RU number should be skipped cleanly
        {
            "number_code": "49301234567",
            "type_name": "DEF",
            "region_id": 10230,
            "region_name": "Moscow",
            "category_name": "REGULAR",
            "category_id": 10000,
            "subscription_fee": 200,
            "install_fee": 300,
        },
    ]
    for i in range(extra_def_count):
        cat_id = 10000 if i < (extra_def_count // 2) else 10010
        def_rows.append(
            {
                "number_code": f"7901{3000000 + i:07d}",
                "type_name": "DEF",
                "region_id": 10230,
                "region_name": "Moscow",
                "category_name": "REGULAR" if cat_id == 10000 else "BRONZE",
                "category_id": cat_id,
                "subscription_fee": 150,
                "install_fee": 590,
            }
        )

    abc_rows: list[dict[str, Any]] = [
        {
            "number_code": "74951112233",
            "type_name": "ABC",
            "region_id": 10230,
            "region_name": "Moscow",
            "category_name": "GOLD",
            "category_id": 10031,
            "subscription_fee": 390.5,
            "install_fee": 1800,
        }
    ]
    kdu_rows: list[dict[str, Any]] = [
        {
            "number_code": "78005553535",
            "type_name": "KDU",
            "region_id": 10084,
            "region_name": "Russia",
            "category_name": "REGULAR",
            "category_id": 10002,
            "subscription_fee": 1200,
            "install_fee": 0,
        }
    ]
    uan_rows: list[dict[str, Any]] = [
        {
            "number_code": "78043331122",
            "type_name": "UAN",
            "region_id": 10084,
            "region_name": "Russia",
            "category_name": "REGULAR",
            "category_id": 10009,
            "subscription_fee": 400,
            "install_fee": 990,
        }
    ]

    purchased_rows: list[dict[str, Any]] = [
        {
            "application_uuid": "app-uuid-1",
            "application_name": "MainApp",
            "number_name": "74955556677",
            "type_name": "ABC",
            "region_name": "Moscow",
            "subscription_fee": "250.00",
            "install_fee": "990",
            "create_date": "2025-05-28T13:53:26.711071Z",
        },
        {
            "application_uuid": "app-uuid-2",
            "application_name": "OtherApp",
            "number_name": "79018889900",
            "type_name": "DEF",
            "region_name": "St. Petersburg",
            "subscription_fee": 150,
            "install_fee": 590,
            "create_date": "2025-06-01T10:00:00Z",
        },
    ]
    for i in range(extra_purchased_count):
        purchased_rows.append(
            {
                "application_uuid": "app-uuid-1",
                "application_name": "MainApp",
                "number_name": f"7495{4000000 + i:07d}",
                "type_name": "ABC",
                "region_name": "Moscow",
                "subscription_fee": 200,
                "install_fee": 500,
            }
        )

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        try:
            body = json.loads(request.content.decode("utf-8")) if request.content else {}
        except ValueError:
            body = {}
        seen.append((request.method, path, dict(body)))

        if request.headers.get("Authorization") != f"Bearer {expected_token}":
            return httpx.Response(401, json={"message": "Unauthorized"})
        if forbid_all:
            return httpx.Response(403, json={"message": "Forbidden"})

        if path == "/number/reference/v1/GetList":
            types = [
                {"type_id": 1104, "type_name": "DEF"},
                {"type_id": 1105, "type_name": "ABC"},
                {"type_id": 1106, "type_name": "KDU"},
                {"type_id": 1723, "type_name": "UAN"},
            ]
            if include_extra_reference_types:
                types.extend(
                    [
                        {"type_id": 1107, "type_name": "CEN"},
                        {"type_id": 20969792, "type_name": "Other"},
                        {"type_id": 20970099, "type_name": "STAR"},
                    ]
                )
            return httpx.Response(
                200,
                json={
                    "types": types,
                    "categories": [
                        {"category_id": 10000, "type_id": 1104, "type_name": "DEF", "category_name": "REGULAR"},
                        {"category_id": 10010, "type_id": 1104, "type_name": "DEF", "category_name": "BRONZE"},
                        {"category_id": 10031, "type_id": 1105, "type_name": "ABC", "category_name": "GOLD"},
                        {"category_id": 10002, "type_id": 1106, "type_name": "KDU", "category_name": "REGULAR"},
                        {"category_id": 10009, "type_id": 1723, "type_name": "UAN", "category_name": "REGULAR"},
                        {"category_id": 10003, "type_id": 1107, "type_name": "CEN", "category_name": "REGULAR"},
                    ],
                    "regions": [
                        {
                            "project_id": 1,
                            "region_id": 10070,
                            "parent_region_id": None,
                            "region_code": "CEN",
                            "region_name": "Global",
                            "description": "",
                        },
                        {
                            "project_id": 1,
                            "region_id": 10084,
                            "parent_region_id": None,
                            "region_code": "RU",
                            "region_name": "Russia",
                            "description": "Россия",
                        },
                        {
                            "project_id": 1,
                            "region_id": 10230,
                            "parent_region_id": 10084,
                            "region_code": "MOW",
                            "region_name": "Moscow",
                            "description": "Москва",
                        },
                    ],
                },
            )

        if path == "/number/v1/GetFree":
            if rate_limit_once and not rate_limited["done"]:
                rate_limited["done"] = True
                return httpx.Response(429, headers={"Retry-After": "1"}, json={"message": "Too many requests"})

            type_id = body.get("type_id")
            if type_id is None:
                return httpx.Response(400, json={"message": "invalid GetFreeRequest.TypeId: value must be greater than 0"})
            # Mirror real MTS Exolve behavior: Global (10070) triggers HTTP 500 price not found.
            region_id = body.get("region_id")
            category_id = body.get("category_id")
            if region_id == 10070:
                return httpx.Response(500, json={"message": "price not found"})
            if price_not_found_category_id is not None and category_id == price_not_found_category_id:
                return httpx.Response(500, json={"message": "price not found"})
            # Real MTS Exolve silently returns empty list unless BOTH region_id and category_id are provided.
            if region_id is None or category_id is None:
                return httpx.Response(200, json={"numbers": []})

            limit = int(body.get("limit", 100))
            offset = int(body.get("offset", 0))
            if reject_free_limit_over is not None and limit > reject_free_limit_over:
                return httpx.Response(400, json={"message": f"limit must be <= {reject_free_limit_over}"})
            if max_free_offset is not None and offset >= max_free_offset and body.get("mask") is None:
                return httpx.Response(400, json={"message": "offset exceeds maximum"})

            if type_id == 1104:
                source_rows = def_rows
            elif type_id == 1105:
                source_rows = abc_rows
            elif type_id == 1106:
                source_rows = kdu_rows
            elif type_id == 1723:
                source_rows = uan_rows
            else:
                source_rows = []

            source_rows = [
                r
                for r in source_rows
                if r.get("region_id") == region_id and r.get("category_id") == category_id
            ]

            mask = body.get("mask")
            if isinstance(mask, str) and mask:
                if mask.startswith("*"):
                    suffix = mask[1:]
                    source_rows = [r for r in source_rows if str(r.get("number_code", "")).endswith(suffix)]
                elif mask.endswith("*"):
                    prefix = mask[:-1]
                    source_rows = [r for r in source_rows if str(r.get("number_code", "")).startswith(prefix)]
                else:
                    source_rows = [r for r in source_rows if mask in str(r.get("number_code", ""))]

            if hard_cap_first_page_size is not None:
                # Mirror real MTS Exolve 1000-row hard ceiling: offset >= cap returns []
                if offset >= hard_cap_first_page_size:
                    return httpx.Response(200, json={"numbers": []})
                eff_limit = min(limit, hard_cap_first_page_size - offset)
            else:
                eff_limit = min(limit, cap_free_page_size) if cap_free_page_size is not None else limit

            chunk = source_rows[offset : offset + eff_limit]
            return httpx.Response(200, json={"numbers": chunk})

        if path == "/number/customer/v1/GetList":
            limit = int(body.get("limit", 100))
            offset = int(body.get("offset", 0))
            if reject_purchased_limit_over is not None and limit > reject_purchased_limit_over:
                return httpx.Response(400, json={"message": f"limit must be <= {reject_purchased_limit_over}"})

            rows = purchased_rows
            app_uuid = body.get("application_uuid")
            if app_uuid:
                rows = [r for r in rows if r.get("application_uuid") == app_uuid]

            chunk = rows[offset : offset + limit]
            return httpx.Response(200, json={"numbers": chunk, "total": len(rows)})

        return httpx.Response(404, json={"message": "Not found"})

    return httpx.MockTransport(handler), seen


def test_normalize_exolve_base_url_and_ssrf_guards() -> None:
    assert normalize_exolve_base_url(None) == EXOLVE_DEFAULT_URL
    assert (
        normalize_exolve_base_url("https://api.exolve.example/number/v1/GetFree")
        == "https://api.exolve.example"
    )
    assert (
        normalize_exolve_base_url("https://api.exolve.example/number/reference/v1/GetList/")
        == "https://api.exolve.example"
    )

    cfg = build_exolve_config(
        {
            "exolve_api_url": "https://api.exolve.example",
            "exolve_api_token": "Bearer my-exolve-secret",
            "exolve_application_uuid": "  app-uuid-1  ",
        }
    )
    assert cfg.api_token == "my-exolve-secret"
    assert cfg.application_uuid == "app-uuid-1"

    for bad_url in (
        "http://127.0.0.1:8080",
        "http://169.254.169.254/latest",
        "http://localhost",
        "https://user:pass@api.exolve.example",
    ):
        with pytest.raises(ExolveConfigError):
            normalize_exolve_base_url(bad_url)


@pytest.mark.asyncio
async def test_exolve_client_enforces_strict_read_only_allowlist() -> None:
    transport, seen = _make_mock_exolve_transport()
    cfg = ExolveConfig(
        api_url="https://api.exolve.example",
        api_token="test-exolve-api-key",
    )
    async with ExolveApiClient(cfg, transport=transport) as client:
        for method_name in ("get", "post", "put", "patch", "delete"):
            assert not hasattr(client, method_name)

        for forbidden_path in (
            "/number/v1/Lock",
            "/number/v1/Unlock",
            "/number/v1/Buy",
            "/number/v1/Delete",
            "/number/v1/SetCallForwarding",
            "/number/v1/DeleteCallForwarding",
            "/number/v1/SetAmdState",
            "/finance/v1/GetBalance",
        ):
            with pytest.raises(ExolveApiError, match="строго в режиме чтения"):
                await client.post_readonly(forbidden_path, {})
    assert seen == []


@pytest.mark.asyncio
async def test_exolve_connection_check_success_and_errors() -> None:
    base_settings = {
        "exolve_api_url": "https://api.exolve.example",
        "exolve_api_token": "test-exolve-api-key",
    }

    transport, seen = _make_mock_exolve_transport()
    res = await check_exolve_connection(base_settings, transport=transport)
    assert res.ok is True
    assert "типов 4 (DEF, ABC, KDU, UAN)" in res.message
    assert "проба DEF: 1 шт." in res.message
    assert "купленных номеров: 2" in res.message
    assert res.details["free_sample_count"] == 1
    assert res.details["purchased_total"] == 2
    assert {path for _m, path, _b in seen} == {
        "/number/reference/v1/GetList",
        "/number/v1/GetFree",
        "/number/customer/v1/GetList",
    }
    free_probe_call = next(b for _m, p, b in seen if p == "/number/v1/GetFree")
    assert free_probe_call["type_id"] == 1104
    assert free_probe_call["region_id"] == 10230
    assert free_probe_call["category_id"] == 10000

    # With optional application_uuid filter -> sees only 1 purchased number
    transport_app, _ = _make_mock_exolve_transport()
    res_app = await check_exolve_connection(
        {**base_settings, "exolve_application_uuid": "app-uuid-1"},
        transport=transport_app,
    )
    assert res_app.ok is True
    assert res_app.details["purchased_total"] == 1
    assert "app-uuid-1" in res_app.message

    # Invalid token -> 401
    res_401 = await check_exolve_connection(
        {**base_settings, "exolve_api_token": "wrong-key"},
        transport=transport,
    )
    assert res_401.ok is False
    assert "HTTP 401" in res_401.message

    # Forbidden -> 403
    transport_403, _ = _make_mock_exolve_transport(forbid_all=True)
    res_403 = await check_exolve_connection(base_settings, transport=transport_403)
    assert res_403.ok is False
    assert "HTTP 403" in res_403.message


@pytest.mark.asyncio
async def test_exolve_provider_three_filter_slices_mask_sharding_and_prices() -> None:
    transport, seen = _make_mock_exolve_transport(
        reject_free_limit_over=50,
        hard_cap_first_page_size=50,  # Mirrors real Exolve: offset>=cap returns [] -> triggers *0..*9 mask sharding
        reject_purchased_limit_over=50,
        include_extra_reference_types=True,
        price_not_found_category_id=10010,  # Mirrors soft HTTP 500 "price not found" on one slice
        rate_limit_once=True,
        extra_def_count=160,  # 80 in REGULAR (10000) + 1 base RU + 1 non-RU = 82 > 50 cap; 80 in BRONZE (skipped 500)
        extra_purchased_count=65,  # app-uuid-1 has 1 + 65 = 66 purchased rows -> 2 pages of 50
    )
    provider = ExolveProvider(transport=transport, rate_limit_wait_cap=0.01, free_concurrency=4)

    async def _noop_progress(_p: str, _r: int | None, _d: str | None) -> None:
        return None

    session, details = await provider.open_session(
        {
            "exolve_api_url": "https://api.exolve.example",
            "exolve_api_token": "test-exolve-api-key",
            "exolve_application_uuid": "app-uuid-1",
        },
        _noop_progress,
    )
    try:
        assert "типов: 7" in details
        assert "app-uuid-1" in details

        free_res = await provider.fetch_free_numbers(session, _noop_progress)
        by_num = {it.full_number: it for it in free_res.items}
        # 81 RU DEF (REGULAR, recovered across 50-row hard cap via *0..*9 mask shards) + 1 ABC + 1 KDU + 1 UAN = 84
        assert len(by_num) == 84
        assert by_num["74951112233"].purchase_price == Decimal("1800.00")
        assert by_num["74951112233"].monthly_fee == Decimal("390.50")
        assert by_num["79017770000"].purchase_price == Decimal("590.00")
        assert by_num["79017770000"].monthly_fee == Decimal("150.00")
        assert by_num["78005553535"].purchase_price == Decimal("0.00")
        assert by_num["78005553535"].monthly_fee == Decimal("1200.00")
        assert by_num["78043331122"].purchase_price == Decimal("990.00")
        assert by_num["78043331122"].monthly_fee == Decimal("400.00")
        assert "шардов по маске: 10" in free_res.details
        assert "пропущено срезов: 1" in free_res.details
        assert "пропущено (не РФ)" in free_res.details

        purch_res = await provider.fetch_purchased_numbers(session, _noop_progress)
        p_by_num = {it.full_number: it for it in purch_res.items}
        assert len(p_by_num) == 66  # filtered to app-uuid-1; app-uuid-2 excluded
        assert "74955556677" in p_by_num
        assert "79018889900" not in p_by_num
        assert p_by_num["74955556677"].purchase_price == Decimal("990.00")
        assert p_by_num["74955556677"].monthly_fee == Decimal("250.00")

        # Strict read-only invariant: every request is POST to one of the 3 allowed endpoints
        allowed = {
            "/number/reference/v1/GetList",
            "/number/v1/GetFree",
            "/number/customer/v1/GetList",
        }
        assert all(method == "POST" and path in allowed for method, path, _b in seen)

        free_calls = [b for _m, p, b in seen if p == "/number/v1/GetFree"]
        assert free_calls
        # Every GetFree call passes all 3 filters (type_id, region_id, category_id)
        assert all(
            c.get("type_id") is not None and c.get("region_id") is not None and c.get("category_id") is not None
            for c in free_calls
        )
        # Never queries Global region (10070) or non-RU types (CEN=1107, Other, STAR)
        assert all(c.get("region_id") != 10070 for c in free_calls)
        assert all(c.get("type_id") in (1104, 1105, 1106, 1723) for c in free_calls)
        # DEF/ABC use Russian child region (10230), KDU/UAN use Russia (10084)
        assert all(c["region_id"] == 10230 for c in free_calls if c["type_id"] in (1104, 1105))
        assert all(c["region_id"] == 10084 for c in free_calls if c["type_id"] in (1106, 1723))
        # Suffix mask shards *0..*9 were issued for DEF REGULAR
        mask_values = {c["mask"] for c in free_calls if c.get("mask")}
        assert mask_values == {f"*{d}" for d in "0123456789"}
    finally:
        await provider.close_session(session)


@pytest.mark.asyncio
async def test_numbering_multi_provider_exolve_isolation_and_per_source_actions(
    numbering_app: tuple[AsyncClient, Any],
) -> None:
    client, app = numbering_app
    pool = app.state.db.require_pool()

    await save_group_settings(
        pool,
        app.state.registry.get_group_settings(NUMBERING_GROUP_ID),
        {
            "runexis_enabled": True,
            "runexis_api_url": "https://didapi.example.com",
            "runexis_email": "partner@example.com",
            "runexis_password": "secret-pass",
            "uis_enabled": True,
            "uis_api_url": "https://dataapi.example.com/v2.0",
            "uis_access_token": "test-uis-token-123",
            "mcn_enabled": True,
            "mcn_shop_api_url": "https://shop.example.com",
            "mcn_vpbx_api_url": "https://vpbx.example.com",
            "mcn_api_token": "test-mcn-bearer-token",
            "exolve_enabled": True,
            "exolve_api_url": "https://api.exolve.example",
            "exolve_api_token": "test-exolve-api-key",
        },
    )

    runexis_transport, _ = _make_mock_runexis_transport()
    uis_transport, _ = _make_mock_uis_transport()
    mcn_transport, _ = _make_mock_mcn_transport()
    exolve_transport, _ = _make_mock_exolve_transport()
    providers = (
        RunexisProvider(transport=runexis_transport),
        UisProvider(transport=uis_transport, rate_limit_wait_cap=0.01),
        McnProvider(transport=mcn_transport, rate_limit_wait_cap=0.01),
        ExolveProvider(transport=exolve_transport, rate_limit_wait_cap=0.01),
    )

    # 1. Sync ONLY MTS Exolve -> other providers untouched
    exolve_res = await run_numbering_sync(
        pool,
        scope="all",
        providers=providers,
        provider_ids=(EXOLVE_PROVIDER_ID,),
    )
    assert exolve_res["errors"] == []
    assert exolve_res["free_total"] == 4  # DEF + ABC + KDU + UAN
    assert exolve_res["purchased_total"] == 2  # both apps (no application_uuid filter)

    exolve_free_q = await client.post(
        f"/api/blocks/{NUMBERING_FREE_BLOCK_ID}/rows",
        json={"filters": {"source": {"values": [EXOLVE_PROVIDER_LABEL]}}},
    )
    assert exolve_free_q.status_code == 200
    exolve_free_rows = {r["local_number"]: r for r in exolve_free_q.json()["rows"]}
    assert set(exolve_free_rows.keys()) == {"111-22-33", "777-00-00", "555-35-35", "333-11-22"}
    assert exolve_free_rows["111-22-33"]["city"] == "Москва"
    assert exolve_free_rows["111-22-33"]["mask_type"] == "Золотой"
    assert exolve_free_rows["111-22-33"]["operator"] == "ООО Тест Телеком"
    assert float(exolve_free_rows["111-22-33"]["purchase_price"]) == 1800.0
    assert float(exolve_free_rows["111-22-33"]["monthly_fee"]) == 390.5

    exolve_purch_q = await client.post(
        f"/api/blocks/{NUMBERING_PURCHASED_BLOCK_ID}/rows",
        json={"filters": {"source": {"values": [EXOLVE_PROVIDER_LABEL]}}},
    )
    assert exolve_purch_q.status_code == 200
    exolve_purch_rows = {r["local_number"]: r for r in exolve_purch_q.json()["rows"]}
    assert set(exolve_purch_rows.keys()) == {"555-66-77", "888-99-00"}
    assert float(exolve_purch_rows["555-66-77"]["purchase_price"]) == 990.0
    assert float(exolve_purch_rows["555-66-77"]["monthly_fee"]) == 250.0

    # 2. Sync ONLY MCN Telecom -> MTS Exolve rows stay intact
    mcn_res = await run_numbering_sync(
        pool,
        scope="all",
        providers=providers,
        provider_ids=(MCN_PROVIDER_ID,),
    )
    assert mcn_res["errors"] == []
    assert mcn_res["free_total"] == 6  # 4 Exolve + 2 MCN
    assert mcn_res["purchased_total"] == 3  # 2 Exolve + 1 MCN

    # 3. Re-enrich updates stage counters independently
    await reenrich_all_numbering_tables(pool, providers=providers)
    stages_q = await client.post(f"/api/blocks/{NUMBERING_SYNC_BLOCK_ID}/rows", json={})
    stages_by_id = {r["stage_id"]: r for r in stages_q.json()["rows"]}
    assert stages_by_id["exolve:03_free_enrich"]["rows_loaded"] == 4
    assert stages_by_id["exolve:05_purchased_enrich"]["rows_loaded"] == 2
    assert stages_by_id["mcn:03_free_enrich"]["rows_loaded"] == 2

    # 4. Per-provider action endpoint works and deduplicates across all 3 numbering blocks
    for block_id in (NUMBERING_SYNC_BLOCK_ID, NUMBERING_FREE_BLOCK_ID, NUMBERING_PURCHASED_BLOCK_ID):
        r1 = await client.post(f"/api/blocks/{block_id}/actions/sync_provider_exolve", json={})
        assert r1.status_code == 200
        body1 = r1.json()
        assert body1["mode"] == "worker"
        assert body1["deduplicated"] is False

        r2 = await client.post(f"/api/blocks/{block_id}/actions/sync_provider_exolve", json={})
        assert r2.status_code == 200
        body2 = r2.json()
        assert body2["command_id"] == body1["command_id"]
        assert body2["deduplicated"] is True


# ---------------------------------------------------------------------------
# SipOut User API tests
# ---------------------------------------------------------------------------


def _make_mock_sipout_transport(
    *,
    expected_key: str = "test-sipout-secret-key-0123456789",
    forbid_http_403: bool = False,
    cap_unfiltered_free: int | None = None,
    cap_city_free: int | None = None,
    extra_moscow_count: int = 0,
    rate_limit_once: bool = False,
    fail_transport_with_url: bool = False,
) -> tuple[httpx.MockTransport, list[tuple[str, dict[str, str]]]]:
    """Synthetic SipOut User API mock transport using RFC 2606 / example.com test data."""
    seen: list[tuple[str, dict[str, str]]] = []
    state = {"rate_limited": False}

    cities_list = [
        {"id": "41", "name": "Москва", "eng_name": "Moscow", "region_id": "77"},
        {"id": "1073", "name": "DEF Мобильные +СМС", "eng_name": "DEF_SMS", "region_id": "77"},
        {"id": "1074", "name": "Foreign Test City", "eng_name": "Foreign_Test", "region_id": "0"},
    ]
    regions_list = [
        {"id": "77", "name": "Москва", "capital_city": "41", "eng_name": "Moscow", "gmt": "3"},
    ]

    free_rows: list[dict[str, Any]] = [
        {"did": "74951112233", "price": "222", "city_id": "41"},
        {"did": "79017770000", "price": "333.50", "city_id": "1073"},
        {"did": "12125550199", "price": "500", "city_id": "1074"},  # non-RU skipped
    ]
    for i in range(extra_moscow_count):
        free_rows.append(
            {
                "did": f"7495300{i:04d}",
                "price": "299",
                "city_id": "41",
            }
        )

    connected_rows: list[dict[str, Any]] = [
        {
            "did": "74955556677",
            "user_comment": "Test Line 1",
            "order_id": "101",
            "doc_status": "ok",
            "order_doc_required": "1",
            "doc_required": "1",
            "status": "default",
            "city_id": "41",
            "has_sms": "0",
            "sign": True,
        },
        {
            "did": "9018889900",  # 10-digit RU normalized to 79018889900
            "user_comment": "Test Line 2",
            "order_id": "102",
            "doc_status": "ok",
            "order_doc_required": "1",
            "doc_required": "1",
            "status": "ok",
            "city_id": "1073",
            "has_sms": "1",
            "sign": True,
        },
        {
            "did": "442079460000",  # non-RU skipped
            "status": "default",
            "city_id": "1074",
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        seen.append((request.method, params))

        if fail_transport_with_url:
            raise httpx.ConnectError(f"Connection failed to {request.url}")

        if forbid_http_403:
            return httpx.Response(403, json={"result": "bad", "err": "forbidden"})

        if params.get("key") != expected_key:
            return httpx.Response(
                200,
                json={"result": "bad", "err": "wrong_key", "err_text": "Неверный API-ключ"},
            )

        if rate_limit_once and not state["rate_limited"]:
            state["rate_limited"] = True
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"result": "bad"})

        method = params.get("method")
        action = params.get("action")
        if method == "did" and action == "get_cities":
            return httpx.Response(
                200,
                json={"result": "ok", "data": {"cities": cities_list, "regions": regions_list}},
            )

        if method == "did" and action == "free_list":
            rows = list(free_rows)
            city_id = params.get("city_id")
            if city_id:
                rows = [r for r in rows if str(r.get("city_id")) == city_id]
            mask = params.get("mask")
            if mask:
                if mask.startswith("*"):
                    suffix = mask[1:]
                    rows = [r for r in rows if str(r.get("did", "")).endswith(suffix)]
                else:
                    rows = [r for r in rows if mask in str(r.get("did", ""))]

            total_cnt = len(rows)
            if not city_id and not mask and cap_unfiltered_free is not None:
                rows = rows[:cap_unfiltered_free]
            elif city_id and cap_city_free is not None:
                rows = rows[:cap_city_free]

            return httpx.Response(
                200,
                json={"result": "ok", "data": {"cnt": total_cnt, "list": rows}},
            )

        if method == "did" and action == "connected_list":
            return httpx.Response(
                200,
                json={"result": "ok", "data": {"cnt": len(connected_rows), "list": connected_rows}},
            )

        return httpx.Response(404, json={"result": "bad", "err": "unknown_action"})

    return httpx.MockTransport(handler), seen


def test_normalize_sipout_api_url_and_ssrf_guards() -> None:
    assert normalize_sipout_api_url(None) == SIPOUT_DEFAULT_URL
    assert (
        normalize_sipout_api_url("https://lk.sipout.example")
        == "https://lk.sipout.example/userapi/"
    )
    assert (
        normalize_sipout_api_url("https://lk.sipout.example/userapi")
        == "https://lk.sipout.example/userapi/"
    )
    assert (
        normalize_sipout_api_url("https://lk.sipout.example/userapi_doc/")
        == "https://lk.sipout.example/userapi/"
    )

    cfg = build_sipout_config(
        {
            "sipout_api_url": "https://lk.sipout.example/userapi/",
            "sipout_api_key": "  my-sipout-key-123  ",
        }
    )
    assert cfg.api_key == "my-sipout-key-123"
    assert cfg.verify_ssl is True

    with pytest.raises(SipoutConfigError):
        build_sipout_config({"sipout_api_url": "https://lk.sipout.example/userapi/"})

    for bad_url in (
        "http://127.0.0.1:8080/userapi/",
        "http://169.254.169.254/latest",
        "http://localhost/userapi/",
        "https://user:pass@lk.sipout.example/userapi/",
        "https://lk.sipout.example/userapi/?key=secret123",
    ):
        with pytest.raises(SipoutConfigError):
            normalize_sipout_api_url(bad_url)


@pytest.mark.asyncio
async def test_sipout_client_enforces_strict_read_only_allowlist_and_redacts_key() -> None:
    secret_key = "ultra-secret-sipout-key-999999"
    transport, seen = _make_mock_sipout_transport(expected_key=secret_key)
    cfg = SipoutConfig(api_url="https://lk.sipout.example/userapi/", api_key=secret_key)

    async with SipoutApiClient(cfg, transport=transport) as client:
        for method_name in ("get", "post", "put", "patch", "delete"):
            assert not hasattr(client, method_name)

        for forbidden_method, forbidden_action in (
            ("did", "connect"),
            ("did", "switch_off"),
            ("peer", "new"),
            ("peer", "edit"),
            ("peer", "remove"),
            ("ai", "add"),
            ("balance", "get"),
        ):
            with pytest.raises(SipoutApiError, match="строго в режиме чтения"):
                await client.get_readonly(forbidden_method, forbidden_action)
    assert seen == []

    # Network error containing full request URL MUST NOT leak the API key
    fail_transport, _ = _make_mock_sipout_transport(
        expected_key=secret_key,
        fail_transport_with_url=True,
    )
    async with SipoutApiClient(cfg, transport=fail_transport, rate_limit_wait_cap=0.0) as client:
        with pytest.raises(SipoutApiError) as exc_info:
            await client.get_readonly("did", "get_cities")
        assert secret_key not in str(exc_info.value)
        assert "key=***" in str(exc_info.value)


@pytest.mark.asyncio
async def test_sipout_connection_check_success_and_errors() -> None:
    base_settings = {
        "sipout_api_url": "https://lk.sipout.example/userapi/",
        "sipout_api_key": "test-sipout-secret-key-0123456789",
    }

    transport, seen = _make_mock_sipout_transport(extra_moscow_count=120)
    res = await check_sipout_connection(base_settings, transport=transport)
    assert res.ok is True
    assert "городов/категорий 3 (РФ: 2)" in res.message
    assert "проба Москва, маска *00: 2 шт." in res.message
    assert "подключённых номеров: 3" in res.message
    assert res.details["free_probe_city"] == "41"
    assert res.details["free_sample_count"] == 2
    assert res.details["connected_total"] == 3
    assert all(m == "GET" for m, _p in seen)
    assert {(p["method"], p["action"]) for _m, p in seen} == {
        ("did", "get_cities"),
        ("did", "free_list"),
        ("did", "connected_list"),
    }
    free_probe = next(p for _m, p in seen if p["action"] == "free_list")
    assert free_probe["city_id"] == "41"
    assert free_probe["mask"] == "*00"

    # Wrong API key -> result=bad
    res_bad = await check_sipout_connection(
        {**base_settings, "sipout_api_key": "wrong-key-value"},
        transport=transport,
    )
    assert res_bad.ok is False
    assert "Ошибка авторизации SipOut" in res_bad.message
    assert "wrong-key-value" not in res_bad.message

    # HTTP 403
    transport_403, _ = _make_mock_sipout_transport(forbid_http_403=True)
    res_403 = await check_sipout_connection(base_settings, transport=transport_403)
    assert res_403.ok is False
    assert "HTTP 403" in res_403.message


@pytest.mark.asyncio
async def test_sipout_provider_fast_path_and_prices() -> None:
    transport, seen = _make_mock_sipout_transport(rate_limit_once=True)
    provider = SipoutProvider(transport=transport, rate_limit_wait_cap=0.01)

    async def _noop_progress(_p: str, _r: int | None, _d: str | None) -> None:
        return None

    session, details = await provider.open_session(
        {
            "sipout_api_url": "https://lk.sipout.example/userapi/",
            "sipout_api_key": "test-sipout-secret-key-0123456789",
        },
        _noop_progress,
    )
    try:
        assert "городов/категорий: 3" in details
        assert "РФ: 2" in details
        assert "DEF: 1" in details

        free_res = await provider.fetch_free_numbers(session, _noop_progress)
        by_num = {it.full_number: it for it in free_res.items}
        assert set(by_num.keys()) == {"74951112233", "79017770000"}
        assert by_num["74951112233"].purchase_price == Decimal("0.00")
        assert by_num["74951112233"].monthly_fee == Decimal("222.00")
        assert by_num["79017770000"].purchase_price == Decimal("0.00")
        assert by_num["79017770000"].monthly_fee == Decimal("333.50")
        assert "пропущено (не РФ): 1" in free_res.details
        assert "добор по городам" not in free_res.details

        # Fast path issued exactly 1 unfiltered free_list GET call
        free_calls = [p for _m, p in seen if p.get("action") == "free_list"]
        assert len(free_calls) == 1
        assert "city_id" not in free_calls[0]

        purch_res = await provider.fetch_purchased_numbers(session, _noop_progress)
        p_by_num = {it.full_number: it for it in purch_res.items}
        assert set(p_by_num.keys()) == {"74955556677", "79018889900"}
        assert p_by_num["74955556677"].purchase_price is None
        assert p_by_num["74955556677"].monthly_fee is None
        assert "пропущено: 1" in purch_res.details
        assert "статусы:" in purch_res.details

        assert all(
            m == "GET" and (p["method"], p["action"]) in {
                ("did", "get_cities"),
                ("did", "free_list"),
                ("did", "connected_list"),
            }
            for m, p in seen
        )
    finally:
        await provider.close_session(session)


@pytest.mark.asyncio
async def test_sipout_provider_capped_fallback_to_cities_and_mask_sharding() -> None:
    transport, seen = _make_mock_sipout_transport(
        cap_unfiltered_free=5,  # Simulates server truncating unfiltered free_list
        cap_city_free=20,  # Simulates Moscow city exceeding single-call cap -> triggers *0..*9 sharding
        extra_moscow_count=45,
    )
    provider = SipoutProvider(transport=transport, rate_limit_wait_cap=0.01, free_concurrency=4)

    async def _noop_progress(_p: str, _r: int | None, _d: str | None) -> None:
        return None

    session, _ = await provider.open_session(
        {
            "sipout_api_url": "https://lk.sipout.example/userapi/",
            "sipout_api_key": "test-sipout-secret-key-0123456789",
        },
        _noop_progress,
    )
    try:
        free_res = await provider.fetch_free_numbers(session, _noop_progress)
        by_num = {it.full_number: it for it in free_res.items}
        # 1 base Moscow + 45 extra Moscow + 1 DEF = 47 RU numbers recovered across city + mask fallback
        assert len(by_num) == 47
        assert "добор по городам: 2" in free_res.details
        assert "шардов по маске: 10" in free_res.details

        free_calls = [p for _m, p in seen if p.get("action") == "free_list"]
        # Foreign city (region_id="0", id="1074") is never queried
        assert all(c.get("city_id") != "1074" for c in free_calls)
        # Suffix shards *0..*9 were issued for Moscow (city_id=41)
        moscow_masks = {c["mask"] for c in free_calls if c.get("city_id") == "41" and c.get("mask")}
        assert moscow_masks == {f"*{d}" for d in "0123456789"}
    finally:
        await provider.close_session(session)


@pytest.mark.asyncio
async def test_numbering_multi_provider_sipout_isolation_and_per_source_actions(
    numbering_app: tuple[AsyncClient, Any],
) -> None:
    client, app = numbering_app
    pool = app.state.db.require_pool()

    await save_group_settings(
        pool,
        app.state.registry.get_group_settings(NUMBERING_GROUP_ID),
        {
            "exolve_enabled": True,
            "exolve_api_url": "https://api.exolve.example",
            "exolve_api_token": "test-exolve-api-key",
            "sipout_enabled": True,
            "sipout_api_url": "https://lk.sipout.example/userapi/",
            "sipout_api_key": "test-sipout-secret-key-0123456789",
        },
    )

    exolve_transport, _ = _make_mock_exolve_transport()
    sipout_transport, _ = _make_mock_sipout_transport()
    providers = (
        ExolveProvider(transport=exolve_transport, rate_limit_wait_cap=0.01),
        SipoutProvider(transport=sipout_transport, rate_limit_wait_cap=0.01),
    )

    # 1. Sync ONLY SipOut
    sipout_res = await run_numbering_sync(
        pool,
        scope="all",
        providers=providers,
        provider_ids=(SIPOUT_PROVIDER_ID,),
    )
    assert sipout_res["errors"] == []
    assert sipout_res["free_total"] == 2
    assert sipout_res["purchased_total"] == 2

    sipout_free_q = await client.post(
        f"/api/blocks/{NUMBERING_FREE_BLOCK_ID}/rows",
        json={"filters": {"source": {"values": [SIPOUT_PROVIDER_LABEL]}}},
    )
    assert sipout_free_q.status_code == 200
    sipout_free_rows = {r["local_number"]: r for r in sipout_free_q.json()["rows"]}
    assert set(sipout_free_rows.keys()) == {"111-22-33", "777-00-00"}
    assert sipout_free_rows["111-22-33"]["city"] == "Москва"
    assert sipout_free_rows["111-22-33"]["mask_type"] == "Золотой"
    assert sipout_free_rows["111-22-33"]["operator"] == "ООО Тест Телеком"
    assert float(sipout_free_rows["111-22-33"]["purchase_price"]) == 0.0
    assert float(sipout_free_rows["111-22-33"]["monthly_fee"]) == 222.0
    assert float(sipout_free_rows["777-00-00"]["purchase_price"]) == 0.0
    assert float(sipout_free_rows["777-00-00"]["monthly_fee"]) == 333.5

    sipout_purch_q = await client.post(
        f"/api/blocks/{NUMBERING_PURCHASED_BLOCK_ID}/rows",
        json={"filters": {"source": {"values": [SIPOUT_PROVIDER_LABEL]}}},
    )
    assert sipout_purch_q.status_code == 200
    sipout_purch_rows = {r["local_number"]: r for r in sipout_purch_q.json()["rows"]}
    assert set(sipout_purch_rows.keys()) == {"555-66-77", "888-99-00"}
    assert sipout_purch_rows["555-66-77"]["purchase_price"] is None
    assert sipout_purch_rows["555-66-77"]["monthly_fee"] is None

    # 2. Sync ONLY MTS Exolve -> SipOut rows stay intact
    exolve_res = await run_numbering_sync(
        pool,
        scope="all",
        providers=providers,
        provider_ids=(EXOLVE_PROVIDER_ID,),
    )
    assert exolve_res["errors"] == []
    assert exolve_res["free_total"] == 6  # 2 SipOut + 4 Exolve
    assert exolve_res["purchased_total"] == 4  # 2 SipOut + 2 Exolve

    # 3. Re-enrich updates stage counters independently
    await reenrich_all_numbering_tables(pool, providers=providers)
    stages_q = await client.post(f"/api/blocks/{NUMBERING_SYNC_BLOCK_ID}/rows", json={})
    stages_by_id = {r["stage_id"]: r for r in stages_q.json()["rows"]}
    assert stages_by_id["sipout:03_free_enrich"]["rows_loaded"] == 2
    assert stages_by_id["sipout:05_purchased_enrich"]["rows_loaded"] == 2
    assert stages_by_id["exolve:03_free_enrich"]["rows_loaded"] == 4

    # 4. Per-provider action endpoint works and deduplicates across all 3 numbering blocks
    for block_id in (NUMBERING_SYNC_BLOCK_ID, NUMBERING_FREE_BLOCK_ID, NUMBERING_PURCHASED_BLOCK_ID):
        r1 = await client.post(f"/api/blocks/{block_id}/actions/sync_provider_sipout", json={})
        assert r1.status_code == 200
        body1 = r1.json()
        assert body1["mode"] == "worker"
        assert body1["deduplicated"] is False

        r2 = await client.post(f"/api/blocks/{block_id}/actions/sync_provider_sipout", json={})
        assert r2.status_code == 200
        body2 = r2.json()
        assert body2["command_id"] == body1["command_id"]
        assert body2["deduplicated"] is True


@pytest.mark.asyncio
async def test_numbering_free_drops_unlisted_mintsifry_operators_and_sets_mobile_region_from_geography(
    numbering_app: tuple[AsyncClient, Any],
) -> None:
    """Verify exact Mintsifry operator filtering on free_numbers and mobile region = geography."""
    client, app = numbering_app
    pool = app.state.db.require_pool()

    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO block_variables.tariffs
                (direction, region, abc, digits, numbering, tariff_type, price)
            VALUES
                ('Мобильные РФ', 'Российская Федерация', '79', '11', 7, 'Мобильный', 1.80)
            """
        )
        # Narrow exact ranges in codes 920-924 (incl. Moscow/MO and SPb/LO pairs)
        await conn.execute(
            """
            INSERT INTO block_directories.numbering_resource
                (code, range_from, range_to, full_from, full_to, capacity, operator, gar_territory, inn, source_file)
            VALUES
                ('920', '1000000', '1000002', 9201000000, 9201000002, 3, 'ООО Точный Мобайл', 'Краснодарский край', '2300000001', 'DEF-9xx'),
                ('921', '1000000', '1000001', 9211000000, 9211000001, 2, 'ООО Точный Мобайл', 'Московская область, Город Москва', '7700000001', 'DEF-9xx'),
                ('922', '1000000', '1000001', 9221000000, 9221000001, 2, 'ООО Точный Мобайл', 'Город Москва, Московская область', '7700000002', 'DEF-9xx'),
                ('923', '1000000', '1000001', 9231000000, 9231000001, 2, 'ООО Точный Мобайл', 'Ленинградская область, Город Санкт-Петербург', '7800000001', 'DEF-9xx'),
                ('924', '1000000', '1000001', 9241000000, 9241000001, 2, 'ООО Точный Мобайл', 'Город Санкт-Петербург, Ленинградская область', '7800000002', 'DEF-9xx')
            """
        )

    # 1. Free numbers load: exact boundaries kept; off-by-one and unlisted code 7470 dropped
    free_items = [
        RawNumberItem("74951112233", Decimal("100.00"), Decimal("200.00")),  # Moscow ABC (valid)
        RawNumberItem("79201000000", Decimal("0.00"), Decimal("222.00")),  # exact full_from (valid, Мобильные РФ)
        RawNumberItem("79201000002", Decimal("0.00"), Decimal("222.00")),  # exact full_to (valid, Мобильные РФ)
        RawNumberItem("79211000000", Decimal("0.00"), Decimal("222.00")),  # MO + Moscow -> Московская область
        RawNumberItem("79221000000", Decimal("0.00"), Decimal("222.00")),  # Moscow + MO -> Московская область
        RawNumberItem("79231000000", Decimal("0.00"), Decimal("222.00")),  # LO + SPb -> Ленинградская область
        RawNumberItem("79241000000", Decimal("0.00"), Decimal("222.00")),  # SPb + LO -> Ленинградская область
        RawNumberItem("79200999999", Decimal("0.00"), Decimal("222.00")),  # full_from - 1 -> DROP
        RawNumberItem("79201000003", Decimal("0.00"), Decimal("222.00")),  # full_to + 1 -> DROP
        RawNumberItem("74701112233", Decimal("600.00"), Decimal("155.00")),  # unlisted code -> DROP
    ]
    free_stats = await replace_provider_numbers_in_db(
        pool,
        table_name="free_numbers",
        source_label="SipOut",
        items=free_items,
    )
    assert free_stats["saved"] == 7
    assert free_stats["total"] == 7
    assert free_stats["dropped_no_operator"] == 3

    free_q = await client.post(f"/api/blocks/{NUMBERING_FREE_BLOCK_ID}/rows", json={})
    assert free_q.status_code == 200
    free_by_full = {r["sort_key"].rsplit("|", 1)[-1]: r for r in free_q.json()["rows"]}
    assert set(free_by_full.keys()) == {
        "74951112233",
        "79201000000",
        "79201000002",
        "79211000000",
        "79221000000",
        "79231000000",
        "79241000000",
    }
    assert free_by_full["74951112233"]["city"] == "Москва"
    assert free_by_full["74951112233"]["region"] == "Москва"
    assert free_by_full["79201000000"]["city"] == "Мобильные РФ"
    assert free_by_full["79201000000"]["geography"] == "Краснодарский край"
    assert free_by_full["79201000000"]["region"] == "Краснодарский край"
    assert free_by_full["79211000000"]["geography"] == "Московская область, Город Москва"
    assert free_by_full["79211000000"]["region"] == "Московская область"
    assert free_by_full["79221000000"]["geography"] == "Город Москва, Московская область"
    assert free_by_full["79221000000"]["region"] == "Московская область"
    assert free_by_full["79231000000"]["geography"] == "Ленинградская область, Город Санкт-Петербург"
    assert free_by_full["79231000000"]["region"] == "Ленинградская область"
    assert free_by_full["79241000000"]["geography"] == "Город Санкт-Петербург, Ленинградская область"
    assert free_by_full["79241000000"]["region"] == "Ленинградская область"

    # 2. Purchased numbers: unlisted operator is NOT deleted; Мобильные РФ still gets normalized region
    purch_items = [
        RawNumberItem("79201000001", None, None),  # in Mintsifry -> Мобильные РФ, region=Краснодарский край
        RawNumberItem("79211000001", None, None),  # MO + Moscow -> region=Московская область
        RawNumberItem("79241000001", None, None),  # SPb + LO -> region=Ленинградская область
        RawNumberItem("74709998877", None, None),  # unlisted -> preserved in purchased_numbers
    ]
    purch_stats = await replace_provider_numbers_in_db(
        pool,
        table_name="purchased_numbers",
        source_label="SipOut",
        items=purch_items,
    )
    assert purch_stats["saved"] == 4
    assert purch_stats["dropped_no_operator"] == 0

    purch_q = await client.post(f"/api/blocks/{NUMBERING_PURCHASED_BLOCK_ID}/rows", json={})
    assert purch_q.status_code == 200
    purch_by_full = {r["sort_key"].rsplit("|", 1)[-1]: r for r in purch_q.json()["rows"]}
    assert set(purch_by_full.keys()) == {"79201000001", "79211000001", "79241000001", "74709998877"}
    assert purch_by_full["79201000001"]["city"] == "Мобильные РФ"
    assert purch_by_full["79201000001"]["region"] == "Краснодарский край"
    assert purch_by_full["79211000001"]["geography"] == "Московская область, Город Москва"
    assert purch_by_full["79211000001"]["region"] == "Московская область"
    assert purch_by_full["79241000001"]["geography"] == "Город Санкт-Петербург, Ленинградская область"
    assert purch_by_full["79241000001"]["region"] == "Ленинградская область"

    # 3. Re-enrich removes rows from free_numbers if Mintsifry range shrinks/disappears
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE block_directories.numbering_resource
            SET full_to = 9201000001, range_to = '1000001'
            WHERE code = '920'
            """
        )
    reenrich_free = await reenrich_numbering_table(pool, table_name="free_numbers")
    assert reenrich_free["total"] == 6
    assert reenrich_free["dropped_no_operator"] == 1
    assert reenrich_free["dropped_by_source"] == {"SipOut": 1}

    free_after_q = await client.post(f"/api/blocks/{NUMBERING_FREE_BLOCK_ID}/rows", json={})
    assert {
        r["sort_key"].rsplit("|", 1)[-1] for r in free_after_q.json()["rows"]
    } == {
        "74951112233",
        "79201000000",
        "79211000000",
        "79221000000",
        "79231000000",
        "79241000000",
    }

    # 4. Empty Mintsifry registry MUST NOT wipe free_numbers
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM block_directories.numbering_resource")
    empty_nr_stats = await replace_provider_numbers_in_db(
        pool,
        table_name="free_numbers",
        source_label="SipOut",
        items=[RawNumberItem("74701112233", Decimal("600.00"), Decimal("155.00"))],
    )
    assert empty_nr_stats["saved"] == 1
    assert empty_nr_stats["dropped_no_operator"] == 0


@pytest.mark.asyncio
async def test_numbering_purchased_client_from_rtu_and_critical_highlight(
    numbering_app: tuple[AsyncClient, Any],
) -> None:
    """Verify `Клиент` enrichment in `purchased_numbers` from RTU `description`,
    `"Отсутствует в РТУ"` fallback + `critical` highlight, and automatic RTU post-sync updates.
    """
    client, app = numbering_app
    pool = app.state.db.require_pool()

    async with pool.acquire() as conn:
        saved_eq = await conn.fetch("SELECT * FROM block_rtu.equipment ORDER BY id ASC")
        saved_groups = await conn.fetch("SELECT * FROM block_rtu.incoming_groups ORDER BY id ASC")

    def _make_eq_record(
        eq_id: int,
        *,
        enabled: bool,
        name: str,
        description: str | None,
        eq_type_code: int,
        endpoint_number: str | None,
    ) -> tuple[Any, ...]:
        return (
            eq_id,
            enabled,
            name,
            description,
            eq_type_code,
            "Оконечное оборудование" if eq_type_code == 6 else "Шлюз",
            endpoint_number,
            True,
            True,
            1,
            "SIP",
            False,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            2,
            None,
            None,
            None,
            None,
        )

    try:
        # 1. Empty block_rtu.equipment -> client stays NULL (do not falsely paint rows red)
        async with pool.acquire() as conn:
            await conn.execute("TRUNCATE block_rtu.equipment")
            await conn.execute("TRUNCATE block_rtu.incoming_groups")

        items = [
            RawNumberItem("74951110001", Decimal("100.00"), Decimal("200.00")),
            RawNumberItem("74951110002", Decimal("100.00"), Decimal("200.00")),
            RawNumberItem("74951110003", Decimal("100.00"), Decimal("200.00")),
            RawNumberItem("74951110004", Decimal("100.00"), Decimal("200.00")),
            RawNumberItem("74951110005", Decimal("100.00"), Decimal("200.00")),
            RawNumberItem("74951110006", Decimal("100.00"), Decimal("200.00")),
        ]
        await replace_provider_numbers_in_db(
            pool,
            table_name="purchased_numbers",
            source_label="SipOut",
            items=items,
        )
        empty_rtu_resp = await client.post(f"/api/blocks/{NUMBERING_PURCHASED_BLOCK_ID}/rows", json={})
        assert empty_rtu_resp.status_code == 200
        assert all(row["client"] is None for row in empty_rtu_resp.json()["rows"])

        # 2. Populate RTU equipment covering active, duplicate (active beats disabled),
        # disabled-only, blank description, gateway (type=1 ignored), and missing number.
        initial_eq = [
            _make_eq_record(
                101,
                enabled=True,
                name="term-active",
                description="ООО Альфа Тест",
                eq_type_code=6,
                endpoint_number="74951110001",
            ),
            _make_eq_record(
                102,
                enabled=False,
                name="term-dup-disabled",
                description="Старый выключенный клиент",
                eq_type_code=6,
                endpoint_number="74951110002",
            ),
            _make_eq_record(
                103,
                enabled=True,
                name="term-dup-active",
                description="Актуальный активный клиент",
                eq_type_code=6,
                endpoint_number="74951110002",
            ),
            _make_eq_record(
                104,
                enabled=False,
                name="term-only-disabled",
                description="Выключенный клиент",
                eq_type_code=6,
                endpoint_number="74951110003",
            ),
            _make_eq_record(
                105,
                enabled=True,
                name="term-blank-desc",
                description="   ",
                eq_type_code=6,
                endpoint_number="74951110004",
            ),
            _make_eq_record(
                106,
                enabled=True,
                name="gw-ignored",
                description="Шлюз не должен подтягиваться",
                eq_type_code=1,
                endpoint_number="74951110005",
            ),
        ]
        # Loading RTU equipment triggers post-sync update of purchased_numbers.client automatically
        loaded_cnt, changed = await load_rtu_equipment_into_db_with_status(
            pool,
            incoming_group_records=[],
            equipment_records=initial_eq,
        )
        assert loaded_cnt == 6
        assert changed is True

        resp = await client.post(f"/api/blocks/{NUMBERING_PURCHASED_BLOCK_ID}/rows", json={})
        assert resp.status_code == 200
        by_full = {r["sort_key"].rsplit("|", 1)[-1]: r for r in resp.json()["rows"]}
        assert by_full["74951110001"]["client"] == "ООО Альфа Тест"
        assert by_full["74951110002"]["client"] == "Актуальный активный клиент"
        assert by_full["74951110003"]["client"] == "Выключенный клиент"
        assert by_full["74951110004"]["client"] == MISSING_RTU_CLIENT_LABEL
        assert by_full["74951110005"]["client"] == MISSING_RTU_CLIENT_LABEL
        assert by_full["74951110006"]["client"] == MISSING_RTU_CLIENT_LABEL

        # Filter by `client == MISSING_RTU_CLIENT_LABEL` returns exact 3 rows
        filtered = await client.post(
            f"/api/blocks/{NUMBERING_PURCHASED_BLOCK_ID}/rows",
            json={"filters": {"client": {"values": [MISSING_RTU_CLIENT_LABEL]}}},
        )
        assert filtered.status_code == 200
        assert {
            r["sort_key"].rsplit("|", 1)[-1] for r in filtered.json()["rows"]
        } == {"74951110004", "74951110005", "74951110006"}

        # 3. Fresh replace_provider_numbers_in_db and reenrich_numbering_table keep identical client resolution
        await replace_provider_numbers_in_db(
            pool,
            table_name="purchased_numbers",
            source_label="SipOut",
            items=items,
        )
        await reenrich_numbering_table(pool, table_name="purchased_numbers")
        resp2 = await client.post(f"/api/blocks/{NUMBERING_PURCHASED_BLOCK_ID}/rows", json={})
        by_full2 = {r["sort_key"].rsplit("|", 1)[-1]: r for r in resp2.json()["rows"]}
        assert by_full2["74951110001"]["client"] == "ООО Альфа Тест"
        assert by_full2["74951110006"]["client"] == MISSING_RTU_CLIENT_LABEL

        # 4. Startup hook is a no-op when already in sync, and backfills if stale
        assert await startup_refresh_purchased_clients(pool) is None
        async with pool.acquire() as conn:
            await conn.execute("UPDATE block_numbering.purchased_numbers SET client = NULL")
        assert await startup_refresh_purchased_clients(pool) == 6
        assert await startup_refresh_purchased_clients(pool) is None

        # 5. Updating RTU equipment adds client for 74951110006 and marks removed 74951110001 as missing
        updated_eq = [
            _make_eq_record(
                106,
                enabled=True,
                name="term-new-client",
                description="ООО Бета Тест",
                eq_type_code=6,
                endpoint_number="74951110006",
            ),
        ]
        await load_rtu_equipment_into_db_with_status(
            pool,
            incoming_group_records=[],
            equipment_records=updated_eq,
        )
        resp3 = await client.post(f"/api/blocks/{NUMBERING_PURCHASED_BLOCK_ID}/rows", json={})
        by_full3 = {r["sort_key"].rsplit("|", 1)[-1]: r for r in resp3.json()["rows"]}
        assert by_full3["74951110006"]["client"] == "ООО Бета Тест"
        assert by_full3["74951110001"]["client"] == MISSING_RTU_CLIENT_LABEL

        # 6. Direct refresh helper reports 0 updates when already synced
        stats_noop = await refresh_purchased_clients_from_rtu(pool)
        assert stats_noop == {"total": 6, "updated": 0}
        notify_noop = await refresh_purchased_clients_and_notify(pool)
        assert notify_noop == {"total": 6, "updated": 0}
    finally:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("TRUNCATE block_rtu.equipment")
                await conn.execute("TRUNCATE block_rtu.incoming_groups")
                if saved_groups:
                    cols = list(saved_groups[0].keys())
                    await conn.copy_records_to_table(
                        "incoming_groups",
                        schema_name="block_rtu",
                        records=[tuple(r[c] for c in cols) for r in saved_groups],
                        columns=cols,
                    )
                if saved_eq:
                    cols = list(saved_eq[0].keys())
                    await conn.copy_records_to_table(
                        "equipment",
                        schema_name="block_rtu",
                        records=[tuple(r[c] for c in cols) for r in saved_eq],
                        columns=cols,
                    )


# ---------------------------------------------------------------------------
# Queue 1 Hardening Tests (Wave 1 + Wave 2)
# ---------------------------------------------------------------------------


def test_base_normalize_ru_phone_and_price_edge_cases() -> None:
    # 4-digit Russian city codes starting with 8 must NOT lose their leading '8'
    assert normalize_ru_phone("8612", "123456") == "78612123456"
    assert normalize_ru_phone("8312", "654321") == "78312654321"
    # 7/8-prefixed code with full 10-digit local number must NOT double-concatenate
    assert normalize_ru_phone("7495", "4951234567") == "74951234567"
    assert normalize_ru_phone("8495", "4951234567") == "74951234567"
    # Explicit non-Russian international '+' numbers must NOT be coerced into '7...'
    assert normalize_ru_phone(None, "+4930123456") == "4930123456"
    assert normalize_ru_phone(None, "+81312345678") == "81312345678"
    assert normalize_ru_phone("+49", "30123456") == "4930123456"
    assert normalize_ru_phone(None, "+7 (495) 123-45-67") == "74951234567"
    # 10-digit number without Russian prefix (3/4/8/9) is not prepended with '7'
    assert normalize_ru_phone(None, "2012345678") == "2012345678"

    # Price parsing: thousands separators, narrow NBSP, scientific notation, negatives
    assert to_decimal_price("1,200.50") == Decimal("1200.50")
    assert to_decimal_price("1.200,50") == Decimal("1200.50")
    assert to_decimal_price("1\u202f500 ₽") == Decimal("1500.00")
    assert to_decimal_price("1e3") == Decimal("1000.00")
    assert to_decimal_price("100 eur") == Decimal("100.00")
    assert to_decimal_price(0) == Decimal("0.00")
    assert to_decimal_price(Decimal("0.00")) == Decimal("0.00")
    assert to_decimal_price("-500") is None
    assert to_decimal_price(-10) is None
    assert to_decimal_price(Decimal("-0.01")) is None

    # first_non_none preserves Decimal("0.00")
    assert first_non_none(None, Decimal("0.00"), Decimal("500.00")) == Decimal("0.00")

    # redact_secrets masks raw, percent-encoded, quote_plus, and query params
    secret = "abc def/123=456"
    sample = (
        f"GET https://api.example.com/?key=abc%20def%2F123%3D456 "
        "url1=abc%20def%2F123%3D456 url2=abc+def%2F123%3D456 raw=" + secret
    )
    cleaned = redact_secrets(sample, secret)
    assert secret not in cleaned
    assert "abc%20def" not in cleaned
    assert "abc+def" not in cleaned
    assert "def%2F123" not in cleaned


@pytest.mark.asyncio
async def test_unified_ssrf_guards_strict_https_private_ips_and_fail_closed_dns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forbidden_urls = [
        "http://api.example.com",
        "https://10.0.0.1",
        "https://172.17.0.1",
        "https://192.168.1.1",
        "https://100.64.0.1",
        "https://[fc00::1]",
        "https://[2002:7f00:0001::]",
        "https://224.0.0.1",
    ]
    for bad in forbidden_urls:
        with pytest.raises(RunexisConfigError):
            normalize_runexis_base_url(bad)
        with pytest.raises(UisConfigError):
            normalize_uis_api_url(bad)
        with pytest.raises(McnConfigError):
            normalize_mcn_base_url(bad, default_url=MCN_SHOP_DEFAULT_URL)
        with pytest.raises(ExolveConfigError):
            normalize_exolve_base_url(bad)
        with pytest.raises(SipoutConfigError):
            normalize_sipout_api_url(bad)

    # DNS lookup fail-closed on gaierror
    loop = asyncio.get_running_loop()

    async def _fail_dns(*_args: Any, **_kwargs: Any) -> list[Any]:
        raise socket.gaierror("NXDOMAIN")

    monkeypatch.setattr(loop, "getaddrinfo", _fail_dns)
    with pytest.raises(SipoutConfigError, match="DNS"):
        await validate_resolved_host_ssrf("nonexistent.example", 443, label="SipOut", error_cls=SipoutConfigError)

    # DNS resolving to Docker private IP 172.17.0.2 must be blocked
    async def _private_dns(*_args: Any, **_kwargs: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.17.0.2", 443))]

    monkeypatch.setattr(loop, "getaddrinfo", _private_dns)
    with pytest.raises(ExolveConfigError):
        await validate_resolved_host_ssrf("rebind.example", 443, label="Exolve", error_cls=ExolveConfigError)

    # DNS resolving to global public IP succeeds
    async def _public_dns(*_args: Any, **_kwargs: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    monkeypatch.setattr(loop, "getaddrinfo", _public_dns)
    await validate_resolved_host_ssrf("public.example", 443, label="Exolve", error_cls=ExolveConfigError)


@pytest.mark.asyncio
async def test_sipout_redaction_no_cause_http_error_3xx_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "sipout+secret/key=999"

    async def _noop_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _noop_sleep)

    # 1. TransportError: no __cause__, secret masked in error message
    def _transport_err(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"Connect failed for {request.url}", request=request)

    cfg = SipoutConfig(api_url="https://lk.sipout.example/userapi/", api_key=secret)
    async with SipoutApiClient(cfg, transport=httpx.MockTransport(_transport_err)) as client:
        with pytest.raises(SipoutApiError) as exc_info:
            await client.get_readonly("did", "get_cities")
        assert exc_info.value.__cause__ is None
        assert secret not in str(exc_info.value)
        assert "sipout%2Bsecret" not in str(exc_info.value)

    # 2. Non-transport httpx.HTTPError (e.g. DecodingError): caught, masked, no __cause__
    def _decode_err(request: httpx.Request) -> httpx.Response:
        raise httpx.DecodingError(f"Bad gzip at {request.url}")

    async with SipoutApiClient(cfg, transport=httpx.MockTransport(_decode_err)) as client:
        with pytest.raises(SipoutApiError) as exc_info2:
            await client.get_readonly("did", "get_cities")
        assert exc_info2.value.__cause__ is None
        assert secret not in str(exc_info2.value)

    # 3. HTTP 302 redirect is explicitly rejected
    def _redirect(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://evil.example/"})

    async with SipoutApiClient(cfg, transport=httpx.MockTransport(_redirect)) as client:
        with pytest.raises(SipoutApiError, match="редирект") as exc_info3:
            await client.get_readonly("did", "get_cities")
        assert exc_info3.value.status_code == 302

    # 4. check_sipout_connection masks secret in both returned message and logs
    def _boom(request: httpx.Request) -> httpx.Response:
        raise RuntimeError(f"Unexpected crash for {request.url} key={secret}")

    with caplog.at_level(logging.ERROR, logger="oss.numbering.sipout"):
        res = await check_sipout_connection(
            {"sipout_api_url": "https://lk.sipout.example/userapi/", "sipout_api_key": secret},
            transport=httpx.MockTransport(_boom),
        )
    assert res.ok is False
    assert secret not in res.message
    assert secret not in caplog.text

    # 5. Timeout helper preserves connect timeout cap
    assert make_request_timeout(None) is httpx.USE_CLIENT_DEFAULT
    t120 = make_request_timeout(120.0)
    assert isinstance(t120, httpx.Timeout)
    assert t120.connect == 15.0
    assert t120.read == 120.0


@pytest.mark.asyncio
async def test_runexis_zero_prices_401_last_attempt_path_allowlist_and_login_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _noop_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _noop_sleep)

    # 1. Zero prices (Decimal("0.00")) must NOT be overwritten by fallback tariff matrix or None
    matrix = TariffPriceMatrix()
    matrix.add_entry({"city_id": 1, "class_id": 0, "purchase_price": "999.00", "rent_price": "888.00"})
    item = _parse_management_json_item(
        {
            "code": "495",
            "number": "1234567",
            "installationCost": 0,
            "subscriptionFee": "0.00",
            "city": {"id": 1, "name": "Москва"},
            "class": {"id": 0},
        },
        matrix,
    )
    assert item is not None
    assert item.purchase_price == Decimal("0.00")
    assert item.monthly_fee == Decimal("0.00")

    item_mera_zero = _parse_management_json_item(
        {
            "code": "495",
            "number": "7654321",
            "meraPrice": "0",
        },
        TariffPriceMatrix(),
    )
    assert item_mera_zero is not None
    assert item_mera_zero.purchase_price == Decimal("0.00")

    # 2. Login retries 503 + 401 on 3rd attempt of GET /me still re-authenticates and succeeds
    state: dict[str, Any] = {"login_calls": 0, "me_calls": 0, "raw_paths": []}

    def _handler(request: httpx.Request) -> httpx.Response:
        raw_path = request.url.raw_path.decode("ascii").removeprefix("/api/v1")
        path = request.url.path.removeprefix("/api/v1")
        state["raw_paths"].append(raw_path)
        if path == "/login":
            state["login_calls"] += 1
            if state["login_calls"] == 1:
                return httpx.Response(503, text="temporary outage")
            return httpx.Response(
                200,
                json={"data": {"token": f"tok-{state['login_calls']}", "refresh_token": ""}},
            )
        if path == "/me":
            state["me_calls"] += 1
            if state["me_calls"] in (1, 2):
                return httpx.Response(503, text="busy")
            if state["me_calls"] == 3:
                return httpx.Response(401, json={"message": "expired"})
            return httpx.Response(200, json={"data": {"email": "ok@example.com"}})
        if path.startswith("/tariffs/"):
            assert request.url.query == b""
            return httpx.Response(200, json={"data": {"id": raw_path}})
        return httpx.Response(404)

    cfg = RunexisConfig(
        base_url="https://didapi.example.com",
        email="user@example.com",
        password="super-secret-password",
    )
    async with RunexisApiClient(cfg, transport=httpx.MockTransport(_handler)) as client:
        await client.login()
        assert state["login_calls"] == 2
        me = await client.get_me()
        assert me["email"] == "ok@example.com"
        assert state["me_calls"] == 4
        assert state["login_calls"] == 3

        # URL-encodes tariff_id and enforces GET path allowlist
        await client.get_tariff_detail("abc/def?x=1")
        assert "/tariffs/abc%2Fdef%3Fx%3D1" in state["raw_paths"]

        with pytest.raises(RunexisApiError, match="Запрещённый путь"):
            await client.request_json("GET", "/orders/create")

        with pytest.raises(RunexisApiError):
            await client.get_tariff_detail("..")

    # 3. Login rejects 302 redirect and invalid JSON cleanly without raw password leak
    def _login_302(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://other.example/"})

    async with RunexisApiClient(cfg, transport=httpx.MockTransport(_login_302)) as client:
        with pytest.raises(RunexisApiError, match="редирект"):
            await client.login()

    def _login_bad_json(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>not json</html>")

    async with RunexisApiClient(cfg, transport=httpx.MockTransport(_login_bad_json)) as client:
        with pytest.raises(RunexisApiError, match="JSON"):
            await client.login()


@pytest.mark.asyncio
async def test_uis_no_double_sleep_on_rate_limit_and_3xx_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def _record_sleep(sec: float) -> None:
        sleeps.append(sec)

    monkeypatch.setattr(asyncio, "sleep", _record_sleep)

    calls = 0

    def _uis_rate_limit(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": "1",
                    "error": {
                        "code": -32029,
                        "message": "Too many requests",
                        "data": {
                            "mnemonic": "limit_exceeded",
                            "metadata": {
                                "limits": {
                                    "minute_limit": 60,
                                    "minute_remaining": 0,
                                    "minute_reset": 5,
                                    "day_remaining": 500,
                                }
                            },
                        },
                    },
                },
            )
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": "2", "result": {"data": [{"name": "Test UIS"}]}},
        )

    secret_tok = "uis-secret-token-xyz"
    cfg = UisConfig(api_url="https://dataapi.example.com/v2.0", access_token=secret_tok)
    async with UisApiClient(cfg, transport=httpx.MockTransport(_uis_rate_limit)) as client:
        acct = await client.get_account()
        assert acct["name"] == "Test UIS"
    # Exactly ONE sleep for -32029 (not doubled by _sleep_if_minute_exhausted)
    assert len(sleeps) == 1
    assert sleeps[0] == pytest.approx(6.0)

    # HTTP 302 rejected and access_token redacted in HTTP 500 reflected text
    def _uis_302(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://evil.example/"})

    async with UisApiClient(cfg, transport=httpx.MockTransport(_uis_302)) as client:
        with pytest.raises(UisApiError, match="редирект"):
            await client.get_account()

    def _uis_reflect(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text=f"upstream failed for token={secret_tok}")

    async with UisApiClient(cfg, transport=httpx.MockTransport(_uis_reflect)) as client:
        with pytest.raises(UisApiError) as exc_info:
            await client.get_account()
        assert secret_tok not in str(exc_info.value)


@pytest.mark.asyncio
async def test_mcn_and_exolve_3xx_redaction_and_broken_page2() -> None:
    mcn_tok = "mcn-secret-bearer-token"
    mcn_cfg = McnConfig(
        shop_api_url="https://shop.example.com",
        vpbx_api_url="https://vpbx.example.com",
        api_token=mcn_tok,
    )
    async with McnApiClient(
        mcn_cfg,
        transport=httpx.MockTransport(lambda _r: httpx.Response(302)),
    ) as mcn_client:
        with pytest.raises(McnApiError, match="редирект"):
            await mcn_client.shop_get("/api/protected/showcase/countries")

    async with McnApiClient(
        mcn_cfg,
        transport=httpx.MockTransport(lambda _r: httpx.Response(500, text=f"err {mcn_tok}")),
    ) as mcn_client:
        with pytest.raises(McnApiError) as exc_mcn:
            await mcn_client.shop_get("/api/protected/showcase/countries")
        assert mcn_tok not in str(exc_mcn.value)

    # Exolve: 302 rejected, token redacted, and non-Mapping JSON on page 2 raises ExolveApiError
    exolve_tok = "exolve-secret-bearer-token"
    exolve_cfg = ExolveConfig(api_url="https://api.exolve.example", api_token=exolve_tok)
    async with ExolveApiClient(
        exolve_cfg,
        transport=httpx.MockTransport(lambda _r: httpx.Response(302)),
    ) as ex_client:
        with pytest.raises(ExolveApiError, match="редирект"):
            await ex_client.post_readonly("/number/reference/v1/GetList", {})

    def _exolve_broken_page2(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/number/reference/v1/GetList":
            return httpx.Response(200, json={"types": [], "categories": [], "regions": []})
        if path == "/number/customer/v1/GetList":
            body = json.loads(request.content.decode("utf-8"))
            if int(body.get("offset", 0)) == 0:
                return httpx.Response(
                    200,
                    json={
                        "total": 2,
                        "numbers": [{"number_name": "74951112233"}],
                    },
                )
            return httpx.Response(200, json=["unexpected-list-on-page-2"])
        return httpx.Response(404)

    provider = ExolveProvider(transport=httpx.MockTransport(_exolve_broken_page2))

    async def _noop_progress(_p: str, _r: int | None, _d: str | None) -> None:
        return None

    session, _ = await provider.open_session(
        {"exolve_api_url": "https://api.exolve.example", "exolve_api_token": exolve_tok},
        _noop_progress,
    )
    try:
        with pytest.raises(ExolveApiError, match="стр. 2"):
            await provider.fetch_purchased_numbers(session, _noop_progress)
    finally:
        await provider.close_session(session)


@pytest.mark.asyncio
async def test_numbering_sync_lock_stale_recovery_and_cancellation(
    numbering_app: tuple[AsyncClient, Any],
) -> None:
    _client, app = numbering_app
    pool = app.state.db.require_pool()

    # 1. Stale `Выполняется` recovery in sync_stages and sync_history via startup hook
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO block_numbering.sync_stages (
                stage_id, source, target, stage_order, stage, status, progress, started_at, details
            )
            VALUES ('runexis:01_auth', 'Runexis', 'Авторизация', 1, 'Авторизация', $1, '10%', NOW() - INTERVAL '5 minutes', 'В работе')
            ON CONFLICT (stage_id) DO UPDATE SET
                status = EXCLUDED.status,
                progress = EXCLUDED.progress,
                started_at = EXCLUDED.started_at,
                finished_at = NULL,
                details = EXCLUDED.details
            """,
            STAGE_STATUS_RUNNING,
        )
        hist_id: int = await conn.fetchval(
            """
            INSERT INTO block_numbering.sync_history (
                run_id, source, target, stage_order, stage, status, progress, started_at, details
            )
            VALUES ('stale-run-1', 'Runexis', 'Авторизация', 1, 'Авторизация', $1, '10%', NOW() - INTERVAL '5 minutes', 'В работе')
            RETURNING id
            """,
            STAGE_STATUS_RUNNING,
        )

    await startup_seed_numbering_sync_stages(pool)
    async with pool.acquire() as conn:
        stage_row = await conn.fetchrow(
            "SELECT status, finished_at, details FROM block_numbering.sync_stages WHERE stage_id = 'runexis:01_auth'"
        )
        hist_row = await conn.fetchrow(
            "SELECT status, finished_at, details FROM block_numbering.sync_history WHERE id = $1",
            hist_id,
        )
    assert stage_row["status"] == STAGE_STATUS_ERROR
    assert stage_row["finished_at"] is not None
    assert stage_row["details"] == STALE_SYNC_ERROR
    assert hist_row["status"] == STAGE_STATUS_ERROR
    assert hist_row["finished_at"] is not None
    assert hist_row["details"] == STALE_SYNC_ERROR
    assert await recover_stale_numbering_sync_stages(pool) == (0, 0)

    # 2. Group lock serializes concurrent run_numbering_sync + reenrich_all_numbering_tables
    entered_sync = asyncio.Event()
    release_sync = asyncio.Event()
    timeline: list[str] = []

    class _SlowProvider:
        id = "slowtest"
        label = "SlowTest"

        def is_configured(self, _raw: Any) -> tuple[bool, str]:
            return True, "OK"

        async def open_session(self, _raw: Any, _cb: Any) -> tuple[dict[str, bool], str]:
            timeline.append("sync_start")
            entered_sync.set()
            await release_sync.wait()
            return {"closed": False}, "ok"

        async def fetch_free_numbers(self, _s: Any, _cb: Any) -> ProviderFetchResult:
            timeline.append("sync_fetch_free")
            return ProviderFetchResult(
                items=[RawNumberItem(full_number="74951112233", purchase_price=Decimal("100.00"))],
                details="ok",
            )

        async def fetch_purchased_numbers(self, _s: Any, _cb: Any) -> ProviderFetchResult:
            return ProviderFetchResult(items=[], details="ok")

        async def close_session(self, s: Any) -> None:
            s["closed"] = True
            timeline.append("sync_end")

    slow_provider = _SlowProvider()
    sync_task = asyncio.create_task(
        run_numbering_sync(pool, scope="free", providers=(slow_provider,))
    )
    await entered_sync.wait()

    async def _run_reenrich() -> dict[str, int]:
        res = await reenrich_all_numbering_tables(pool, providers=(slow_provider,))
        timeline.append("reenrich_done")
        return res

    reenrich_task = asyncio.create_task(_run_reenrich())
    await asyncio.sleep(0.1)
    assert not reenrich_task.done(), "reenrich must wait on numbering_sync_lock while sync is active"

    release_sync.set()
    sync_res, reenrich_res = await asyncio.gather(sync_task, reenrich_task)
    assert sync_res["errors"] == []
    assert timeline.index("sync_end") < timeline.index("reenrich_done")
    assert reenrich_res["free_total"] >= 1

    # 3. Cancelling an active run_numbering_sync marks active stage as error, closes session, and releases lock
    cancel_entered = asyncio.Event()
    session_state = {"closed": False}

    class _CancelProvider:
        id = "canceltest"
        label = "CancelTest"

        def is_configured(self, _raw: Any) -> tuple[bool, str]:
            return True, "OK"

        async def open_session(self, _raw: Any, _cb: Any) -> tuple[dict[str, bool], str]:
            return session_state, "ok"

        async def fetch_free_numbers(self, _s: Any, _cb: Any) -> ProviderFetchResult:
            cancel_entered.set()
            await asyncio.sleep(60.0)
            return ProviderFetchResult(items=[], details="unreachable")

        async def fetch_purchased_numbers(self, _s: Any, _cb: Any) -> ProviderFetchResult:
            return ProviderFetchResult(items=[], details="ok")

        async def close_session(self, s: Any) -> None:
            s["closed"] = True

    cancel_provider = _CancelProvider()
    cancel_task = asyncio.create_task(
        run_numbering_sync(pool, scope="free", providers=(cancel_provider,))
    )
    await cancel_entered.wait()
    cancel_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancel_task

    assert session_state["closed"] is True
    async with pool.acquire() as conn:
        cancelled_stage = await conn.fetchrow(
            "SELECT status, details FROM block_numbering.sync_stages WHERE stage_id = 'canceltest:02_free_fetch'"
        )
    assert cancelled_stage["status"] == STAGE_STATUS_ERROR
    assert cancelled_stage["details"] == CANCELLED_SYNC_ERROR

    # Advisory lock was released cleanly -> subsequent reenrich completes without hanging
    after_cancel = await asyncio.wait_for(
        reenrich_all_numbering_tables(pool, providers=(slow_provider,)),
        timeout=10.0,
    )
    assert after_cancel["free_total"] >= 1


@pytest.mark.asyncio
async def test_clear_disabled_providers_action_and_db_cleanup(
    numbering_app: tuple[AsyncClient, Any],
) -> None:
    client, app = numbering_app
    pool = app.state.db.require_pool()

    # Seed two providers (Runexis + UIS) into free_numbers and purchased_numbers
    await replace_provider_numbers_in_db(
        pool,
        table_name="free_numbers",
        source_label=RUNEXIS_PROVIDER_LABEL,
        items=[RawNumberItem(full_number="74951112233", purchase_price=Decimal("500.00"))],
    )
    await replace_provider_numbers_in_db(
        pool,
        table_name="free_numbers",
        source_label=UIS_PROVIDER_LABEL,
        items=[RawNumberItem(full_number="74952223344", purchase_price=Decimal("600.00"))],
    )
    await replace_provider_numbers_in_db(
        pool,
        table_name="purchased_numbers",
        source_label=RUNEXIS_PROVIDER_LABEL,
        items=[RawNumberItem(full_number="74953334455")],
    )
    await replace_provider_numbers_in_db(
        pool,
        table_name="purchased_numbers",
        source_label=UIS_PROVIDER_LABEL,
        items=[RawNumberItem(full_number="74954445566")],
    )

    # Disable ONLY UIS in settings; Runexis stays enabled
    await save_group_settings(
        pool,
        NUMBERING_SETTINGS,
        {"runexis_enabled": True, "uis_enabled": False},
    )

    res = await clear_disabled_providers(pool)
    assert res["disabled_providers"] == [UIS_PROVIDER_ID]
    assert res["free_deleted"] == 1
    assert res["purchased_deleted"] == 1
    assert res["free_total"] == 1
    assert res["purchased_total"] == 1

    async with pool.acquire() as conn:
        free_sources = [r["source"] for r in await conn.fetch("SELECT source FROM block_numbering.free_numbers")]
        purch_sources = [r["source"] for r in await conn.fetch("SELECT source FROM block_numbering.purchased_numbers")]
        uis_free_stage = await conn.fetchrow(
            "SELECT status, rows_loaded FROM block_numbering.sync_stages WHERE stage_id = 'uis:03_free_enrich'"
        )
    assert free_sources == [RUNEXIS_PROVIDER_LABEL]
    assert purch_sources == [RUNEXIS_PROVIDER_LABEL]
    assert uis_free_stage["status"] == STAGE_STATUS_SKIPPED
    assert uis_free_stage["rows_loaded"] == 0

    # Calling again deletes 0 rows cleanly
    res2 = await clear_disabled_providers(pool)
    assert res2["free_deleted"] == 0
    assert res2["purchased_deleted"] == 0

    # Direct helper rejects invalid table name
    with pytest.raises(ValueError, match="Unsupported numbering table"):
        await delete_provider_numbers_in_db(pool, table_name="invalid_tbl", source_labels=["UIS"])

    # API action queues deduplicated worker command
    r1 = await client.post(
        f"/api/blocks/{NUMBERING_SYNC_BLOCK_ID}/actions/clear_disabled_providers",
        json={},
    )
    assert r1.status_code == 200
    body1 = r1.json()
    assert body1["mode"] == "worker"
    assert body1["deduplicated"] is False

    r2 = await client.post(
        f"/api/blocks/{NUMBERING_SYNC_BLOCK_ID}/actions/clear_disabled_providers",
        json={},
    )
    assert r2.status_code == 200
    body2 = r2.json()
    assert body2["mode"] == "worker"
    assert body2["deduplicated"] is True


@pytest.mark.asyncio
async def test_providers_rate_limit_wait_cap_zero_fails_fast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def _record_sleep(sec: float) -> None:
        sleeps.append(sec)

    monkeypatch.setattr(asyncio, "sleep", _record_sleep)

    # 1. Exolve HTTP 429 fails fast on 1st call when rate_limit_wait_cap=0.0
    ex_calls = 0

    def _ex_429(_req: httpx.Request) -> httpx.Response:
        nonlocal ex_calls
        ex_calls += 1
        return httpx.Response(429, headers={"Retry-After": "10"}, json={"message": "Too many requests"})

    async with ExolveApiClient(
        ExolveConfig(api_url="https://api.exolve.example", api_token="tok"),
        transport=httpx.MockTransport(_ex_429),
        rate_limit_wait_cap=0.0,
    ) as client:
        with pytest.raises(ExolveApiError) as exc_info:
            await client.post_readonly("/number/reference/v1/GetList", {})
        assert exc_info.value.status_code == 429
    assert ex_calls == 1

    # 2. UIS HTTP 429 and JSON-RPC -32029 fail fast on 1st call when rate_limit_wait_cap=0.0
    uis_http_calls = 0

    def _uis_429(_req: httpx.Request) -> httpx.Response:
        nonlocal uis_http_calls
        uis_http_calls += 1
        return httpx.Response(429, headers={"Retry-After": "10"}, text="rate limited")

    async with UisApiClient(
        UisConfig(api_url="https://dataapi.example.com/v2.0", access_token="tok"),
        transport=httpx.MockTransport(_uis_429),
        rate_limit_wait_cap=0.0,
    ) as client:
        with pytest.raises(UisApiError) as exc_info:
            await client.get_account()
        assert exc_info.value.status_code == 429
    assert uis_http_calls == 1

    uis_rpc_calls = 0

    def _uis_32029(_req: httpx.Request) -> httpx.Response:
        nonlocal uis_rpc_calls
        uis_rpc_calls += 1
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": "1",
                "error": {
                    "code": -32029,
                    "message": "Too many requests",
                    "data": {"mnemonic": "limit_exceeded", "metadata": {"limits": {"minute_reset": 5}}},
                },
            },
        )

    async with UisApiClient(
        UisConfig(api_url="https://dataapi.example.com/v2.0", access_token="tok"),
        transport=httpx.MockTransport(_uis_32029),
        rate_limit_wait_cap=0.0,
    ) as client:
        with pytest.raises(UisApiError) as exc_info:
            await client.get_account()
        assert exc_info.value.code == -32029
    assert uis_rpc_calls == 1

    # 3. Runexis HTTP 429 fails fast on 1st call when rate_limit_wait_cap=0.0
    rx_calls = 0

    def _rx_429(req: httpx.Request) -> httpx.Response:
        nonlocal rx_calls
        if req.url.path.endswith("/login"):
            return httpx.Response(200, json={"data": {"token": "jwt-1"}})
        rx_calls += 1
        return httpx.Response(429, headers={"Retry-After": "10"}, json={"message": "Too many requests"})

    async with RunexisApiClient(
        RunexisConfig(base_url="https://didapi.example.com", email="a@example.com", password="pw"),
        transport=httpx.MockTransport(_rx_429),
        rate_limit_wait_cap=0.0,
    ) as client:
        with pytest.raises(RunexisApiError) as exc_info:
            await client.get_me()
        assert exc_info.value.status_code == 429
    assert rx_calls == 1

    # 4. MCN HTTP 429 fails fast on 1st call when rate_limit_wait_cap=0.0
    mcn_calls = 0

    def _mcn_429(_req: httpx.Request) -> httpx.Response:
        nonlocal mcn_calls
        mcn_calls += 1
        return httpx.Response(429, headers={"Retry-After": "10"}, json={"message": "Too many requests"})

    async with McnApiClient(
        McnConfig(
            shop_api_url="https://shop.example.com",
            vpbx_api_url="https://vpbx.example.com",
            api_token="tok",
        ),
        transport=httpx.MockTransport(_mcn_429),
        rate_limit_wait_cap=0.0,
    ) as client:
        with pytest.raises(McnApiError) as exc_info:
            await client.shop_get("/api/protected/showcase/countries")
        assert exc_info.value.status_code == 429
    assert mcn_calls == 1

    # 5. SipOut HTTP 429 fails fast on 1st call when rate_limit_wait_cap=0.0
    sip_calls = 0

    def _sip_429(_req: httpx.Request) -> httpx.Response:
        nonlocal sip_calls
        sip_calls += 1
        return httpx.Response(429, headers={"Retry-After": "10"}, text="rate limited")

    async with SipoutApiClient(
        SipoutConfig(api_url="https://lk.sipout.example/userapi/", api_key="key"),
        transport=httpx.MockTransport(_sip_429),
        rate_limit_wait_cap=0.0,
    ) as client:
        with pytest.raises(SipoutApiError) as exc_info:
            await client.get_readonly("did", "get_cities")
        assert exc_info.value.status_code == 429
    assert sip_calls == 1

    assert sleeps == []


@pytest.mark.asyncio
async def test_wave3_pagination_silent_caps_and_connection_check_failures() -> None:
    # 1. Exolve concurrent slices returning silent cap (50 while chosen_limit=1000) ALL paginate completely
    slice_nums = {
        10230: [f"7901{1000000 + i:07d}" for i in range(120)],
        10231: [f"7902{1000000 + i:07d}" for i in range(120)],
        10232: [f"7903{1000000 + i:07d}" for i in range(5)],
    }

    def _exolve_silent_cap_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content.decode("utf-8") or "{}")
        if path == "/number/reference/v1/GetList":
            return httpx.Response(
                200,
                json={
                    "types": [{"type_id": 1104, "type_name": "DEF"}],
                    "categories": [{"category_id": 10000, "type_id": 1104, "category_name": "REGULAR"}],
                    "regions": [
                        {"region_id": 10084, "parent_region_id": 0, "region_code": "RU", "region_name": "Russia", "description": "Россия"},
                        {"region_id": 10232, "parent_region_id": 10084, "region_code": "R0", "region_name": "Small", "description": "Малый"},
                        {"region_id": 10230, "parent_region_id": 10084, "region_code": "R1", "region_name": "Big1", "description": "Большой 1"},
                        {"region_id": 10231, "parent_region_id": 10084, "region_code": "R2", "region_name": "Big2", "description": "Большой 2"},
                    ],
                },
            )
        if path == "/number/v1/GetFree":
            rid = int(body.get("region_id", 0))
            offset = int(body.get("offset", 0))
            # Server silently caps every response to 50 even when limit=1000 is requested
            eff = min(int(body.get("limit", 50)), 50)
            pool_nums = slice_nums.get(rid, [])
            page = pool_nums[offset : offset + eff]
            return httpx.Response(
                200,
                json={"numbers": [{"number_code": n, "install_fee": "100", "subscription_fee": "50"} for n in page]},
            )
        return httpx.Response(404)

    ex_provider = ExolveProvider(
        transport=httpx.MockTransport(_exolve_silent_cap_handler),
        rate_limit_wait_cap=0.01,
        free_concurrency=4,
    )

    async def _noop_cb(_p: str, _r: int | None, _d: str | None) -> None:
        return None

    ex_session, _ = await ex_provider.open_session(
        {"exolve_api_url": "https://api.exolve.example", "exolve_api_token": "tok"},
        _noop_cb,
    )
    try:
        ex_free = await ex_provider.fetch_free_numbers(ex_session, _noop_cb)
    finally:
        await ex_provider.close_session(ex_session)
    assert len(ex_free.items) == 245  # 5 + 120 + 120 (neither concurrent slice dropped rows!)

    # 2. UIS silent page cap (requested limit=10000, server returns 25/page, total_items=60)
    uis_all_nums = [f"7495{3000000 + i:07d}" for i in range(60)]

    def _uis_silent_cap_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        params = body["params"]
        if method == "get.account":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"data": [{"name": "SilentCap"}]}})
        if method == "get.available_virtual_numbers":
            offset = int(params.get("offset", 0))
            page = uis_all_nums[offset : offset + 25]
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "data": [{"phone_number": n, "onetime_payment": 100, "monthly_charge": 50} for n in page],
                        "metadata": {"total_items": len(uis_all_nums)},
                    },
                },
            )
        return httpx.Response(404)

    uis_provider = UisProvider(transport=httpx.MockTransport(_uis_silent_cap_handler), rate_limit_wait_cap=0.01)
    uis_session, _ = await uis_provider.open_session(
        {"uis_api_url": "https://dataapi.example.com/v2.0", "uis_access_token": "tok"},
        _noop_cb,
    )
    try:
        uis_free = await uis_provider.fetch_free_numbers(uis_session, _noop_cb)
    finally:
        await uis_provider.close_session(uis_session)
    assert len(uis_free.items) == 60

    # 3. Runexis check_runexis_connection forwards runexis_project_id to BOTH showcase & management,
    #    and returns ok=False when BOTH endpoints fail
    rx_seen_params: dict[str, dict[str, str]] = {}

    def _rx_proj_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1")
        if path == "/login":
            return httpx.Response(200, json={"data": {"token": "jwt-1"}})
        if path == "/me":
            return httpx.Response(200, json={"data": {"email": "p@example.com"}})
        if path == "/tariffs":
            return httpx.Response(200, json={"data": [], "meta": {"total": 0}})
        rx_seen_params[path] = dict(request.url.params)
        if path in ("/numbers/showcase", "/numbers/management"):
            return httpx.Response(200, json={"data": [], "meta": {"total": 7}})
        return httpx.Response(404)

    rx_ok = await check_runexis_connection(
        {
            "runexis_api_url": "https://didapi.example.com",
            "runexis_email": "p@example.com",
            "runexis_password": "pw",
            "runexis_project_id": "proj-uuid-42",
        },
        transport=httpx.MockTransport(_rx_proj_handler),
    )
    assert rx_ok.ok is True
    assert rx_seen_params["/numbers/showcase"].get("project_id") == "proj-uuid-42"
    assert rx_seen_params["/numbers/management"].get("project_id") == "proj-uuid-42"
    assert rx_ok.details["project_id"] == "proj-uuid-42"

    def _rx_both_fail(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1")
        if path == "/login":
            return httpx.Response(200, json={"data": {"token": "jwt-1"}})
        if path == "/me":
            return httpx.Response(200, json={"data": {"email": "p@example.com"}})
        if path == "/tariffs":
            return httpx.Response(200, json={"data": [], "meta": {"total": 0}})
        return httpx.Response(403, json={"message": "forbidden"})

    rx_fail = await check_runexis_connection(
        {
            "runexis_api_url": "https://didapi.example.com",
            "runexis_email": "p@example.com",
            "runexis_password": "pw",
        },
        transport=httpx.MockTransport(_rx_both_fail),
    )
    assert rx_fail.ok is False

    # 4. MCN invalid non-Mapping JSON on page 2 raises McnApiError (no silent truncation)
    def _mcn_bad_page2(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/protected/vpbx/settings":
            return httpx.Response(200, json={"totalCount": 1, "data": [{"accountId": 101}]})
        if request.url.path == "/api/protected/showcase/countries":
            return httpx.Response(200, json={"countries": [{"country_alpha_3": "RUS", "country_code": 643, "country_rus": "Россия"}]})
        if request.url.path == "/api/protected/showcase/numbers":
            page = int(request.url.params.get("pageNumber", "1"))
            if page == 1:
                return httpx.Response(
                    200,
                    json={
                        "totalNumbers": 50,
                        "numbers": [{"number": f"7495{4000000 + i:07d}", "price": 100} for i in range(25)],
                    },
                )
            return httpx.Response(200, json=["invalid-not-a-dict"])
        return httpx.Response(404)

    mcn_provider = McnProvider(transport=httpx.MockTransport(_mcn_bad_page2), rate_limit_wait_cap=0.01)
    mcn_session, _ = await mcn_provider.open_session(
        {
            "mcn_shop_api_url": "https://shop.example.com",
            "mcn_vpbx_api_url": "https://vpbx.example.com",
            "mcn_api_token": "tok",
        },
        _noop_cb,
    )
    try:
        with pytest.raises(McnApiError, match="Неожиданный формат ответа"):
            await mcn_provider.fetch_free_numbers(mcn_session, _noop_cb)
    finally:
        await mcn_provider.close_session(mcn_session)

    # 5. SipOut check_sipout_connection returns ok=False when BOTH free_list and connected_list fail
    def _sip_both_fail(request: httpx.Request) -> httpx.Response:
        action = request.url.params.get("action")
        if action == "get_cities":
            return httpx.Response(200, json={"result": "ok", "data": {"cities": [], "regions": []}})
        return httpx.Response(200, json={"result": "bad", "err": "forbidden", "err_text": "denied"})

    sip_fail = await check_sipout_connection(
        {"sipout_api_url": "https://lk.sipout.example/userapi/", "sipout_api_key": "secret-k"},
        transport=httpx.MockTransport(_sip_both_fail),
    )
    assert sip_fail.ok is False


@pytest.mark.asyncio
async def test_wave3_single_final_sse_live_reenrich_and_stable_stage_order(
    numbering_app: tuple[AsyncClient, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, app = numbering_app
    pool = app.state.db.require_pool()

    # 1. Track notify_numbering_block calls during 2-provider sync -> NO premature mid-loop ok for free_numbers
    import blocks.numbering.sync_service as sync_mod

    orig_notify = sync_mod.notify_numbering_block
    notify_log: list[tuple[str, str]] = []

    async def _recording_notify(
        p: Any,
        *,
        block_id: str,
        sync_status: str = "ok",
        row_count_estimate: int | None = None,
        last_error: str | None = None,
    ) -> int:
        notify_log.append((block_id, sync_status))
        return await orig_notify(
            p,
            block_id=block_id,
            sync_status=sync_status,
            row_count_estimate=row_count_estimate,
            last_error=last_error,
        )

    monkeypatch.setattr(sync_mod, "notify_numbering_block", _recording_notify)

    class _StubProvider:
        def __init__(self, pid: str, label: str, num: str) -> None:
            self.id = pid
            self.label = label
            self._num = num

        def is_configured(self, _raw: Any) -> tuple[bool, str]:
            return True, "OK"

        async def open_session(self, _raw: Any, _cb: Any) -> tuple[dict[str, Any], str]:
            return {}, "ok"

        async def fetch_free_numbers(self, _s: Any, _cb: Any) -> ProviderFetchResult:
            # Verify provider #1 did NOT prematurely emit sync_status="ok" for numbering_free before provider #2 runs
            if self.id == "p_two":
                assert (NUMBERING_FREE_BLOCK_ID, "ok") not in notify_log
            return ProviderFetchResult(items=[RawNumberItem(full_number=self._num)], details="ok")

        async def fetch_purchased_numbers(self, _s: Any, _cb: Any) -> ProviderFetchResult:
            return ProviderFetchResult(items=[], details="ok")

        async def close_session(self, _s: Any) -> None:
            return None

    p1 = _StubProvider("p_one", "ProvOne", "74955000001")
    p2 = _StubProvider("p_two", "ProvTwo", "74955000002")
    sync_res = await run_numbering_sync(pool, scope="free", providers=(p1, p2))
    assert sync_res["errors"] == []
    free_notifies = [st for bid, st in notify_log if bid == NUMBERING_FREE_BLOCK_ID]
    assert free_notifies == ["ok"], f"Expected exactly 1 final ok notify for numbering_free, got {free_notifies}"

    # 2. Live progress in reenrich_all_numbering_tables calls tracker.start & populates sync_history with started_at/finished_at
    notify_log.clear()
    reenrich_res = await reenrich_all_numbering_tables(pool, providers=(p1, p2))
    assert reenrich_res["free_total"] >= 2
    async with pool.acquire() as conn:
        hist_row = await conn.fetchrow(
            """
            SELECT status, progress, started_at, finished_at, duration_sec
            FROM block_numbering.sync_history
            WHERE source = 'ProvOne' AND stage_order = 3
            ORDER BY id DESC
            LIMIT 1
            """
        )
    assert hist_row is not None
    assert hist_row["status"] == STAGE_STATUS_DONE
    assert hist_row["progress"] == "100%"
    assert hist_row["started_at"] is not None
    assert hist_row["finished_at"] is not None
    assert hist_row["duration_sec"] is not None

    # 3. Stable provider ordering in numbering_sync (Этапы синхронизации): alphabetical by source, stages 1..5 per source
    async with pool.acquire() as conn:
        await conn.execute("TRUNCATE block_numbering.sync_stages")
    await startup_seed_numbering_sync_stages(pool)
    stages_resp = await client.post(f"/api/blocks/{NUMBERING_SYNC_BLOCK_ID}/rows", json={})
    assert stages_resp.status_code == 200
    rows = stages_resp.json()["rows"]
    assert len(rows) == 30
    sources_seq = [r["source"] for r in rows]
    expected_sources = (
        ["Finenumbers"] * 5
        + ["MCN Telecom"] * 5
        + ["MTS Exolve"] * 5
        + ["Runexis"] * 5
        + ["SipOut"] * 5
        + ["UIS"] * 5
    )
    assert sources_seq == expected_sources
    for i in range(0, 30, 5):
        group_stages = [r["stage"] for r in rows[i : i + 5]]
        assert [s.split(".", 1)[0] for s in group_stages] == ["1", "2", "3", "4", "5"]


@pytest.mark.asyncio
async def test_sync_resets_target_monitoring_stages_to_idle_on_start(
    numbering_app: tuple[AsyncClient, Any],
) -> None:
    _client, app = numbering_app
    pool = app.state.db.require_pool()

    snapshots: dict[str, dict[str, dict[str, Any]]] = {}

    class _InspectingProvider:
        def __init__(self, pid: str, label: str, num: str, *, snapshot_key: str | None = None) -> None:
            self.id = pid
            self.label = label
            self._num = num
            self._snapshot_key = snapshot_key

        def is_configured(self, _raw: Any) -> tuple[bool, str]:
            return True, "OK"

        async def open_session(self, _raw: Any, _cb: Any) -> tuple[dict[str, Any], str]:
            if self._snapshot_key is not None:
                async with pool.acquire() as conn:
                    rows = await conn.fetch(
                        "SELECT stage_id, status, progress, rows_loaded, started_at, finished_at, duration_sec, details "
                        "FROM block_numbering.sync_stages WHERE stage_id LIKE 'rst_%'"
                    )
                snapshots[self._snapshot_key] = {str(r["stage_id"]): dict(r) for r in rows}
            return {}, "ok"

        async def fetch_free_numbers(self, _s: Any, _cb: Any) -> ProviderFetchResult:
            return ProviderFetchResult(items=[RawNumberItem(full_number=self._num)], details="ok")

        async def fetch_purchased_numbers(self, _s: Any, _cb: Any) -> ProviderFetchResult:
            return ProviderFetchResult(items=[RawNumberItem(full_number=self._num)], details="ok")

        async def close_session(self, _s: Any) -> None:
            return None

    # 1. Initial full run populates all 10 stages (both providers) as Выполнено
    p1 = _InspectingProvider("rst_a", "ResetA", "74956000001")
    p2 = _InspectingProvider("rst_b", "ResetB", "74956000002")
    res1 = await run_numbering_sync(pool, scope="all", providers=(p1, p2))
    assert res1["errors"] == []

    # 2. Second full run ("sync_all"): while rst_a is in auth, rst_b's all 5 stages and rst_a's remaining stages are reset to Ожидание
    p1_snap = _InspectingProvider("rst_a", "ResetA", "74956000001", snapshot_key="full_run")
    res2 = await run_numbering_sync(pool, scope="all", providers=(p1_snap, p2))
    assert res2["errors"] == []

    snap_full = snapshots["full_run"]
    assert snap_full["rst_a:01_auth"]["status"] == STAGE_STATUS_RUNNING
    for sid in (
        "rst_a:02_free_fetch",
        "rst_a:03_free_enrich",
        "rst_a:04_purchased_fetch",
        "rst_a:05_purchased_enrich",
        "rst_b:01_auth",
        "rst_b:02_free_fetch",
        "rst_b:03_free_enrich",
        "rst_b:04_purchased_fetch",
        "rst_b:05_purchased_enrich",
    ):
        row = snap_full[sid]
        assert row["status"] == STAGE_STATUS_IDLE
        assert row["progress"] is None
        assert row["rows_loaded"] is None
        assert row["started_at"] is None
        assert row["finished_at"] is None
        assert row["duration_sec"] is None

    # 3. Single-provider run (provider_ids=("rst_a",)): resets ONLY rst_a; rst_b stays Выполнено with rows_loaded=1
    p1_single = _InspectingProvider("rst_a", "ResetA", "74956000001", snapshot_key="single_provider")
    res3 = await run_numbering_sync(
        pool,
        scope="all",
        providers=(p1_single, p2),
        provider_ids=("rst_a",),
    )
    assert res3["errors"] == []

    snap_single = snapshots["single_provider"]
    assert snap_single["rst_a:01_auth"]["status"] == STAGE_STATUS_RUNNING
    assert snap_single["rst_a:02_free_fetch"]["status"] == STAGE_STATUS_IDLE
    assert snap_single["rst_a:05_purchased_enrich"]["status"] == STAGE_STATUS_IDLE
    for sid in (
        "rst_b:01_auth",
        "rst_b:02_free_fetch",
        "rst_b:03_free_enrich",
        "rst_b:04_purchased_fetch",
        "rst_b:05_purchased_enrich",
    ):
        assert snap_single[sid]["status"] == STAGE_STATUS_DONE
    assert snap_single["rst_b:03_free_enrich"]["rows_loaded"] == 1

    # 4. Scope-limited run (scope="free", provider_ids=("rst_a",)): resets only stages 1-3, leaves 4-5 Выполнено
    p1_free = _InspectingProvider("rst_a", "ResetA", "74956000001", snapshot_key="free_only")
    res4 = await run_numbering_sync(
        pool,
        scope="free",
        providers=(p1_free, p2),
        provider_ids=("rst_a",),
    )
    assert res4["errors"] == []

    snap_free = snapshots["free_only"]
    assert snap_free["rst_a:01_auth"]["status"] == STAGE_STATUS_RUNNING
    assert snap_free["rst_a:02_free_fetch"]["status"] == STAGE_STATUS_IDLE
    assert snap_free["rst_a:03_free_enrich"]["status"] == STAGE_STATUS_IDLE
    assert snap_free["rst_a:04_purchased_fetch"]["status"] == STAGE_STATUS_DONE
    assert snap_free["rst_a:05_purchased_enrich"]["status"] == STAGE_STATUS_DONE


def test_finenumbers_inn_parsing_and_effective_intervals() -> None:
    assert parse_finenumbers_inns(None) == ()
    assert parse_finenumbers_inns("   ") == ()
    assert parse_finenumbers_inns("7700000001") == ("7700000001",)
    assert parse_finenumbers_inns(" 7700000001, 770000000002; 7700000001 ") == (
        "7700000001",
        "770000000002",
    )

    for bad in ("123456789", "12345678901", "770000000A", "7700000001, bad"):
        with pytest.raises(FinenumbersConfigError):
            parse_finenumbers_inns(bad)

    # Nested intervals: own1 [100..199], narrower other [120..149], even narrower own2 [130..135]
    effective = compute_effective_own_intervals(
        own_ranges=[
            (1, 100, 199),
            (3, 130, 135),
            (4, 200, 205),  # adjacent to 199 -> merges cleanly
        ],
        other_cuts_by_own_id={
            1: [(120, 149)],
        },
    )
    assert effective == [(100, 119), (130, 135), (150, 205)]


@pytest.mark.asyncio
async def test_finenumbers_provider_sync_connection_check_safety_and_auto_enqueue(
    numbering_app: tuple[AsyncClient, Any],
) -> None:
    from blocks.directories.numbering_collector import replace_numbering_table

    client, app = numbering_app
    pool = app.state.db.require_pool()
    own_inn = "7700000091"
    other_inn = "7700000092"

    # Seed synthetic Mintsifry ranges (narrower than fixture's 10M catch-all '495' range):
    # - own range 495 8000000..8000009 (10 numbers)
    # - narrower other-INN subrange 495 8000005..8000006 (2 numbers carved out)
    # - separate other-INN range 495 8000020..8000025
    # Effective own pool: 8 numbers (0, 1, 2, 3, 4, 7, 8, 9).
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO block_directories.numbering_resource (
                code, range_from, range_to, capacity, operator, gar_territory, inn,
                full_from, full_to, source_file
            )
            VALUES
                ('495', '8000000', '8000009', 10, 'ООО Свой Оператор', 'г. Москва', $1,
                 4958000000, 4958000009, 'ABC-4xx.csv'),
                ('495', '8000005', '8000006', 2, 'ООО Чужой Поддиапазон', 'г. Москва', $2,
                 4958000005, 4958000006, 'ABC-4xx.csv'),
                ('495', '8000020', '8000025', 6, 'ООО Другой Оператор', 'г. Москва', $2,
                 4958000020, 4958000025, 'ABC-4xx.csv')
            """,
            own_inn,
            other_inn,
        )
        await conn.execute("DELETE FROM block_rtu.equipment")
        await conn.execute("DELETE FROM core.sync_commands")

    # 1. Fail-closed when RTU equipment is empty
    empty_rtu_check = await check_finenumbers_connection({"finenumbers_inn": own_inn}, pool=pool)
    assert empty_rtu_check.ok is False
    assert "РТУ" in empty_rtu_check.message

    # 2. Seed RTU equipment:
    # - 74958000001 (active, own INN, client 'Клиент Альфа') -> Purchased
    # - 74958000002 (inactive, own INN, client 'Клиент Бета') -> Purchased (all terminal rows!)
    # - 74958000005 (active, carved-out other INN subrange) -> NOT Finenumbers
    # - 74958000020 (active, other INN) -> NOT Finenumbers
    # - 74958000003 (gateway type=1, not terminal) -> ignored, stays Free
    eq_rows = [
        (
            9001, True, "term-1", "Клиент Альфа", 6, "Оконечное оборудование", "74958000001",
            False, True, 1, "SIP", False, None, None, None, None, None, None,
            None, None, None, 2, None, None, None, None,
        ),
        (
            9002, False, "term-2", "Клиент Бета", 6, "Оконечное оборудование", "74958000002",
            False, True, 1, "SIP", False, None, None, None, None, None, None,
            None, None, None, 1, None, None, None, None,
        ),
        (
            9003, True, "term-3", "Клиент Чужой Вложенный", 6, "Оконечное оборудование", "74958000005",
            False, True, 1, "SIP", False, None, None, None, None, None, None,
            None, None, None, 1, None, None, None, None,
        ),
        (
            9004, True, "term-4", "Клиент Другой", 6, "Оконечное оборудование", "74958000020",
            False, True, 1, "SIP", False, None, None, None, None, None, None,
            None, None, None, 1, None, None, None, None,
        ),
        (
            9005, True, "gw-1", "Шлюз", 1, "Шлюз", "74958000003",
            True, True, 1, "SIP", False, None, None, None, None, None, None,
            None, None, None, 10, None, None, None, None,
        ),
    ]
    loaded_eq, changed_eq = await load_rtu_equipment_into_db_with_status(
        pool,
        incoming_group_records=[],
        equipment_records=eq_rows,
    )
    assert loaded_eq == 5 and changed_eq is True

    # Before finenumbers_inn is saved, RTU load should NOT have enqueued Finenumbers sync
    async with pool.acquire() as conn:
        pending_before = await conn.fetchval(
            "SELECT COUNT(*) FROM core.sync_commands WHERE action_id = 'sync_provider_finenumbers'"
        )
    assert pending_before == 0

    # 3. Connection test API endpoint injects `pool` and returns exact counts
    bad_inn_resp = await client.post(
        f"/api/block-groups/{NUMBERING_GROUP_ID}/settings/test-connection/finenumbers_local",
        json={"values": {"finenumbers_inn": "12345"}},
    )
    assert bad_inn_resp.status_code == 200
    assert bad_inn_resp.json()["ok"] is False

    ok_resp = await client.post(
        f"/api/block-groups/{NUMBERING_GROUP_ID}/settings/test-connection/finenumbers_local",
        json={"values": {"finenumbers_inn": own_inn}},
    )
    assert ok_resp.status_code == 200
    ok_body = ok_resp.json()
    assert ok_body["ok"] is True
    assert ok_body["details"]["effective_capacity"] == 8
    assert ok_body["details"]["purchased_count"] == 2
    assert ok_body["details"]["free_count"] == 6

    # 4. Save settings and run Finenumbers sync
    await save_group_settings(
        pool,
        app.state.registry.get_group_settings(NUMBERING_GROUP_ID),
        {"finenumbers_enabled": True, "finenumbers_inn": own_inn},
    )

    sync_res = await run_numbering_sync(
        pool,
        scope="all",
        provider_ids=(FINENUMBERS_PROVIDER_ID,),
    )
    assert sync_res["errors"] == []
    assert sync_res["configured_providers"] == 1
    assert sync_res["free_updated"] is True
    assert sync_res["purchased_updated"] is True

    async with pool.acquire() as conn:
        free_rows = await conn.fetch(
            """
            SELECT full_number, purchase_price, monthly_fee, operator
            FROM block_numbering.free_numbers
            WHERE source = $1
            ORDER BY full_number ASC
            """,
            FINENUMBERS_PROVIDER_LABEL,
        )
        purch_rows = await conn.fetch(
            """
            SELECT full_number, client, purchase_price, monthly_fee, operator
            FROM block_numbering.purchased_numbers
            WHERE source = $1
            ORDER BY full_number ASC
            """,
            FINENUMBERS_PROVIDER_LABEL,
        )

    assert [str(r["full_number"]) for r in free_rows] == [
        "74958000000",
        "74958000003",
        "74958000004",
        "74958000007",
        "74958000008",
        "74958000009",
    ]
    assert all(r["purchase_price"] == Decimal("0.00") for r in free_rows)
    assert all(r["monthly_fee"] == Decimal("0.00") for r in free_rows)
    assert all(r["operator"] == "ООО Свой Оператор" for r in free_rows)

    assert [(str(r["full_number"]), r["client"]) for r in purch_rows] == [
        ("74958000001", "Клиент Альфа"),
        ("74958000002", "Клиент Бета"),
    ]
    assert all(r["purchase_price"] == Decimal("0.00") for r in purch_rows)
    assert all(r["monthly_fee"] == Decimal("0.00") for r in purch_rows)
    assert all(r["operator"] == "ООО Свой Оператор" for r in purch_rows)

    # 5. Capacity safety cap fails cleanly without wiping existing Finenumbers rows
    capped_res = await run_numbering_sync(
        pool,
        scope="all",
        providers=(FinenumbersProvider(max_expanded_numbers=5),),
    )
    assert len(capped_res["errors"]) == 1
    assert "защитный лимит" in capped_res["errors"][0]
    async with pool.acquire() as conn:
        preserved_free = await conn.fetchval(
            "SELECT COUNT(*) FROM block_numbering.free_numbers WHERE source = $1",
            FINENUMBERS_PROVIDER_LABEL,
        )
        preserved_purch = await conn.fetchval(
            "SELECT COUNT(*) FROM block_numbering.purchased_numbers WHERE source = $1",
            FINENUMBERS_PROVIDER_LABEL,
        )
    assert preserved_free == 6
    assert preserved_purch == 2

    # 6. Auto-enqueue on RTU equipment change + deduplication
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM core.sync_commands")
    eq_rows_updated = eq_rows + [
        (
            9006, True, "term-6", "Клиент Гамма", 6, "Оконечное оборудование", "74958000004",
            False, True, 1, "SIP", False, None, None, None, None, None, None,
            None, None, None, 1, None, None, None, None,
        )
    ]
    _, changed2 = await load_rtu_equipment_into_db_with_status(
        pool,
        incoming_group_records=[],
        equipment_records=eq_rows_updated,
    )
    assert changed2 is True
    cmd1 = await enqueue_finenumbers_sync_if_configured(pool)
    assert cmd1 is not None
    async with pool.acquire() as conn:
        pending_cmds = await conn.fetch(
            """
            SELECT id, block_id, action_id, status
            FROM core.sync_commands
            WHERE action_id = 'sync_provider_finenumbers'
            """
        )
    assert len(pending_cmds) == 1
    assert pending_cmds[0]["id"] == cmd1
    assert pending_cmds[0]["block_id"] == NUMBERING_SYNC_BLOCK_ID

    # 6b. Auto-enqueue on Mintsifry numbering_resource replacement
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM core.sync_commands")
    await replace_numbering_table(
        pool,
        [
            ("495", "8000000", "8000009", 10, "ООО Свой Оператор", "г. Москва", own_inn, 4958000000, 4958000009, "ABC-4xx.csv"),
        ],
    )
    async with pool.acquire() as conn:
        mintsifry_cmds = await conn.fetch(
            """
            SELECT block_id, action_id
            FROM core.sync_commands
            WHERE action_id = 'sync_provider_finenumbers'
            """
        )
    assert len(mintsifry_cmds) == 1
    assert mintsifry_cmds[0]["block_id"] == NUMBERING_SYNC_BLOCK_ID

    # 7. Worker action deduplication across free / purchased / sync blocks
    for block_id in (NUMBERING_FREE_BLOCK_ID, NUMBERING_PURCHASED_BLOCK_ID, NUMBERING_SYNC_BLOCK_ID):
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM core.sync_commands")
        r1 = await client.post(f"/api/blocks/{block_id}/actions/sync_provider_finenumbers", json={})
        assert r1.status_code == 200
        assert r1.json()["deduplicated"] is False
        r2 = await client.post(f"/api/blocks/{block_id}/actions/sync_provider_finenumbers", json={})
        assert r2.status_code == 200
        assert r2.json()["deduplicated"] is True

    # 8. Disabling Finenumbers stops auto-enqueue and allows clear_disabled_providers cleanup
    await save_group_settings(
        pool,
        app.state.registry.get_group_settings(NUMBERING_GROUP_ID),
        {"finenumbers_enabled": False},
    )
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM core.sync_commands")
    assert await enqueue_finenumbers_sync_if_configured(pool) is None

    clear_res = await clear_disabled_providers(pool)
    assert FINENUMBERS_PROVIDER_ID in clear_res["disabled_providers"]
    assert clear_res["free_deleted"] == 6
    assert clear_res["purchased_deleted"] == 2




