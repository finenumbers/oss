from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from typing import Any

import asyncpg
import pytest
from pydantic import ValidationError

from app.config import settings
from app.core.block_contract import BlockDefinition, CollectorContext, CollectorSpec, ColumnSpec
from app.core.ftp_receiver import MultiAccountFtpService
from app.core.migrations import sync_registered_blocks_db
from app.core.query_engine import (
    MAX_CUSTOM_FILTERS,
    MAX_FILTER_VALUE_LENGTH,
    MAX_FILTER_VALUES,
    MAX_FILTERS_PER_QUERY,
    MAX_SEARCH_TEXT_LENGTH,
    ColumnFilter,
    FacetQueryRequest,
    TableQueryRequest,
)
from app.core.registry import BlockRegistry
from app.core.settings_store import save_group_settings
from app.db import BLOCK_UPDATED_CHANNEL, Database, enqueue_worker_command_with_pool
from app.live_poller import LiveBlockPoller
from app.main import configure_logging
from app.worker import BlockWorker
from blocks.directories.grchc_collector import (
    _SWAP_GRCHC_TABLES_SQL,
    _swap_grchc_staging_tables,
)
from blocks.rtu.calls_collector import (
    _LIVE_LOOKUPS_CACHE_KEY,
    _LIVE_SESSION_CACHE_KEY,
    _LIVE_SNAPSHOT_CACHE_KEY,
    _RtuCallsLiveSession,
    collect_rtu_active_calls,
)
from blocks.rtu.client import RtuMttConfig
from blocks.rtu.equipment_collector import load_rtu_equipment_into_db_with_status
from blocks.rtu_cdr.calltrace_service import (
    fetch_voipmonitor_link_template_cached,
    invalidate_voipmonitor_url_cache,
)
from blocks.rtu_cdr.month_scope import (
    VIEW_KEY_RAW as RTU_VIEW_RAW,
    increment_monthly_stats,
)
from blocks.rtu_cdr.settings import RTU_CDR_SETTINGS
from blocks.smg_cdr.scope import (
    VIEW_KEY_FILES as SMG_VIEW_FILES,
    increment_monthly_node_stats,
)


def test_stage7_ftp_pool_size_and_logging_noise_suppression(tmp_path: Any) -> None:
    svc = MultiAccountFtpService(specs=(), base_spool_dir=tmp_path)
    assert svc.db.min_size == 1
    assert svc.db.max_size == 6

    configure_logging()
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING


def test_stage7_query_engine_validation_upper_bounds() -> None:
    # Oversized global_search / facet_search / contains rejected
    with pytest.raises(ValidationError):
        TableQueryRequest(global_search="x" * (MAX_SEARCH_TEXT_LENGTH + 1))

    with pytest.raises(ValidationError):
        FacetQueryRequest(facet_search="y" * (MAX_SEARCH_TEXT_LENGTH + 1))

    with pytest.raises(ValidationError):
        ColumnFilter(contains="z" * (MAX_SEARCH_TEXT_LENGTH + 1))

    # Oversized values list & individual value length rejected
    with pytest.raises(ValidationError):
        ColumnFilter(values=[str(i) for i in range(MAX_FILTER_VALUES + 1)])

    with pytest.raises(ValidationError):
        ColumnFilter(values=["a" * (MAX_FILTER_VALUE_LENGTH + 1)])

    with pytest.raises(ValidationError):
        ColumnFilter(min_value="1" * (MAX_FILTER_VALUE_LENGTH + 1))

    # Too many filters / custom_filters rejected
    with pytest.raises(ValidationError):
        TableQueryRequest(
            filters={f"col_{i}": ColumnFilter(contains="ok") for i in range(MAX_FILTERS_PER_QUERY + 1)}
        )

    with pytest.raises(ValidationError):
        TableQueryRequest(
            custom_filters={f"k_{i}": "v" for i in range(MAX_CUSTOM_FILTERS + 1)}
        )

    # Boundary valid payloads pass
    valid = TableQueryRequest(
        global_search="a" * MAX_SEARCH_TEXT_LENGTH,
        filters={"col_0": ColumnFilter(values=["v"] * MAX_FILTER_VALUES)},
    )
    assert len(valid.global_search or "") == MAX_SEARCH_TEXT_LENGTH
    assert len(valid.filters["col_0"].values or []) == MAX_FILTER_VALUES


