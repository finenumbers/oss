from __future__ import annotations

import base64
import io
import json
from decimal import Decimal
from typing import Any
from urllib.parse import quote

import httpx
import openpyxl
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.core.settings_store import save_group_settings
from app.main import create_app
from blocks.numbering.config import (
    NUMBERING_FREE_BLOCK_ID,
    NUMBERING_GROUP_ID,
    NUMBERING_PURCHASED_BLOCK_ID,
    NUMBERING_SYNC_BLOCK_ID,
    STAGE_STATUS_DONE,
    STAGE_STATUS_IDLE,
    STAGE_STATUS_SKIPPED,
    VIEW_SYNC_HISTORY,
    VIEW_SYNC_STAGES,
)
from blocks.numbering.providers.base import normalize_ru_phone, to_decimal_price
from blocks.numbering.providers.runexis import (
    RUNEXIS_DEFAULT_URL,
    RUNEXIS_PROVIDER_LABEL,
    RunexisConfigError,
    RunexisProvider,
    TariffPriceMatrix,
    check_runexis_connection,
    decode_data_uri_csv,
    normalize_runexis_base_url,
    parse_showcase_csv,
)
from blocks.numbering.sync_service import (
    enqueue_numbering_reenrich_if_nonempty,
    reenrich_all_numbering_tables,
    run_numbering_sync,
)
from tests.conftest import bypass_auth_for_test


def _make_mock_runexis_transport(
    *,
    expected_email: str = "partner@example.com",
    expected_password: str = "secret-pass",
    fail_showcase_csv: bool = False,
    reject_limit_over: int | None = None,
    management_status_code: int = 200,
    expire_first_token_once: bool = False,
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
            "tariff": {"id": tariff_uuid, "name": "Base", "purchase_price": 1500, "rent_price": 450.5},
            "mera_price": 1500,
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

        if request.method == "POST" and path == "/api/v1/numbers/showcase/file":
            if fail_showcase_csv:
                return httpx.Response(
                    500,
                    json={"code": 500, "message": "CSV export unavailable", "success": False},
                )
            csv_body = (
                "code,number,city,class,number_type,purchase_price,rent_price\n"
                "495,1112233,Москва,Золотой,abc,1500,450.50\n"
                "901,7770000,Москва,Простой,def,300,199.90\n"
            )
            encoded = base64.b64encode(csv_body.encode("utf-8")).decode("ascii")
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "name": "report.csv",
                        "content": f"data:text/csv;base64,{encoded}",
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


def test_decode_and_parse_showcase_csv_variants() -> None:
    raw_csv = "code;number;city;purchase_price;rent_price\n495;1234567;Москва;1000;250,5\n"
    percent_uri = f"data:text/csv;charset=utf-8,{quote(raw_csv)}"
    assert "495;1234567" in decode_data_uri_csv(percent_uri)

    items = parse_showcase_csv(decode_data_uri_csv(percent_uri))
    assert len(items) == 1
    assert items[0].full_number == "74951234567"
    assert items[0].purchase_price == Decimal("1000.00")
    assert items[0].monthly_fee == Decimal("250.50")

    matrix = TariffPriceMatrix()
    matrix.add_entry(
        {
            "city_id": 58,
            "city_name": "Москва",
            "city_code": "495",
            "class": {"id": 0},
            "purchase_price": 700,
            "rent_price": 190,
        }
    )
    csv_missing_prices = "code,number,city,purchase_price,rent_price\n495,7654321,Москва,,\n"
    items2 = parse_showcase_csv(csv_missing_prices, price_matrix=matrix)
    assert len(items2) == 1
    assert items2[0].purchase_price == Decimal("700.00")
    assert items2[0].monthly_fee == Decimal("190.00")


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
async def test_runexis_provider_fallbacks_and_token_refresh() -> None:
    transport, seen = _make_mock_runexis_transport(
        fail_showcase_csv=True,
        reject_limit_over=100,
        management_status_code=403,
        expire_first_token_once=True,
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
        assert set(by_num.keys()) == {"74951112233", "79017770000"}
        assert by_num["74951112233"].purchase_price == Decimal("1500.00")
        assert by_num["74951112233"].monthly_fee == Decimal("450.50")
        # Tariff matrix filled missing tariff on 79017770000!
        assert by_num["79017770000"].purchase_price == Decimal("300.00")
        assert by_num["79017770000"].monthly_fee == Decimal("199.90")

        purchased_res = await provider.fetch_purchased_numbers(session, _noop_progress)
        assert len(purchased_res.items) == 1
        assert purchased_res.items[0].full_number == "74955556677"
        # Filled via tariff matrix because /numbers/management returned 403
        assert purchased_res.items[0].purchase_price == Decimal("1500.00")
        assert purchased_res.items[0].monthly_fee == Decimal("450.50")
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
                    "DELETE FROM core.sync_commands WHERE block_id = $1",
                    NUMBERING_SYNC_BLOCK_ID,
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
    assert "itoolabs" in group_ids
    assert NUMBERING_GROUP_ID in group_ids
    assert group_ids.index(NUMBERING_GROUP_ID) == group_ids.index("itoolabs") + 1

    expected_labels = [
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
    for bid in (NUMBERING_FREE_BLOCK_ID, NUMBERING_PURCHASED_BLOCK_ID):
        meta_resp = await client.get(f"/api/blocks/{bid}/meta")
        assert meta_resp.status_code == 200
        cols = meta_resp.json()["columns"]
        assert [c["label"] for c in cols] == expected_labels

    sync_meta_resp = await client.get(f"/api/blocks/{NUMBERING_SYNC_BLOCK_ID}/meta")
    assert sync_meta_resp.status_code == 200
    sync_meta = sync_meta_resp.json()
    assert [v["id"] for v in sync_meta["views"]] == [VIEW_SYNC_STAGES, VIEW_SYNC_HISTORY]
    assert [a["id"] for a in sync_meta["actions"]] == [
        "sync_all",
        "sync_free",
        "sync_purchased",
        "recalculate",
    ]


@pytest.mark.asyncio
async def test_numbering_full_sync_enrichment_multi_source_and_export(
    numbering_app: tuple[AsyncClient, Any],
) -> None:
    client, app = numbering_app
    pool = app.state.db.require_pool()

    # 1. Unconfigured run marks stages skipped without error
    skip_res = await run_numbering_sync(pool, scope="all")
    assert skip_res["errors"] == []
    assert skip_res["configured_providers"] == 0
    stages_q = await client.post(f"/api/blocks/{NUMBERING_SYNC_BLOCK_ID}/rows", json={})
    assert stages_q.status_code == 200
    assert len(stages_q.json()["rows"]) == 5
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

    # 6. Verify Sync stages board & history view
    stages_after = await client.post(f"/api/blocks/{NUMBERING_SYNC_BLOCK_ID}/rows", json={})
    assert stages_after.status_code == 200
    stage_rows = stages_after.json()["rows"]
    assert len(stage_rows) == 5
    assert all(r["status"] == STAGE_STATUS_DONE for r in stage_rows)
    assert stage_rows[0]["stage"].startswith("1.")
    assert stage_rows[4]["stage"].startswith("5.")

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
