from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.core.block_contract import BlockDefinition, CollectorContext, CollectorSpec, ColumnSpec
from app.core.registry import BlockRegistry
from app.core.schedule_settings import build_collector_schedule_fields
from app.live_poller import LiveBlockPoller
from app.main import create_app
from blocks.rtu.calls_block import RTU_CALLS_BLOCK
from blocks.rtu.calls_collector import (
    CALL_CATEGORY_INCOMING,
    CALL_CATEGORY_OUTGOING,
    CALL_CATEGORY_PHANTOM,
    CALL_STATE_CONNECTED,
    CALL_STATE_TRYING,
    build_active_call_records,
    classify_call_category,
    load_rtu_active_calls_into_db,
    lookup_party_description,
    normalize_call_state,
    parse_duration_seconds,
    parse_rtu_api_timestamp,
    resolve_rtu_call_tables,
)
from blocks.variables.tariffs_seed import INITIAL_TARIFF_RECORDS
from blocks.variables.tariffs_service import build_tariff_lookup_index
from tests.conftest import bypass_auth_for_test


def test_resolve_rtu_call_tables_by_path_and_fallback_title() -> None:
    objects = [
        {
            "object_id": "08.2516.01",
            "type": "table",
            "title": "Транзитные вызовы (ПКомм)",
            "path": "Подсистема коммутации;Мониторинг ПКомм;Данные по модулям;;Конференции Class 4",
        },
        {
            "object_id": "08.2519.01",
            "type": "table",
            "title": "Транзитные вызовы (ПУпр)",
            "path": "Подсистема коммутации;Мониторинг ПКомм;Данные по модулям;;Вызовы",
        },
    ]
    assert resolve_rtu_call_tables(objects) == ("08.2519.01", "08.2516.01")

    fallback_objects = [
        {"object_id": "10.1", "type": "table", "title": "Транзитные вызовы (ПУпр)", "path": "Other"},
        {"object_id": "10.2", "type": "table", "title": "Транзитные вызовы (ПКомм)", "path": "Other"},
    ]
    assert resolve_rtu_call_tables(fallback_objects) == ("10.1", "10.2")

    with pytest.raises(RuntimeError, match="Транзитные вызовы"):
        resolve_rtu_call_tables([{"object_id": "1", "type": "table", "title": "Другое", "path": "x"}])


def test_parse_rtu_api_timestamp_and_duration_helpers() -> None:
    assert parse_rtu_api_timestamp("21.12.2026 03:29:10") == datetime(2026, 12, 21, 3, 29, 10)
    assert parse_rtu_api_timestamp("2026-12-21 03:29:10") == datetime(2026, 12, 21, 3, 29, 10)
    assert parse_rtu_api_timestamp("00.00.00 00:00:00") is None
    assert parse_rtu_api_timestamp("00:00:00") is None
    assert parse_rtu_api_timestamp("") is None
    assert parse_rtu_api_timestamp(None) is None

    assert parse_duration_seconds("216", "00:03:35") == 216
    assert parse_duration_seconds("0", "00:00:00") == 0
    assert parse_duration_seconds(None, "00:03:35") == 215
    assert parse_duration_seconds("", "01:02:03") == 3723
    assert parse_duration_seconds(None, None) is None


def test_lookup_party_description_strict_rtu_only() -> None:
    desc_map = {
        "73430000030": "Клиент ООО Тест",
        "84950000067": "Офис Москва",
    }
    assert lookup_party_description("73430000030", desc_map) == "Клиент ООО Тест"
    assert lookup_party_description("83430000030", desc_map) == "Клиент ООО Тест"
    assert lookup_party_description("74950000067", desc_map) == "Офис Москва"
    assert lookup_party_description("79000000074", desc_map) is None
    assert lookup_party_description(None, desc_map) is None


def test_classify_call_category_rules() -> None:
    assert classify_call_category("Клиент А", None) == CALL_CATEGORY_OUTGOING
    assert classify_call_category("Клиент А", "Клиент Б") == CALL_CATEGORY_OUTGOING
    assert classify_call_category(None, "Клиент Б") == CALL_CATEGORY_INCOMING
    assert classify_call_category("   ", "Клиент Б") == CALL_CATEGORY_INCOMING
    assert classify_call_category(None, None) == CALL_CATEGORY_PHANTOM
    assert classify_call_category("", "   ") == CALL_CATEGORY_PHANTOM


