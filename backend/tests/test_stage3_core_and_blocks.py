from __future__ import annotations

import asyncio
import io
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.core.block_contract import (
    ActionSpec,
    BlockDefinition,
    BlockViewSpec,
    CollectorContext,
    ColumnSpec,
    RowGapSpec,
    ToolbarControlSpec,
)
from app.core.query_engine import ColumnFilter, QueryValidationError, _parse_bound, query_engine
from app.core.xlsx_export import EXCEL_MAX_URL_LENGTH, TableExportRequest, export_block_to_xlsx
from app.main import create_app
from blocks.directories.grchc_collector import _cidr_to_range, load_grchc_zips_into_db
from blocks.directories.numbering_collector import parse_numbering_csv, replace_numbering_table
from blocks.itoolabs.client import ItooLabsBossClient, ItooLabsConfig
from blocks.itoolabs.domains_collector import (
    _clean_int,
    _parse_unix_timestamp,
    collect_itoolabs_domains,
)
from blocks.itoolabs.numbers_collector import collect_itoolabs_numbers
from blocks.management.rtu_numbers_service import rebuild_rtu_numbers
from blocks.rtu.calls_collector import (
    _LIVE_SESSION_CACHE_KEY,
    _RtuCallsLiveSession,
    collect_rtu_active_calls,
    parse_rtu_api_timestamp,
)
from blocks.rtu.client import RtuMttConfig, RtuMttSoapClient
from blocks.rtu.equipment_collector import load_rtu_equipment_into_db
from blocks.rtu.equipment_export import _has_active_filters
from blocks.rtu.registrations_collector import (
    STATE_REGISTERED,
    build_registration_records,
    extract_ip_host,
    load_rtu_registrations_into_db,
)
from blocks.variables.marking_service import sync_marking_from_rtu


def test_no_truncate_table_in_production_backend() -> None:
    """Guard against reintroducing ACCESS EXCLUSIVE TRUNCATE TABLE in collectors/services."""
    backend_root = Path(__file__).resolve().parent.parent
    offenders: list[str] = []
    for sub in ("app", "blocks"):
        for py_path in (backend_root / sub).rglob("*.py"):
            text = py_path.read_text(encoding="utf-8")
            if "truncate table" in text.lower():
                offenders.append(str(py_path.relative_to(backend_root)))
    assert offenders == [], f"Unexpected TRUNCATE TABLE in production code: {offenders}"


def test_block_contract_validation_and_view_dynamic_resolution() -> None:
    with pytest.raises(ValueError, match="page_size"):
        BlockDefinition(
            id="bad_page",
            title="Bad Page",
            table_name="tbl",
            page_size=0,
            columns=(ColumnSpec(key="id", label="ID", type="integer"),),
        )

    with pytest.raises(ValueError, match="duplicate action"):
        BlockDefinition(
            id="dup_act",
            title="Dup Act",
            table_name="tbl",
            columns=(ColumnSpec(key="id", label="ID", type="integer"),),
            actions=(ActionSpec(id="sync", label="A"), ActionSpec(id="sync", label="B")),
        )

    with pytest.raises(ValueError, match="unknown action"):
        BlockDefinition(
            id="bad_handler",
            title="Bad Handler",
            table_name="tbl",
            columns=(ColumnSpec(key="id", label="ID", type="integer"),),
            actions=(ActionSpec(id="sync", label="Sync"),),
            action_handlers={"missing": lambda _p, _c: asyncio.sleep(0)},  # type: ignore[dict-item]
        )

    with pytest.raises(ValueError, match="duplicate toolbar_control"):
        BlockDefinition(
            id="dup_ctrl",
            title="Dup Ctrl",
            table_name="tbl",
            columns=(ColumnSpec(key="id", label="ID", type="integer"),),
            toolbar_controls=(
                ToolbarControlSpec(id="flt", kind="checkbox_toggle", label="A"),
                ToolbarControlSpec(id="flt", kind="checkbox_toggle", label="B"),
            ),
        )

    multi_view_block = BlockDefinition(
        id="multi_view",
        title="Multi View",
        table_name="primary_tbl",
        columns=(
            ColumnSpec(key="id", label="ID", type="integer"),
            ColumnSpec(key="code", label="Code", type="text"),
            ColumnSpec(key="range_from", label="From", type="text"),
            ColumnSpec(key="range_to", label="To", type="text"),
        ),
        unfiltered_facets_table="primary_facets",
        null_predicate_overrides={"code": '"code" IS NULL'},
        row_gap=RowGapSpec(kind="numeric_range", from_column="range_from", to_column="range_to", prefix_column="code"),
        views=(
            BlockViewSpec(
                id="main",
                label="Main",
                table_name="primary_tbl",
                default=True,
                columns=(
                    ColumnSpec(key="id", label="ID", type="integer"),
                    ColumnSpec(key="code", label="Code", type="text"),
                    ColumnSpec(key="range_from", label="From", type="text"),
                    ColumnSpec(key="range_to", label="To", type="text"),
                ),
            ),
            BlockViewSpec(
                id="secondary",
                label="Secondary",
                table_name="secondary_tbl",
                columns=(
                    ColumnSpec(key="id", label="ID", type="integer"),
                    ColumnSpec(key="name", label="Name", type="text"),
                ),
            ),
        ),
    )

    eff_sec, _ = multi_view_block.resolve_view("secondary")
    assert eff_sec.unfiltered_facets_table is None
    assert eff_sec.null_predicate_overrides == {}
    assert eff_sec.row_gap is None