@pytest.mark.asyncio
async def test_stage7_grchc_swap_lock_timeout_retries_and_no_ip_version_index() -> None:
    assert "idx_grchc_ip_version" not in _SWAP_GRCHC_TABLES_SQL

    # Fake connection raising LockNotAvailableError on first 2 attempts, succeeding on 3rd
    executed: list[str] = []
    attempts_seen = 0

    class _FakeConn:
        @asynccontextmanager
        async def transaction(self) -> Any:
            yield

        async def execute(self, sql: str, *_args: Any) -> str:
            nonlocal attempts_seen
            executed.append(sql.strip())
            if sql.strip().startswith("ALTER TABLE block_directories.grchc_ip_blocks"):
                attempts_seen += 1
                if attempts_seen < 3:
                    raise asyncpg.exceptions.LockNotAvailableError("canceling statement due to lock timeout")
            return "OK"

    conn = _FakeConn()
    used_attempts = await _swap_grchc_staging_tables(
        conn,  # type: ignore[arg-type]
        city_filename="city.zip",
        city_filedate="2026-12-23",
        asn_filename="asn.zip",
        asn_filedate="2026-12-23",
        total_rows=100,
        lock_timeout="5s",
        max_attempts=4,
        retry_delay_seconds=0.0,
    )
    assert used_attempts == 3
    assert executed.count("SET LOCAL lock_timeout = '5s'") == 3

    # Verify exhaustion re-raises LockNotAvailableError
    class _AlwaysLockedConn(_FakeConn):
        async def execute(self, sql: str, *_args: Any) -> str:
            if sql.strip().startswith("ALTER TABLE block_directories.grchc_ip_blocks"):
                raise asyncpg.exceptions.LockNotAvailableError("locked")
            return "OK"

    with pytest.raises(asyncpg.exceptions.LockNotAvailableError):
        await _swap_grchc_staging_tables(
            _AlwaysLockedConn(),  # type: ignore[arg-type]
            city_filename="city.zip",
            city_filedate="2026-12-23",
            asn_filename="asn.zip",
            asn_filedate="2026-12-23",
            total_rows=100,
            lock_timeout="5s",
            max_attempts=2,
            retry_delay_seconds=0.0,
        )


@pytest.mark.asyncio
async def test_stage7_grchc_unused_index_dropped_by_migration() -> None:
    db = Database(settings.database_url, command_timeout=30.0)
    await db.connect()
    try:
        pool = db.require_pool()
        reg = BlockRegistry()
        reg.discover("blocks")
        await sync_registered_blocks_db(pool, reg.list_blocks(), run_startup_hooks=False)

        async with pool.acquire() as conn:
            mig_applied = await conn.fetchval(
                """
                SELECT EXISTS(
                    SELECT 1 FROM core.schema_migrations
                    WHERE scope = 'block:directories'
                      AND version = '005_drop_unused_grchc_ip_version_index.sql'
                )
                """
            )
            assert mig_applied is True
            idx_exists = await conn.fetchval(
                """
                SELECT EXISTS(
                    SELECT 1 FROM pg_indexes
                    WHERE schemaname = 'block_directories'
                      AND indexname = 'idx_grchc_ip_version'
                )
                """
            )
            assert idx_exists is False
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_stage7_payload_aware_worker_command_deduplication() -> None:
    db = Database(settings.database_url, command_timeout=30.0)
    await db.connect()
    synth_block = "stage7_dedup_block"
    try:
        pool = db.require_pool()
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM core.sync_commands WHERE block_id = $1", synth_block)

        c1, d1 = await enqueue_worker_command_with_pool(
            pool, synth_block, "recalculate", {"month": "2026-12"}, deduplicate=True
        )
        c2, d2 = await enqueue_worker_command_with_pool(
            pool, synth_block, "recalculate", {"month": "2026-12"}, deduplicate=True
        )
        c3, d3 = await enqueue_worker_command_with_pool(
            pool, synth_block, "recalculate", {"month": "2026-11"}, deduplicate=True
        )

        assert d1 is False
        assert d2 is True
        assert c2 == c1
        assert d3 is False
        assert c3 != c1
    finally:
        async with db.require_pool().acquire() as conn:
            await conn.execute("DELETE FROM core.sync_commands WHERE block_id = $1", synth_block)
        await db.close()