def test_build_active_call_records_joins_pupr_and_pkomm() -> None:
    pupr_rows = [
        {
            "ts_conf_id": "conf-connected",
            "call_state": "connected",
            "incoming_gateway_id": "597",
            "incoming_gateway_name": "ClientTrunk_10",
            "setup_time": "21.12.2026 03:25:50",
            "connect_time": "21.12.2026 03:25:52",
            "incall_time": "216",
            "dialpeer": "DP_Region_01",
            "outgoing_gateway_id": "846",
            "outgoing_gateway_name": "Carrier_GW_02",
            "outgoing_src_number": "73430000030",
            "outgoing_dst_number": "79000000075",
        },
        {
            "ts_conf_id": "conf-trying",
            "call_state": "trying",
            "incoming_gateway_id": "597",
            "incoming_gateway_name": "ClientTrunk_10",
            "setup_time": "21.12.2026 03:27:43",
            "connect_time": "00.00.00 00:00:00",
            "incall_time": "0",
            "dialpeer": None,
            "outgoing_gateway_id": "0",
            "outgoing_gateway_name": None,
            "outgoing_src_number": None,
            "outgoing_dst_number": None,
        },
    ]
    pkomm_rows = [
        {
            "conf_id": "conf-connected",
            "setup_time": "21.12.2026 03:25:50",
            "connect_time": "21.12.2026 03:25:52",
            "duration": "00:03:35",
            "from_address": "198.51.100.67:5060",
            "to_address": "203.0.113.177:5062",
            "to_src_num": "73430000030",
            "to_dst_num": "79000000075",
        },
        {
            "conf_id": "conf-trying",
            "setup_time": "21.12.2026 03:27:43",
            "connect_time": "00:00:00",
            "duration": "00:00:00",
            "from_address": "198.51.100.67:5060",
            "to_address": "203.0.113.177:5062",
            "to_src_num": "73430000030",
            "to_dst_num": "79000000080",
        },
        {
            "conf_id": "conf-pkomm-only",
            "setup_time": "21.12.2026 03:28:00",
            "connect_time": "21.12.2026 03:28:05",
            "duration": "00:00:12",
            "from_address": "10.0.0.1:5060",
            "to_address": "10.0.0.2:5060",
            "to_src_num": "79000001122",
            "to_dst_num": "73430000030",
        },
        {
            "conf_id": "conf-phantom",
            "setup_time": "21.12.2026 03:28:30",
            "connect_time": "00:00:00",
            "duration": "00:00:00",
            "from_address": "10.0.0.3:5060",
            "to_address": "10.0.0.4:5060",
            "to_src_num": "79000001122",
            "to_dst_num": "79000003344",
        },
    ]
    desc_map = {"73430000030": "Клиент Тест"}

    records = build_active_call_records(
        pupr_rows=pupr_rows,
        pkomm_rows=pkomm_rows,
        description_by_number=desc_map,
    )
    assert len(records) == 4

    by_id = {rec[0]: rec for rec in records}

    rec_conn = by_id["conf-connected"]
    assert rec_conn == (
        "conf-connected",
        CALL_CATEGORY_OUTGOING,
        CALL_STATE_CONNECTED,
        datetime(2026, 12, 21, 3, 25, 50),
        datetime(2026, 12, 21, 3, 25, 52),
        "73430000030",
        "Клиент Тест",
        "79000000075",
        None,
        None,
        216,
        "ClientTrunk_10",
        "Carrier_GW_02",
        "DP_Region_01",
        "198.51.100.67:5060",
        "203.0.113.177:5062",
    )

    rec_try = by_id["conf-trying"]
    assert rec_try == (
        "conf-trying",
        CALL_CATEGORY_OUTGOING,
        CALL_STATE_TRYING,
        datetime(2026, 12, 21, 3, 27, 43),
        None,
        "73430000030",
        "Клиент Тест",
        "79000000080",
        None,
        None,
        0,
        "ClientTrunk_10",
        None,
        None,
        "198.51.100.67:5060",
        "203.0.113.177:5062",
    )

    rec_pkomm = by_id["conf-pkomm-only"]
    assert rec_pkomm[1] == CALL_CATEGORY_INCOMING
    assert rec_pkomm[2] == CALL_STATE_CONNECTED
    assert rec_pkomm[6] is None
    assert rec_pkomm[8] == "Клиент Тест"
    assert rec_pkomm[10] == 12

    rec_phantom = by_id["conf-phantom"]
    assert rec_phantom[1] == CALL_CATEGORY_PHANTOM
    assert rec_phantom[6] is None
    assert rec_phantom[8] is None
    assert normalize_call_state(None, connect_time=None, duration_sec=0) == CALL_STATE_TRYING

    # With tariff_index provided: direction is populated strictly for Outgoing calls (ABC + digits)
    tariff_index = build_tariff_lookup_index(
        [
            {"direction": r[0], "abc": r[2], "digits": r[3], "tariff_type": r[5], "price": r[6]}
            for r in INITIAL_TARIFF_RECORDS
        ]
    )
    records_with_dir = build_active_call_records(
        pupr_rows=pupr_rows,
        pkomm_rows=pkomm_rows,
        description_by_number=desc_map,
        tariff_index=tariff_index,
    )
    by_id_dir = {rec[0]: rec for rec in records_with_dir}
    assert by_id_dir["conf-connected"][9] == "Мобильные РФ"
    assert by_id_dir["conf-trying"][9] == "Мобильные РФ"
    assert by_id_dir["conf-pkomm-only"][9] is None  # Incoming
    assert by_id_dir["conf-phantom"][9] is None  # Phantom