@pytest.mark.asyncio
async def test_resolve_effective_filters_stale_overrides_for_dynamic_columns() -> None:
    async def _dyn_cols(_pool: Any, _block: BlockDefinition, _view_id: str | None) -> tuple[ColumnSpec, ...]:
        return (
            ColumnSpec(key="id", label="ID", type="integer"),
            ColumnSpec(key="title", label="Title", type="text"),
        )

    block = BlockDefinition(
        id="dyn_block",
        title="Dyn Block",
        table_name="items",
        columns=(
            ColumnSpec(key="id", label="ID", type="integer"),
            ColumnSpec(key="legacy", label="Legacy", type="text"),
            ColumnSpec(key="title", label="Title", type="text"),
        ),
        default_sort_column="legacy",
        sort_column_overrides={"legacy": "legacy_sort"},
        null_predicate_overrides={"legacy": '"legacy" IS NULL'},
        global_search_columns=("legacy", "title"),
        dynamic_columns_resolver=_dyn_cols,
    )

    eff, _ = await block.resolve_effective(None)  # type: ignore[arg-type]
    assert eff.default_sort_column is None
    assert eff.sort_column_overrides == {}
    assert eff.null_predicate_overrides == {}
    assert eff.global_search_columns == ("title",)


def test_parse_bound_datetime_tz_handling_and_strict_date() -> None:
    naive_col = ColumnSpec(key="call_time", label="Call Time", type="datetime", tz_aware=False)
    aware_col = ColumnSpec(key="created_at", label="Created At", type="datetime", tz_aware=True)
    date_col = ColumnSpec(key="day", label="Day", type="date")

    dt_from_z = _parse_bound(naive_col, "2026-05-01T10:30:00Z")
    assert isinstance(dt_from_z, datetime)
    assert dt_from_z.tzinfo is None
    assert dt_from_z == datetime(2026, 5, 1, 10, 30, 0)

    dt_from_offset = _parse_bound(naive_col, "2026-05-01T13:30:00+03:00")
    assert dt_from_offset.tzinfo is None
    assert dt_from_offset == datetime(2026, 5, 1, 10, 30, 0)

    dt_aware = _parse_bound(aware_col, "01.05.2026 10:30:00")
    assert dt_aware.tzinfo == timezone.utc
    assert dt_aware == datetime(2026, 5, 1, 10, 30, 0, tzinfo=timezone.utc)

    assert str(_parse_bound(date_col, "01.05.2026")) == "2026-05-01"
    assert str(_parse_bound(date_col, "2026-05-01")) == "2026-05-01"
    with pytest.raises(QueryValidationError):
        _parse_bound(date_col, "2026-05-01garbage")