@pytest.mark.asyncio
async def test_stage7_incremental_monthly_stats_rtu_and_smg() -> None:
    db = Database(settings.database_url, command_timeout=30.0)
    await db.connect()
    try:
        pool = db.require_pool()
        reg = BlockRegistry()
        reg.discover("blocks")
        await sync_registered_blocks_db(pool, reg.list_blocks(), run_startup_hooks=False)

        test_month = "2099-07"
        async with pool.acquire() as conn:
            try:
                await conn.execute(
                    "DELETE FROM block_rtu_cdr.monthly_stats WHERE view_key = $1 AND month_key = $2",
                    RTU_VIEW_RAW,
                    test_month,
                )
                await increment_monthly_stats(conn, view_key=RTU_VIEW_RAW, deltas={(2099, 7): 12})
                await increment_monthly_stats(conn, view_key=RTU_VIEW_RAW, deltas={test_month: 8})
                cnt = await conn.fetchval(
                    "SELECT row_count FROM block_rtu_cdr.monthly_stats WHERE view_key = $1 AND month_key = $2",
                    RTU_VIEW_RAW,
                    test_month,
                )
                assert int(cnt) == 20

                # SMG file marker transition: '' (+1) -> move '' (-1) to 'SMG_S7' (+1)
                await conn.execute(
                    "DELETE FROM block_smg_cdr.monthly_node_stats WHERE view_key = $1 AND month_key = $2",
                    SMG_VIEW_FILES,
                    test_month,
                )
                await increment_monthly_node_stats(
                    conn, view_key=SMG_VIEW_FILES, deltas={(test_month, ""): 1}
                )
                await increment_monthly_node_stats(
                    conn,
                    view_key=SMG_VIEW_FILES,
                    deltas={(test_month, ""): -1, (test_month, "SMG_S7"): 1},
                )
                rows = await conn.fetch(
                    """
                    SELECT source_marker, row_count
                    FROM block_smg_cdr.monthly_node_stats
                    WHERE view_key = $1 AND month_key = $2
                    ORDER BY source_marker ASC
                    """,
                    SMG_VIEW_FILES,
                    test_month,
                )
                assert [(r["source_marker"], int(r["row_count"])) for r in rows] == [("SMG_S7", 1)]
            finally:
                await conn.execute(
                    "DELETE FROM block_rtu_cdr.monthly_stats WHERE view_key = $1 AND month_key = $2",
                    RTU_VIEW_RAW,
                    test_month,
                )
                await conn.execute(
                    "DELETE FROM block_smg_cdr.monthly_node_stats WHERE view_key = $1 AND month_key = $2",
                    SMG_VIEW_FILES,
                    test_month,
                )
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_stage7_noop_collector_suppresses_version_bump_and_keeps_status_only_notify() -> None:
    db = Database(settings.database_url, command_timeout=30.0)
    await db.connect()
    synth_block = "stage7_noop_block"
    listen_conn: asyncpg.Connection | None = None
    try:
        pool = db.require_pool()
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM core.block_state WHERE block_id = $1", synth_block)

        received: list[dict[str, Any]] = []
        got_ok = asyncio.Event()

        def _on_notify(_c: Any, _pid: int, _ch: str, payload: str) -> None:
            data = json.loads(payload)
            if data.get("block_id") == synth_block:
                received.append(data)
                if data.get("sync_status") == "ok":
                    got_ok.set()

        listen_conn = await asyncpg.connect(dsn=settings.database_url, timeout=10.0)
        await listen_conn.add_listener(BLOCK_UPDATED_CHANNEL, _on_notify)

        async def _changed_handler(ctx: CollectorContext) -> int:
            ctx.data_changed = True
            return 42

        async def _noop_handler(ctx: CollectorContext) -> int:
            ctx.data_changed = False
            return 42

        changed_block = BlockDefinition(
            id=synth_block,
            title="Stage7 Test",
            table_name="dummy",
            columns=(ColumnSpec(key="id", label="ID", type="integer"),),
            collector=CollectorSpec(handler=_changed_handler, interval_seconds=60.0),
        )
        noop_block = BlockDefinition(
            id=synth_block,
            title="Stage7 Test",
            table_name="dummy",
            columns=(ColumnSpec(key="id", label="ID", type="integer"),),
            collector=CollectorSpec(handler=_noop_handler, interval_seconds=60.0),
        )

        worker = BlockWorker()
        worker.db = db

        res1 = await worker.run_collector_once(changed_block)
        assert res1["version"] == 1
        assert res1["changed"] is True

        received.clear()
        got_ok.clear()

        res2 = await worker.run_collector_once(noop_block)
        assert res2["version"] == 1  # data_version NOT bumped!
        assert res2["changed"] is False
        await asyncio.wait_for(got_ok.wait(), timeout=2.0)

        ok_events = [ev for ev in received if ev.get("sync_status") == "ok"]
        assert len(ok_events) == 1
        assert ok_events[0].get("status_only") is True

        # LiveBlockPoller suppresses DB writes / version bumps on repeated unchanged live polls
        poll_count = 0
        done_second = asyncio.Event()

        async def _live_noop(ctx: CollectorContext) -> int:
            nonlocal poll_count
            poll_count += 1
            ctx.data_changed = False
            if poll_count >= 2:
                done_second.set()
            return 42

        live_block = BlockDefinition(
            id=synth_block,
            title="Stage7 Live",
            table_name="dummy",
            columns=(ColumnSpec(key="id", label="ID", type="integer"),),
            collector=CollectorSpec(handler=_live_noop, on_demand_interval_seconds=0.05),
        )
        reg = BlockRegistry()
        reg.register(live_block)
        poller = LiveBlockPoller(db, reg)
        poller.on_viewer_joined(synth_block)
        try:
            await asyncio.wait_for(done_second.wait(), timeout=3.0)
        finally:
            await poller.stop()

        async with pool.acquire() as conn:
            ver_after = await conn.fetchval(
                "SELECT data_version FROM core.block_state WHERE block_id = $1",
                synth_block,
            )
        assert int(ver_after) == 1
    finally:
        if listen_conn is not None and not listen_conn.is_closed():
            await listen_conn.close()
        async with db.require_pool().acquire() as conn:
            await conn.execute("DELETE FROM core.block_state WHERE block_id = $1", synth_block)
        await db.close()