def test_rtu_calls_block_contract_and_no_background_schedule_fields() -> None:
    assert RTU_CALLS_BLOCK.id == "rtu_calls"
    assert RTU_CALLS_BLOCK.title == "Активные"
    assert RTU_CALLS_BLOCK.default_sort_column == "setup_time"
    assert RTU_CALLS_BLOCK.default_sort_dir == "desc"
    assert RTU_CALLS_BLOCK.collector is not None
    assert RTU_CALLS_BLOCK.collector.is_on_demand_only is True
    assert RTU_CALLS_BLOCK.collector.on_demand_interval_seconds == 3.0
    assert build_collector_schedule_fields(RTU_CALLS_BLOCK) == ()

    labels = [c.label for c in RTU_CALLS_BLOCK.columns]
    assert labels == [
        "Категория",
        "Состояние вызова",
        "Время начала",
        "Время соединения",
        "А-номер",
        "Сторона A",
        "Б-номер",
        "Сторона Б",
        "Направление",
        "Секунды",
        "Инициирующее устройство",
        "Терминирующее устройство",
        "Объект набора",
        "Инициатор",
        "Терминатор",
    ]
    assert len(RTU_CALLS_BLOCK.row_highlights) == 2
    assert RTU_CALLS_BLOCK.row_highlights[0].column == "category"
    assert RTU_CALLS_BLOCK.row_highlights[0].equals == CALL_CATEGORY_PHANTOM
    assert RTU_CALLS_BLOCK.row_highlights[0].tone == "success"
    assert RTU_CALLS_BLOCK.row_highlights[1].column == "call_state"
    assert RTU_CALLS_BLOCK.row_highlights[1].equals == CALL_STATE_TRYING
    assert RTU_CALLS_BLOCK.row_highlights[1].tone == "info"


@pytest_asyncio.fixture
async def rtu_calls_client():
    app = create_app(discover_blocks=True)
    bypass_auth_for_test(app)
    async with app.router.lifespan_context(app):
        pool = app.state.db.require_pool()
        async with pool.acquire() as conn:
            saved_calls = await conn.fetch("SELECT * FROM block_rtu.active_calls")
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            try:
                yield client, app
            finally:
                async with pool.acquire() as conn:
                    async with conn.transaction():
                        await conn.execute("DELETE FROM block_rtu.active_calls")
                        if saved_calls:
                            cols = list(saved_calls[0].keys())
                            await conn.copy_records_to_table(
                                "active_calls",
                                schema_name="block_rtu",
                                records=[tuple(r[c] for c in cols) for r in saved_calls],
                                columns=cols,
                            )