@pytest.mark.asyncio
async def test_query_engine_datetime_tz_and_xlsx_export_hardening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(discover_blocks=False)
    async with app.router.lifespan_context(app):
        pool = app.state.db.require_pool()
        schema = "block_test_stage3_qe"
        block = BlockDefinition(
            id="test_stage3_qe",
            title="Stage3 QE",
            schema_name=schema,
            table_name="events",
            pk_column="id",
            export_xlsx_enabled=True,
            columns=(
                ColumnSpec(key="id", label="ID", type="integer"),
                ColumnSpec(key="naive_ts", label="Naive", type="datetime", tz_aware=False),
                ColumnSpec(key="aware_ts", label="Aware", type="datetime", tz_aware=True),
                ColumnSpec(key="metric", label="Metric", type="number"),
                ColumnSpec(
                    key="slug",
                    label="Slug",
                    type="text",
                    link_template="https://example.com/item/{value}",
                ),
            ),
        )
        try:
            async with pool.acquire() as conn:
                await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
                await conn.execute(f'CREATE SCHEMA "{schema}"')
                await conn.execute(
                    f"""
                    CREATE TABLE "{schema}".events (
                        id INT PRIMARY KEY,
                        naive_ts TIMESTAMP WITHOUT TIME ZONE,
                        aware_ts TIMESTAMPTZ,
                        metric DOUBLE PRECISION,
                        slug TEXT
                    )
                    """
                )
                await conn.executemany(
                    f'INSERT INTO "{schema}".events VALUES ($1, $2, $3, $4, $5)',
                    [
                        (
                            1,
                            datetime(2026, 6, 1, 12, 0, 0),
                            datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc),
                            float("nan"),
                            "a" * (EXCEL_MAX_URL_LENGTH + 50),
                        ),
                        (
                            2,
                            datetime(2026, 6, 2, 12, 0, 0),
                            datetime(2026, 6, 2, 12, 0, 0, tzinfo=timezone.utc),
                            42.5,
                            "normal",
                        ),
                    ],
                )

            from app.core.query_engine import TableQueryRequest

            res = await query_engine.query_rows(
                pool,
                block,
                TableQueryRequest(
                    filters={
                        "naive_ts": ColumnFilter(min_value="2026-06-01T15:00:00+03:00"),
                        "aware_ts": ColumnFilter(max_value="02.06.2026 12:00:00"),
                    }
                ),
            )
            assert res["filtered_total"] == 2

            # Export with NaN metric, tz-aware datetime, and oversized URL must succeed cleanly
            tmp_path, _ascii, _utf8, count = await export_block_to_xlsx(
                pool,
                block,
                TableExportRequest(),
            )
            try:
                assert count == 2
                assert tmp_path.stat().st_size > 500
            finally:
                tmp_path.unlink(missing_ok=True)

            # Hard streaming max_rows cap enforced even if count probe is bypassed
            from app.config import settings as app_settings

            monkeypatch.setattr(app_settings, "oss_xlsx_export_max_rows", 1)
            with pytest.raises(QueryValidationError, match="Слишком много строк"):
                await export_block_to_xlsx(pool, block, TableExportRequest())
        finally:
            async with pool.acquire() as conn:
                await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_numbering_csv_validation_and_equipment_export_filter_check() -> None:
    bad_and_good_csv = (
        "АВС/ DEF;От;До;Емкость;Оператор;Территория ГАР;ИНН\n"
        "495;0000100;0000050;50;Inverted Op;Москва;7700000001\n"
        "4950;0000000;0000099;100;Long Code;Москва;7700000002\n"
        "495;0000000;0000099;0;Good Op;Москва;1234567890123456789012345\n"
    ).encode("utf-8")

    records = parse_numbering_csv(bad_and_good_csv, "ABC-4xx.csv")
    assert len(records) == 1
    code, r_from, r_to, cap, op, gar, inn, full_from, full_to, _src = records[0]
    assert (code, r_from, r_to) == ("495", "0000000", "0000099")
    assert cap == 100  # corrected from 0
    assert op == "Good Op"
    assert gar == "Москва"
    assert len(inn) == 20
    assert (full_from, full_to) == (4950000000, 4950000099)

    assert _has_active_filters(TableExportRequest(custom_filters={"unregistered_only": False})) is False
    assert _has_active_filters(TableExportRequest(custom_filters={"items": []})) is False
    assert _has_active_filters(TableExportRequest(custom_filters={"unregistered_only": True})) is True