@pytest.mark.asyncio
async def test_stage7_rtu_equipment_and_calls_skip_noop_and_cache_lookups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. rtu_calls live_cache: caches lookups within TTL and skips DB write + sets data_changed=False on unchanged snapshot
    cfg = RtuMttConfig(
        api_url="https://rtu.example.com/soap",
        wsdl_url="https://rtu.example.com/soap?wsdl",
        login="ro",
        password="pw",
        verify_ssl=True,
    )

    class _DummyClient:
        async def __aexit__(self, *_a: Any) -> None:
            return None

    fake_session = _RtuCallsLiveSession(
        config=cfg,
        client=_DummyClient(),  # type: ignore[arg-type]
        pupr_hi="1",
        pkomm_hi="2",
        state_lookup={},
    )

    desc_calls = 0
    tariff_calls = 0
    db_writes = 0

    async def _fake_cfg(_pool: Any) -> RtuMttConfig:
        return cfg

    async def _fake_fetch(_session: _RtuCallsLiveSession) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return [], []

    async def _fake_desc(_pool: Any) -> dict[str, str]:
        nonlocal desc_calls
        desc_calls += 1
        return {"73830000001": "Client A"}

    async def _fake_tariffs(_pool: Any) -> tuple[()]:
        nonlocal tariff_calls
        tariff_calls += 1
        return ()

    async def _fake_load(_pool: Any, *, records: Any) -> int:
        nonlocal db_writes
        db_writes += 1
        return len(records)

    import blocks.rtu.calls_collector as calls_mod

    monkeypatch.setattr(calls_mod, "load_rtu_config", _fake_cfg)
    monkeypatch.setattr(calls_mod, "_fetch_from_session", _fake_fetch)
    monkeypatch.setattr(calls_mod, "fetch_equipment_description_by_number", _fake_desc)
    monkeypatch.setattr(calls_mod, "fetch_tariff_lookup_index", _fake_tariffs)
    monkeypatch.setattr(calls_mod, "load_rtu_active_calls_into_db", _fake_load)

    live_cache: dict[str, Any] = {_LIVE_SESSION_CACHE_KEY: fake_session}
    ctx1 = CollectorContext(
        block_id="rtu_calls",
        schema_name="block_rtu",
        pool=None,  # type: ignore[arg-type]
        notify_updated=lambda **_kw: asyncio.sleep(0),  # type: ignore[arg-type]
        live_cache=live_cache,
    )
    assert await collect_rtu_active_calls(ctx1) == 0
    assert ctx1.data_changed is True
    assert desc_calls == 1
    assert tariff_calls == 1
    assert db_writes == 1
    assert _LIVE_LOOKUPS_CACHE_KEY in live_cache
    assert _LIVE_SNAPSHOT_CACHE_KEY in live_cache

    ctx2 = CollectorContext(
        block_id="rtu_calls",
        schema_name="block_rtu",
        pool=None,  # type: ignore[arg-type]
        notify_updated=lambda **_kw: asyncio.sleep(0),  # type: ignore[arg-type]
        live_cache=live_cache,
    )
    assert await collect_rtu_active_calls(ctx2) == 0
    assert ctx2.data_changed is False
    assert desc_calls == 1  # cached!
    assert tariff_calls == 1  # cached!
    assert db_writes == 1  # skipped DELETE+COPY!

    # 2. rtu_equipment: identical load returns changed=False and skips downstream marking/rtu_numbers rebuilds
    db = Database(settings.database_url, command_timeout=30.0)
    await db.connect()
    try:
        pool = db.require_pool()
        reg = BlockRegistry()
        reg.discover("blocks")
        await sync_registered_blocks_db(pool, reg.list_blocks(), run_startup_hooks=False)

        async with pool.acquire() as conn:
            saved_groups = await conn.fetch("SELECT * FROM block_rtu.incoming_groups ORDER BY id ASC")
            saved_eq = await conn.fetch("SELECT * FROM block_rtu.equipment ORDER BY id ASC")

        try:
            marking_rebuilds = 0
            numbers_rebuilds = 0

            async def _count_marking(_pool: Any) -> int:
                nonlocal marking_rebuilds
                marking_rebuilds += 1
                return 0

            async def _count_numbers(_pool: Any) -> int:
                nonlocal numbers_rebuilds
                numbers_rebuilds += 1
                return 0

            import blocks.management.rtu_numbers_service as num_mod
            import blocks.variables.marking_service as mark_mod

            monkeypatch.setattr(mark_mod, "sync_marking_and_notify", _count_marking)
            monkeypatch.setattr(num_mod, "rebuild_rtu_numbers_and_notify", _count_numbers)

            grp_recs = [(991001, "GRP_S7", "Desc", False)]
            eq_recs = [
                (
                    991001,
                    True,
                    "GW_S7",
                    "Client S7",
                    6,
                    "Терминал",
                    "73830000099",
                    True,
                    True,
                    1,
                    "SIP",
                    False,
                    None,
                    "192.0.2.10",
                    5060,
                    None,
                    10,
                    "GRP_S7",
                    None,
                    None,
                    None,
                    10,
                    None,
                    None,
                    None,
                    "2026-12-23",
                )
            ]
            cnt1, ch1 = await load_rtu_equipment_into_db_with_status(
                pool, incoming_group_records=grp_recs, equipment_records=eq_recs
            )
            assert (cnt1, ch1) == (1, True)
            assert marking_rebuilds == 1
            assert numbers_rebuilds == 1

            cnt2, ch2 = await load_rtu_equipment_into_db_with_status(
                pool, incoming_group_records=grp_recs, equipment_records=eq_recs
            )
            assert (cnt2, ch2) == (1, False)
            assert marking_rebuilds == 1
            assert numbers_rebuilds == 1
        finally:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute("DELETE FROM block_rtu.incoming_groups")
                    await conn.execute("DELETE FROM block_rtu.equipment")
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
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_stage7_voipmonitor_url_ttl_cache_and_invalidation_on_save() -> None:
    db = Database(settings.database_url, command_timeout=30.0)
    await db.connect()
    try:
        pool = db.require_pool()
        async with pool.acquire() as conn:
            saved = await conn.fetch(
                "SELECT setting_key, value, is_secret FROM core.block_group_settings WHERE group_id = 'rtu_cdr'"
            )
        try:
            invalidate_voipmonitor_url_cache(pool)
            await save_group_settings(
                pool,
                RTU_CDR_SETTINGS,
                {"voipmonitor_url": "https://vm1.example.com"},
                [],
            )
            tpl1 = await fetch_voipmonitor_link_template_cached(pool, ttl_seconds=60.0)
            assert tpl1 == "https://vm1.example.com/admin.php?cdrId={value}"

            # Direct DB write without settings save stays cached within TTL
            async with pool.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE core.block_group_settings
                    SET value = 'https://vm-raw.example.com'
                    WHERE group_id = 'rtu_cdr' AND setting_key = 'voipmonitor_url'
                    """
                )
            tpl_cached = await fetch_voipmonitor_link_template_cached(pool, ttl_seconds=60.0)
            assert tpl_cached == "https://vm1.example.com/admin.php?cdrId={value}"

            # save_group_settings invalidates cache immediately
            await save_group_settings(
                pool,
                RTU_CDR_SETTINGS,
                {"voipmonitor_url": "https://vm2.example.com"},
                [],
            )
            tpl2 = await fetch_voipmonitor_link_template_cached(pool, ttl_seconds=60.0)
            assert tpl2 == "https://vm2.example.com/admin.php?cdrId={value}"
        finally:
            invalidate_voipmonitor_url_cache(pool)
            async with pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute(
                        "DELETE FROM core.block_group_settings WHERE group_id = 'rtu_cdr'"
                    )
                    for r in saved:
                        await conn.execute(
                            """
                            INSERT INTO core.block_group_settings (group_id, setting_key, value, is_secret)
                            VALUES ('rtu_cdr', $1, $2, $3)
                            """,
                            r["setting_key"],
                            r["value"],
                            r["is_secret"],
                        )
    finally:
        await db.close()
