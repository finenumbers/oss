from __future__ import annotations

import io
import json
from decimal import Decimal
from typing import Any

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
    STAGE_STATUS_SKIPPED,
    VIEW_SYNC_HISTORY,
    VIEW_SYNC_STAGES,
)
from blocks.numbering.enrichment import match_mintsifry_ranges_sweep
from blocks.numbering.providers.base import normalize_ru_phone, to_decimal_price
from blocks.numbering.providers.runexis import (
    RUNEXIS_DEFAULT_URL,
    RUNEXIS_PROVIDER_LABEL,
    RunexisApiClient,
    RunexisApiError,
    RunexisConfig,
    RunexisConfigError,
    RunexisProvider,
    TariffPriceMatrix,
    check_runexis_connection,
    normalize_runexis_base_url,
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
        meta_body = meta_resp.json()
        cols = meta_body["columns"]
        assert [c["label"] for c in cols] == expected_labels
        assert [a["id"] for a in meta_body["actions"]] == [
            "sync_now",
            "sync_provider_runexis",
            "sync_provider_uis",
        ]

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
        "recalculate",
    ]

    settings_resp = await client.get(f"/api/block-groups/{NUMBERING_GROUP_ID}/settings")
    assert settings_resp.status_code == 200
    settings_body = settings_resp.json()
    test_ids = [ct["id"] for ct in settings_body["connection_tests"]]
    assert test_ids == ["runexis_did_api", "uis_data_api"]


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
    assert len(stages_q.json()["rows"]) == 10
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

    # 6. Verify Sync stages board & history view (Runexis stages done, UIS stages untouched/skipped)
    stages_after = await client.post(f"/api/blocks/{NUMBERING_SYNC_BLOCK_ID}/rows", json={})
    assert stages_after.status_code == 200
    stage_rows = stages_after.json()["rows"]
    assert len(stage_rows) == 10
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