@pytest.mark.asyncio
async def test_grchc_cidr_validation_and_staging_cleanup_on_failure(tmp_path: Path) -> None:
    import socket

    with pytest.raises(ValueError, match="prefix length"):
        _cidr_to_range("192.0.2.0/99", socket.AF_INET, 32)
    with pytest.raises(ValueError, match="prefix length"):
        _cidr_to_range("2001:db8::/200", socket.AF_INET6, 128)

    city_zip = tmp_path / "city.zip"
    asn_zip = tmp_path / "asn.zip"
    with zipfile.ZipFile(city_zip, "w") as zf:
        zf.writestr(
            "RU-GeoIP-City-Locations-ru.csv",
            "geoname_id,country_iso_code,country_name,subdivision_1_name,city_name\n1,RU,Россия,Москва,Москва\n",
        )
        # Empty IP blocks CSV -> triggers 0-row abort after staging creation
        zf.writestr("RU-GeoIP-City-Blocks-IPv4.csv", "network,geoname_id,registered_country_geoname_id\n")
    with zipfile.ZipFile(asn_zip, "w") as zf:
        zf.writestr(
            "RU-GeoIP-ASN-Blocks-IPv4.csv",
            "network,autonomous_system_number,autonomous_system_organization\n192.0.2.0/24,64512,Example ISP\n192.0.2.0/99,64513,Bad Prefix\n",
        )

    app = create_app(discover_blocks=True)
    async with app.router.lifespan_context(app):
        pool = app.state.db.require_pool()
        with pytest.raises(RuntimeError, match="0 строк"):
            await load_grchc_zips_into_db(pool, city_zip, asn_zip)

        async with pool.acquire() as conn:
            stg_exists = await conn.fetchval(
                "SELECT to_regclass('block_directories.grchc_ip_blocks_staging') IS NOT NULL"
            )
            assert stg_exists is False


@pytest.mark.asyncio
async def test_delete_replace_loaders_and_serialized_rebuilds() -> None:
    app = create_app(discover_blocks=True)
    async with app.router.lifespan_context(app):
        pool = app.state.db.require_pool()

        # 1. replace_numbering_table resets id sequence to 1 without TRUNCATE
        sample = parse_numbering_csv(
            (
                "АВС/ DEF;От;До;Емкость;Оператор;Территория ГАР;ИНН\n"
                "495;1000000;1000099;100;Тест Оператор;г. Москва;7700000001\n"
            ).encode("utf-8"),
            "ABC-4xx.csv",
        )
        try:
            await replace_numbering_table(pool, sample)
            await replace_numbering_table(pool, sample)
            async with pool.acquire() as conn:
                first_id = await conn.fetchval("SELECT id FROM block_directories.numbering_resource LIMIT 1")
                assert first_id == 1

            # 2. RTU equipment + registrations + concurrent marking / rtu_numbers rebuilds
            eq_rec = (
                1001,
                True,
                "Term-1001",
                "Клиент Тест",
                6,
                "Оконечное оборудование",
                "74951000001",
                True,
                True,
                1,
                "SIP",
                True,
                "Z1",
                None,
                None,
                None,
                None,
                "Grp1",
                None,
                None,
                None,
                2,
                "74951000001",
                "secret-placeholder",
                "198.51.100.10",
                "2026-06-01 00:00:00",
            )
            loaded_eq = await load_rtu_equipment_into_db(
                pool,
                incoming_group_records=[(1, "Grp1", None, False)],
                equipment_records=[eq_rec],
            )
            assert loaded_eq == 1

            reg_rec = (
                "gw:1001",
                "r-1",
                1001,
                "74951000001",
                2,
                "Клиент Тест",
                STATE_REGISTERED,
                "198.51.100.10:5060",
                "198.51.100.10",
                "TestUA/1.0",
                None,
                None,
                None,
                True,
            )
            loaded_reg = await load_rtu_registrations_into_db(pool, records=[reg_rec])
            assert loaded_reg == 1

            # Concurrent rebuilds serialize under advisory lock cleanly
            res_mgmt_a, res_mgmt_b, res_mark_a, res_mark_b = await asyncio.gather(
                rebuild_rtu_numbers(pool),
                rebuild_rtu_numbers(pool),
                sync_marking_from_rtu(pool, force_prune_on_empty=True),
                sync_marking_from_rtu(pool, force_prune_on_empty=True),
            )
            assert res_mgmt_a["total"] == 1
            assert res_mgmt_b["total"] == 1
            assert res_mark_a["total"] == 1
            assert res_mark_b["total"] == 1
        finally:
            async with pool.acquire() as conn:
                await conn.execute("DELETE FROM block_directories.numbering_resource")
                await conn.execute("DELETE FROM block_rtu.registrations")
                await conn.execute("DELETE FROM block_rtu.equipment")
                await conn.execute("DELETE FROM block_rtu.incoming_groups")
                await conn.execute("DELETE FROM block_management.rtu_numbers")
                await conn.execute("DELETE FROM block_variables.marking")