@pytest.mark.asyncio
async def test_rtu_calls_api_query_meta_sort_and_settings(rtu_calls_client) -> None:
    client, app = rtu_calls_client
    pool = app.state.db.require_pool()

    records = [
        (
            "c-old",
            CALL_CATEGORY_OUTGOING,
            CALL_STATE_CONNECTED,
            datetime(2026, 12, 21, 3, 20, 0),
            datetime(2026, 12, 21, 3, 20, 4),
            "73430000030",
            "Клиент А",
            "79000000075",
            None,
            None,
            120,
            "ClientTrunk_10",
            "Carrier_GW_02",
            "DP_Test",
            "198.51.100.67:5060",
            "203.0.113.177:5062",
        ),
        (
            "c-new",
            CALL_CATEGORY_OUTGOING,
            CALL_STATE_TRYING,
            datetime(2026, 12, 21, 3, 29, 10),
            None,
            "73430000030",
            "Клиент А",
            "79000000080",
            None,
            None,
            0,
            "ClientTrunk_10",
            None,
            None,
            "198.51.100.67:5060",
            "203.0.113.177:5062",
        ),
    ]
    loaded = await load_rtu_active_calls_into_db(pool, records=records)
    assert loaded == 2

    meta_resp = await client.get("/api/blocks/rtu_calls/meta")
    assert meta_resp.status_code == 200
    meta = meta_resp.json()
    assert meta["title"] == "Активные"
    assert meta["default_sort"] == {"column": "setup_time", "direction": "desc"}
    assert meta["row_highlights"] == [
        {"column": "category", "equals": CALL_CATEGORY_PHANTOM, "tone": "success"},
        {"column": "call_state", "equals": CALL_STATE_TRYING, "tone": "info"},
    ]

    query_resp = await client.post("/api/blocks/rtu_calls/rows", json={})
    assert query_resp.status_code == 200
    data = query_resp.json()
    assert data["table_total"] == 2
    assert [r["conf_id"] for r in data["rows"]] == ["c-new", "c-old"]
    assert data["rows"][0]["category"] == CALL_CATEGORY_OUTGOING
    assert data["rows"][0]["setup_time"] == "2026-12-21T03:29:10"
    assert data["rows"][0]["connect_time"] is None
    assert data["rows"][0]["call_state"] == CALL_STATE_TRYING
    assert data["rows"][1]["setup_time"] == "2026-12-21T03:20:00"
    assert data["rows"][1]["connect_time"] == "2026-12-21T03:20:04"
    assert data["rows"][1]["initiator_addr"] == "198.51.100.67:5060"
    assert data["rows"][1]["terminator_addr"] == "203.0.113.177:5062"

    xlsx_resp = await client.post("/api/blocks/rtu_calls/export/xlsx", json={})
    assert xlsx_resp.status_code == 200
    assert xlsx_resp.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert len(xlsx_resp.content) > 500

    # Settings for group `rtu` must NOT contain background schedule fields for on-demand `rtu_calls`
    settings_resp = await client.get("/api/block-groups/rtu/settings")
    assert settings_resp.status_code == 200
    settings_payload = settings_resp.json()
    schedule_ids = {s["block_id"] for s in settings_payload["schedules"]}
    assert "rtu_calls" not in schedule_ids
    field_keys = {f["key"] for f in settings_payload["fields"]}
    assert not any(k.startswith("sched_rtu_calls_") for k in field_keys)


@pytest.mark.asyncio
async def test_live_block_poller_starts_reuses_cache_and_stops_on_zero_viewers(oss_client) -> None:
    _client, app = oss_client
    db = app.state.db

    poll_calls: list[int] = []
    closed_resources: list[str] = []

    class DummyResource:
        async def aclose(self) -> None:
            closed_resources.append("closed")

    async def fake_handler(ctx: CollectorContext) -> int:
        assert ctx.live_cache is not None
        if "res" not in ctx.live_cache:
            ctx.live_cache["res"] = DummyResource()
        poll_calls.append(len(poll_calls) + 1)
        return len(poll_calls)

    reg = BlockRegistry()
    live_block = BlockDefinition(
        id="test_live_calls",
        title="Live Test",
        table_name="dummy",
        columns=(ColumnSpec(key="id", label="ID", type="integer"),),
        collector=CollectorSpec(
            handler=fake_handler,
            interval_seconds=None,
            run_on_start=False,
            on_demand_interval_seconds=0.15,
        ),
    )
    reg.register(live_block)
    poller = LiveBlockPoller(db, reg)

    try:
        assert poller.is_polling("test_live_calls") is False
        assert poll_calls == []

        poller.on_viewer_joined("test_live_calls")
        poller.on_viewer_joined("test_live_calls")
        assert poller.viewer_count("test_live_calls") == 2
        assert poller.is_polling("test_live_calls") is True

        # Wait until at least 2 polls have executed, reusing the same live_cache resource
        for _ in range(40):
            if len(poll_calls) >= 2:
                break
            await asyncio.sleep(0.05)
        assert len(poll_calls) >= 2
        assert closed_resources == []

        # Leaving 1 of 2 viewers keeps polling active
        poller.on_viewer_left("test_live_calls")
        assert poller.viewer_count("test_live_calls") == 1
        assert poller.is_polling("test_live_calls") is True

        # Last viewer leaves -> polling stops and cached resource is closed
        poller.on_viewer_left("test_live_calls")
        for _ in range(30):
            if not poller.is_polling("test_live_calls") and closed_resources:
                break
            await asyncio.sleep(0.05)
        assert poller.viewer_count("test_live_calls") == 0
        assert poller.is_polling("test_live_calls") is False
        assert closed_resources == ["closed"]

        count_after_stop = len(poll_calls)
        await asyncio.sleep(0.35)
        assert len(poll_calls) == count_after_stop
    finally:
        await poller.stop()
        async with db.require_pool().acquire() as conn:
            await conn.execute("DELETE FROM core.block_state WHERE block_id = 'test_live_calls'")