@pytest.mark.asyncio
async def test_rtu_iter_rowset_stops_on_repeated_page_and_calls_session_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = RtuMttConfig(
        api_url="https://rtu.example.com:8445",
        wsdl_url="https://rtu.example.com:8445/service/?wsdl_v2",
        login="readonly",
        password="secret",
    )
    client = RtuMttSoapClient(cfg)
    calls = 0

    async def _repeating_select_rowset(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        # Simulate a buggy SOAP server ignoring offset and repeating the same 2 rows forever
        return [{"id": "1"}, {"id": "2"}]

    monkeypatch.setattr(client, "select_rowset", _repeating_select_rowset)
    rows = [r async for r in client.iter_rowset("08.01", page_size=2, dedup_key="id")]
    assert [r["id"] for r in rows] == ["1", "2"]
    assert calls == 2  # Page 1 yielded 2 new rows; Page 2 had 0 new rows -> stopped

    # Registration helpers: SIP params and orphan fallback via endpoint_number
    assert extract_ip_host("198.51.100.10:5060;transport=udp") == "198.51.100.10"
    assert extract_ip_host("198.51.100.10;transport=tcp") == "198.51.100.10"
    assert extract_ip_host("[2001:db8::1]:5060;transport=tls") == "2001:db8::1"
    assert parse_rtu_api_timestamp("2026-06-01T12:34:56.789Z") == datetime(2026, 6, 1, 12, 34, 56, 789000)

    recs = build_registration_records(
        pupr_rows=[],
        pkomm_rows=[{"id": "reg-1", "username": "74951112233", "state": "Passed", "address": "198.51.100.5:5060"}],
        registered_trunks=[
            {
                "id": 42,
                "reg_login": "trunk_login_42",
                "endpoint_number": "74951112233",
                "dst_capacity": 4,
                "description": "Клиент",
                "enabled": True,
            }
        ],
        equipment_by_id={},
        equipment_by_number={},
        geoip_by_ip={},
    )
    assert len(recs) == 1
    assert recs[0][6] == STATE_REGISTERED

    # Active calls live_cache session recovery: broken reused session is closed, evicted, and reopened once
    closed_sessions: list[str] = []
    open_count = 0

    class _FakeSoapClient:
        def __init__(self, tag: str) -> None:
            self.tag = tag

        async def __aexit__(self, *_a: Any) -> None:
            closed_sessions.append(self.tag)

    broken_session = _RtuCallsLiveSession(
        config=cfg,
        client=_FakeSoapClient("broken"),  # type: ignore[arg-type]
        pupr_hi="1",
        pkomm_hi="2",
        state_lookup={},
    )

    async def _fake_load_cfg(_pool: Any) -> RtuMttConfig:
        return cfg

    async def _fake_open_session(_cfg: RtuMttConfig) -> _RtuCallsLiveSession:
        nonlocal open_count
        open_count += 1
        return _RtuCallsLiveSession(
            config=_cfg,
            client=_FakeSoapClient(f"fresh-{open_count}"),  # type: ignore[arg-type]
            pupr_hi="1",
            pkomm_hi="2",
            state_lookup={},
        )

    async def _fake_fetch(session: _RtuCallsLiveSession) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        if session.client.tag == "broken":  # type: ignore[attr-defined]
            raise RuntimeError("stale keepalive socket")
        return [], []

    async def _noop_desc(_pool: Any) -> dict[str, str]:
        return {}

    async def _noop_tariffs(_pool: Any) -> tuple[()]:
        return ()

    async def _noop_load(_pool: Any, *, records: Any) -> int:
        return len(records)

    import blocks.rtu.calls_collector as calls_mod

    monkeypatch.setattr(calls_mod, "load_rtu_config", _fake_load_cfg)
    monkeypatch.setattr(calls_mod, "_open_calls_session", _fake_open_session)
    monkeypatch.setattr(calls_mod, "_fetch_from_session", _fake_fetch)
    monkeypatch.setattr(calls_mod, "fetch_equipment_description_by_number", _noop_desc)
    monkeypatch.setattr(calls_mod, "fetch_tariff_lookup_index", _noop_tariffs)
    monkeypatch.setattr(calls_mod, "load_rtu_active_calls_into_db", _noop_load)

    live_cache: dict[str, Any] = {_LIVE_SESSION_CACHE_KEY: broken_session}
    ctx = CollectorContext(
        block_id="rtu_calls",
        schema_name="block_rtu",
        pool=None,  # type: ignore[arg-type]
        notify_updated=lambda **_kw: asyncio.sleep(0),  # type: ignore[arg-type]
        live_cache=live_cache,
    )
    loaded = await collect_rtu_active_calls(ctx)
    assert loaded == 0
    assert closed_sessions == ["broken"]
    assert open_count == 1
    assert live_cache[_LIVE_SESSION_CACHE_KEY] is not broken_session


@pytest.mark.asyncio
async def test_itoolabs_retry_429_nan_safety_and_dedup(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _clean_int(float("nan")) is None
    assert _clean_int(float("inf")) is None
    assert _clean_int("inf") is None
    assert _parse_unix_timestamp(float("nan")) is None
    assert _parse_unix_timestamp(float("inf")) is None

    # HTTP 429 retry with Retry-After succeeds on second attempt
    attempts = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        path = request.url.path
        if path.endswith("/domains") and request.method == "GET":
            attempts += 1
            if attempts == 1:
                return httpx.Response(429, headers={"Retry-After": "0.1"})
            return httpx.Response(200, json=["alpha.example.com", "alpha.example.com"])
        if path.endswith("/routes") or path.endswith("/dialplans") or path.endswith("/gateways"):
            return httpx.Response(200, json=[])
        if path.endswith("/domains/alpha.example.com"):
            return httpx.Response(200, json={"name": "alpha.example.com", "client": "ООО Альфа", "sysdomain": False})
        if path.endswith("/domains/alpha.example.com/stat"):
            return httpx.Response(200, json={"state": True, "telnumsCount": 1})
        if path.endswith("/telnums"):
            return httpx.Response(200, json=["74950001122", "74950001122"])
        if path.endswith("/telnums/74950001122"):
            return httpx.Response(200, json={"allocatedTo": "alpha.example.com"})
        if path.endswith("/domains/alpha.example.com/telnums"):
            return httpx.Response(200, json=["74950001122"])
        if path.endswith("/domains/alpha.example.com/telnums/74950001122"):
            return httpx.Response(200, json={"disabled": False, "blocked": False})
        return httpx.Response(404)

    transport = httpx.MockTransport(_handler)
    cfg = ItooLabsConfig(
        base_url="https://pbx.example.com/sys/boss/v1",
        login="sysop",
        password="secret",
    )

    async with ItooLabsBossClient(cfg, transport=transport) as client:
        domains = await client.list_domains()
        assert domains == ["alpha.example.com", "alpha.example.com"]
        assert attempts == 2

    # Collector deduplicates duplicate domains and numbers cleanly before DB COPY
    app = create_app(discover_blocks=True)
    async with app.router.lifespan_context(app):
        pool = app.state.db.require_pool()
        import blocks.itoolabs.domains_collector as dom_mod
        import blocks.itoolabs.numbers_collector as num_mod

        async def _fake_cfg(_pool: Any) -> ItooLabsConfig:
            return cfg

        monkeypatch.setattr(dom_mod, "load_itoolabs_config", _fake_cfg)
        monkeypatch.setattr(num_mod, "load_itoolabs_config", _fake_cfg)

        ctx = CollectorContext(
            block_id="itoolabs_domains",
            schema_name="block_itoolabs",
            pool=pool,
            notify_updated=lambda **_kw: asyncio.sleep(0),  # type: ignore[arg-type]
        )
        try:
            n_dom = await collect_itoolabs_domains(ctx, transport=transport)
            assert n_dom == 1
            n_num = await collect_itoolabs_numbers(ctx, transport=transport)
            assert n_num == 1
        finally:
            async with pool.acquire() as conn:
                await conn.execute("DELETE FROM block_itoolabs.numbers")
                await conn.execute("DELETE FROM block_itoolabs.domains")
