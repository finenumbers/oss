from __future__ import annotations

import asyncio
import copy
import inspect
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from app.config import settings
from app.core.block_contract import (
    AddParamFn,
    BlockDefinition,
    ColumnSpec,
    ToolbarControlSpec,
)
from app.core.migrations import sync_registered_blocks_db
from app.core.query_engine import (
    ColumnFilter,
    QueryEngine,
    TableQueryRequest,
    query_engine,
)
from app.core.registry import BlockRegistry
from app.db import Database
from app.worker import BlockWorker
from blocks.directories import grchc_collector
from blocks.rtu_cdr.details_block import RTU_CDR_DETAILS_BLOCK
from blocks.rtu_cdr.month_scope import (
    VIEW_KEY_DETAILS as RTU_VIEW_DETAILS,
    VIEW_KEY_FILES as RTU_VIEW_FILES,
    VIEW_KEY_RAW as RTU_VIEW_RAW,
    make_rtu_scoped_total_count_loader,
)
from blocks.rtu_cdr.raw_block import RTU_CDR_RAW_BLOCK
from blocks.smg_cdr.details_block import SMG_CDR_DETAILS_BLOCK
from blocks.smg_cdr.raw_block import SMG_CDR_RAW_BLOCK
from blocks.smg_cdr.scope import (
    ALL_FILES_NODE_VALUE,
    UNASSIGNED_NODE_VALUE,
    VIEW_KEY_DETAILS as SMG_VIEW_DETAILS,
    VIEW_KEY_FILES as SMG_VIEW_FILES,
    VIEW_KEY_RAW as SMG_VIEW_RAW,
    make_smg_scoped_total_count_loader,
)


@pytest.mark.asyncio
async def test_stage5_idempotent_index_migrations_all_blocks_and_core() -> None:
    """All Stage 5 index migrations apply idempotently and create every expected index."""
    db = Database(settings.database_url, command_timeout=30.0)
    await db.connect()
    try:
        pool = db.require_pool()
        reg = BlockRegistry()
        reg.discover("blocks")
        blocks = reg.list_blocks()

        # Run twice to verify full idempotency across core + all blocks
        await sync_registered_blocks_db(pool, blocks, run_startup_hooks=False)
        await sync_registered_blocks_db(pool, blocks, run_startup_hooks=False)

        async with pool.acquire() as conn:
            core_applied = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM core.schema_migrations WHERE scope = 'core' AND version = '001_core_indexes.sql')"
            )
            assert core_applied is True

            expected_indexes: dict[str, set[str]] = {
                "core": {
                    "idx_sync_commands_active_dedup",
                    "idx_sync_commands_pending_id",
                    "idx_sync_commands_finished_retention",
                    "idx_auth_sessions_user_id",
                },
                "block_rtu_cdr": {
                    "idx_rtu_cdr_details_redirect_number",
                    "idx_rtu_cdr_details_dialpeer",
                    "idx_rtu_cdr_details_bill_minutes",
                    "idx_rtu_cdr_details_failed",
                    "idx_rtu_cdr_details_a_party_trgm",
                    "idx_rtu_cdr_details_b_party_trgm",
                    "idx_rtu_cdr_raw_out_ani",
                    "idx_rtu_cdr_raw_out_dnis",
                    "idx_rtu_cdr_raw_dp_name",
                    "idx_rtu_cdr_raw_disconnect_code",
                    "idx_rtu_cdr_raw_remote_src_sig",
                    "idx_rtu_cdr_raw_remote_dst_sig",
                    "idx_rtu_cdr_files_received_at_id_asc",
                    "idx_rtu_cdr_files_pending_queue",
                    "idx_rtu_cdr_files_filename_trgm",
                    "idx_rtu_cdr_files_remote_ip_trgm",
                },
                "block_smg_cdr": {
                    "idx_smg_cdr_details_marker_time_desc_id_asc",
                    "idx_smg_cdr_details_marker_redirect",
                    "idx_smg_cdr_details_marker_release_code",
                    "idx_smg_cdr_details_marker_release_side",
                    "idx_smg_cdr_details_marker_wait_sec",
                    "idx_smg_cdr_raw_marker_time_desc_id_asc",
                    "idx_smg_cdr_raw_marker_duration",
                    "idx_smg_cdr_raw_marker_release_cause",
                    "idx_smg_cdr_raw_marker_in_ip",
                    "idx_smg_cdr_raw_marker_out_ip",
                    "idx_smg_cdr_files_received_at_id_asc",
                    "idx_smg_cdr_files_pending_queue",
                    "idx_smg_cdr_files_marker_named_id_desc",
                    "idx_smg_cdr_files_filename_trgm",
                },
                "block_directories": {
                    "idx_num_res_code_id",
                    "idx_num_res_code_full_range",
                    "idx_num_res_operator",
                    "idx_num_res_source_file",
                    "idx_grchc_loc_country_name",
                    "idx_grchc_loc_region_name",
                    "idx_grchc_loc_city_name",
                    "idx_grchc_facets_col_val_cnt",
                },
                "block_variables": {
                    "idx_variables_marking_equipment_id",
                    "idx_variables_marking_client_trgm",
                    "idx_variables_marking_supplier_trgm",
                    "idx_variables_masks_mask_id",
                    "idx_variables_masks_premium_price",
                    "idx_variables_tariffs_region",
                    "idx_variables_tariffs_price",
                    "idx_variables_tariffs_region_trgm",
                    "idx_variables_tariffs_direction_trgm",
                },
            }

            for schema_name, idx_names in expected_indexes.items():
                rows = await conn.fetch(
                    """
                    SELECT c.relname AS indexname
                    FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = $1
                      AND c.relkind IN ('i', 'I')
                    """,
                    schema_name,
                )
                present = {str(r["indexname"]) for r in rows}
                missing = idx_names - present
                assert not missing, f"Missing indexes in {schema_name}: {sorted(missing)}"
    finally:
        await db.close()


def test_grchc_collector_preserves_stage5_indexes_on_swap() -> None:
    """Blue-green GeoIP swap in grchc_collector.py must recreate and rename all 004 GRCHC indexes."""
    src = inspect.getsource(grchc_collector.load_grchc_zips_into_db) + "\n" + grchc_collector._SWAP_GRCHC_TABLES_SQL
    for idx_name in (
        "idx_grchc_loc_country_name",
        "idx_grchc_loc_region_name",
        "idx_grchc_loc_city_name",
        "idx_grchc_facets_col_val_cnt",
    ):
        assert f"{idx_name}_stg" in src
        assert f"RENAME TO {idx_name}" in src


def test_cdr_blocks_wire_scoped_total_count_loaders_per_view() -> None:
    """RTU and SMG CDR blocks/views must expose scoped_total_count_loader cleanly across views."""
    assert RTU_CDR_DETAILS_BLOCK.scoped_total_count_loader is not None
    rtu_raw_eff, _ = RTU_CDR_RAW_BLOCK.resolve_view("raw")
    rtu_files_eff, _ = RTU_CDR_RAW_BLOCK.resolve_view("files")
    assert rtu_raw_eff.scoped_total_count_loader is not None
    assert rtu_files_eff.scoped_total_count_loader is not None
    assert rtu_raw_eff.scoped_total_count_loader is not rtu_files_eff.scoped_total_count_loader

    assert SMG_CDR_DETAILS_BLOCK.scoped_total_count_loader is not None
    smg_raw_eff, _ = SMG_CDR_RAW_BLOCK.resolve_view("raw")
    smg_files_eff, _ = SMG_CDR_RAW_BLOCK.resolve_view("files")
    assert smg_raw_eff.scoped_total_count_loader is not None
    assert smg_files_eff.scoped_total_count_loader is not None
    assert smg_raw_eff.scoped_total_count_loader is not smg_files_eff.scoped_total_count_loader


@pytest.mark.asyncio
async def test_query_engine_monthly_stats_cache_hits_isolation_invalidation_ttl_and_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify QueryEngine monthly_*_stats cache: hits, scope isolation, filter safety, version & TTL invalidation, and drift fallback."""
    schema = "block_test_stage5_cache"
    block_id = "test_stage5_scoped"
    db = Database(settings.database_url, command_timeout=30.0)
    await db.connect()
    pool = db.require_pool()
    engine = QueryEngine()

    loader_calls: list[tuple[str, str]] = []
    options_calls: list[tuple[str, str]] = []

    def _scope_where(custom_filters: dict[str, Any], add_param: AddParamFn) -> list[str]:
        month = str(custom_filters.get("month") or "2026-12").strip()
        node = str(custom_filters.get("node") or "NODE-A").strip()
        p_m = add_param(month)
        p_n = add_param(node)
        return [f'"month_key" = {p_m}', f'"node_key" = {p_n}']

    async def _scoped_total_loader(
        conn: asyncpg.Connection,
        _block: BlockDefinition,
        custom_filters: dict[str, Any],
    ) -> int | None:
        month = str(custom_filters.get("month") or "2026-12").strip()
        node = str(custom_filters.get("node") or "NODE-A").strip()
        loader_calls.append((month, node))
        val = await conn.fetchval(
            f'SELECT row_count FROM "{schema}".monthly_stats WHERE month_key = $1 AND node_key = $2',
            month,
            node,
        )
        return int(val) if val is not None else None

    async def _options_loader(
        conn_pool: asyncpg.Pool,
        _block: BlockDefinition,
        custom_filters: dict[str, Any],
    ) -> dict[str, list[dict[str, Any]]]:
        month = str(custom_filters.get("month") or "2026-12").strip()
        node = str(custom_filters.get("node") or "NODE-A").strip()
        options_calls.append((month, node))
        async with conn_pool.acquire() as conn:
            rows = await conn.fetch(
                f'SELECT month_key, node_key, row_count FROM "{schema}".monthly_stats ORDER BY month_key DESC, node_key ASC'
            )
        return {
            "month": [
                {"value": r["month_key"], "label": f"{r['month_key']} ({r['row_count']})", "count": int(r["row_count"])}
                for r in rows
                if r["node_key"] == node
            ]
        }

    block = BlockDefinition(
        id=block_id,
        title="Stage 5 Scoped Test",
        schema_name=schema,
        table_name="events",
        pk_column="id",
        default_sort_column="id",
        default_sort_dir="asc",
        page_size=5,
        columns=(
            ColumnSpec(key="id", label="ID", type="integer"),
            ColumnSpec(key="month_key", label="Month", type="text"),
            ColumnSpec(key="node_key", label="Node", type="text"),
            ColumnSpec(key="status", label="Status", type="enum"),
        ),
        toolbar_controls=(
            ToolbarControlSpec(id="month", kind="month_select", label="Месяц", is_scope=True),
            ToolbarControlSpec(id="node", kind="select", label="Узел", is_scope=True),
        ),
        scope_where_builder=_scope_where,
        scoped_total_count_loader=_scoped_total_loader,
        toolbar_options_loader=_options_loader,
    )

    try:
        async with pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await conn.execute(f'CREATE SCHEMA "{schema}"')
            await conn.execute(
                f"""
                CREATE TABLE "{schema}".events (
                    id INTEGER PRIMARY KEY,
                    month_key TEXT NOT NULL,
                    node_key TEXT NOT NULL,
                    status TEXT NOT NULL
                );
                CREATE TABLE "{schema}".monthly_stats (
                    month_key TEXT NOT NULL,
                    node_key TEXT NOT NULL,
                    row_count BIGINT NOT NULL,
                    PRIMARY KEY (month_key, node_key)
                );
                """
            )
            # 12 rows in 2026-12 / NODE-A (4 ok, 8 fail), 7 rows in 2026-11 / NODE-A, 9 rows in 2026-12 / NODE-B
            rows: list[tuple[int, str, str, str]] = []
            row_id = 1
            for idx in range(12):
                rows.append((row_id, "2026-12", "NODE-A", "ok" if idx < 4 else "fail"))
                row_id += 1
            for idx in range(7):
                rows.append((row_id, "2026-11", "NODE-A", "ok"))
                row_id += 1
            for idx in range(9):
                rows.append((row_id, "2026-12", "NODE-B", "fail"))
                row_id += 1
            await conn.executemany(
                f'INSERT INTO "{schema}".events (id, month_key, node_key, status) VALUES ($1, $2, $3, $4)',
                rows,
            )
            await conn.executemany(
                f'INSERT INTO "{schema}".monthly_stats (month_key, node_key, row_count) VALUES ($1, $2, $3)',
                [
                    ("2026-12", "NODE-A", 12),
                    ("2026-11", "NODE-A", 7),
                    ("2026-12", "NODE-B", 9),
                ],
            )
            await conn.execute(
                """
                INSERT INTO core.block_state (block_id, data_version, sync_status)
                VALUES ($1, 1, 'ok')
                ON CONFLICT (block_id) DO UPDATE SET data_version = 1, sync_status = 'ok'
                """,
                block_id,
            )

        monkeypatch.setattr(settings, "oss_stats_cache_ttl_seconds", 30.0)

        # 1. First unfiltered query with limit=5 (< 12 rows => has_more=True) populates cache
        res1 = await engine.query_rows(
            pool,
            block,
            TableQueryRequest(custom_filters={"month": "2026-12", "node": "NODE-A"}, offset=0, limit=5),
        )
        assert res1["table_total"] == 12
        assert res1["filtered_total"] == 12
        assert res1["has_more"] is True
        assert loader_calls == [("2026-12", "NODE-A")]
        assert options_calls == [("2026-12", "NODE-A")]

        # Mutate returned toolbar_options to verify cache returns isolated deep copies
        res1["toolbar_options"]["month"].append({"value": "9999-99", "label": "CORRUPT", "count": 999})

        # 2. Second query on same scope hits BOTH scoped_total and toolbar_options cache (0 extra loader calls!)
        hits_before = engine.stats_cache_hits
        res2 = await engine.query_rows(
            pool,
            block,
            TableQueryRequest(custom_filters={"month": "2026-12", "node": "NODE-A"}, offset=5, limit=5),
        )
        assert res2["table_total"] == 12
        assert res2["filtered_total"] == 12
        assert len(loader_calls) == 1
        assert len(options_calls) == 1
        assert engine.stats_cache_hits == hits_before + 2
        assert all(o["value"] != "9999-99" for o in res2["toolbar_options"]["month"])

        # 3. Filtered query MUST compute exact filtered_total (4, never cached 12) while reusing cached table_total (12)
        res_flt = await engine.query_rows(
            pool,
            block,
            TableQueryRequest(
                custom_filters={"month": "2026-12", "node": "NODE-A"},
                filters={"status": ColumnFilter(values=["ok"])},
                offset=0,
                limit=2,
            ),
        )
        assert res_flt["filtered_total"] == 4
        assert res_flt["table_total"] == 12
        assert len(loader_calls) == 1  # still cached for table_total!

        # 4. Different scope (month or node) MUST NOT bleed cached totals from 2026-12 / NODE-A
        res_other_month = await engine.query_rows(
            pool,
            block,
            TableQueryRequest(custom_filters={"month": "2026-11", "node": "NODE-A"}, offset=0, limit=5),
        )
        assert res_other_month["table_total"] == 7
        assert res_other_month["filtered_total"] == 7

        res_other_node = await engine.query_rows(
            pool,
            block,
            TableQueryRequest(custom_filters={"month": "2026-12", "node": "NODE-B"}, offset=0, limit=5),
        )
        assert res_other_node["table_total"] == 9
        assert res_other_node["filtered_total"] == 9
        assert len(loader_calls) == 3

        # 5. Version bump invalidates cache immediately
        async with pool.acquire() as conn:
            await conn.execute(
                f'INSERT INTO "{schema}".events (id, month_key, node_key, status) VALUES (100, $1, $2, $3)',
                "2026-12",
                "NODE-A",
                "ok",
            )
            await conn.execute(
                f'UPDATE "{schema}".monthly_stats SET row_count = 13 WHERE month_key = $1 AND node_key = $2',
                "2026-12",
                "NODE-A",
            )
        await db.bump_block_version(block_id, sync_status="ok")

        res_after_bump = await engine.query_rows(
            pool,
            block,
            TableQueryRequest(custom_filters={"month": "2026-12", "node": "NODE-A"}, offset=0, limit=5),
        )
        assert res_after_bump["table_total"] == 13
        assert res_after_bump["filtered_total"] == 13
        assert res_after_bump["data_version"] == 2
        assert len(loader_calls) == 4

        # 6. TTL expiry forces refresh even without data_version bump
        monkeypatch.setattr(settings, "oss_stats_cache_ttl_seconds", 0.05)
        engine.invalidate_stats_cache(pool=pool, block_id=block_id)
        await engine.query_rows(
            pool,
            block,
            TableQueryRequest(custom_filters={"month": "2026-12", "node": "NODE-A"}, offset=0, limit=5),
        )
        calls_before_sleep = len(loader_calls)
        await asyncio.sleep(0.08)
        await engine.query_rows(
            pool,
            block,
            TableQueryRequest(custom_filters={"month": "2026-12", "node": "NODE-A"}, offset=0, limit=5),
        )
        assert len(loader_calls) == calls_before_sleep + 1

        # 7. Drift sanity guard: if monthly_stats reports 0 (or < observed page) while rows exist,
        #    QueryEngine falls back to exact SELECT COUNT(*)!
        monkeypatch.setattr(settings, "oss_stats_cache_ttl_seconds", 30.0)
        engine.invalidate_stats_cache(pool=pool, block_id=block_id)
        async with pool.acquire() as conn:
            await conn.execute(
                f'UPDATE "{schema}".monthly_stats SET row_count = 3 WHERE month_key = $1 AND node_key = $2',
                "2026-12",
                "NODE-A",
            )
        res_drift = await engine.query_rows(
            pool,
            block,
            TableQueryRequest(custom_filters={"month": "2026-12", "node": "NODE-A"}, offset=0, limit=5),
        )
        assert res_drift["table_total"] == 13
        assert res_drift["filtered_total"] == 13

        # 8. data_version == 0 must not persist entries in memory cache
        engine.invalidate_stats_cache(pool=pool, block_id=block_id)
        async with pool.acquire() as conn:
            await conn.execute(
                f'UPDATE "{schema}".monthly_stats SET row_count = 13 WHERE month_key = $1 AND node_key = $2',
                "2026-12",
                "NODE-A",
            )
            await conn.execute(
                "UPDATE core.block_state SET data_version = 0 WHERE block_id = $1",
                block_id,
            )
        calls_v0 = len(loader_calls)
        await engine.query_rows(
            pool,
            block,
            TableQueryRequest(custom_filters={"month": "2026-12", "node": "NODE-A"}, offset=0, limit=5),
        )
        await engine.query_rows(
            pool,
            block,
            TableQueryRequest(custom_filters={"month": "2026-12", "node": "NODE-A"}, offset=0, limit=5),
        )
        assert len(loader_calls) == calls_v0 + 2
    finally:
        async with pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await conn.execute("DELETE FROM core.block_state WHERE block_id = $1", block_id)
        await db.close()


@pytest.mark.asyncio
async def test_rtu_and_smg_scoped_total_count_loaders_accuracy() -> None:
    """Real RTU `monthly_stats` and SMG `monthly_node_stats` loaders handle populated, missing, default, and sentinel scopes."""
    db = Database(settings.database_url, command_timeout=30.0)
    await db.connect()
    pool = db.require_pool()
    try:
        reg = BlockRegistry()
        reg.discover("blocks")
        await sync_registered_blocks_db(pool, reg.list_blocks(), run_startup_hooks=False)

        async with pool.acquire() as conn:
            async with conn.transaction():
                # RTU monthly_stats check (inside rolled-back transaction so test DB stays clean)
                await conn.execute("DELETE FROM block_rtu_cdr.monthly_stats")
                rtu_det_loader = make_rtu_scoped_total_count_loader(RTU_VIEW_DETAILS)
                rtu_raw_loader = make_rtu_scoped_total_count_loader(RTU_VIEW_RAW)
                rtu_files_loader = make_rtu_scoped_total_count_loader(RTU_VIEW_FILES)

                # Empty stats table -> None (forces safe COUNT(*) fallback)
                assert await rtu_det_loader(conn, RTU_CDR_DETAILS_BLOCK, {"month": "2026-12"}) is None

                await conn.execute(
                    """
                    INSERT INTO block_rtu_cdr.monthly_stats (view_key, month_key, row_count)
                    VALUES ('details', '2026-12', 42000), ('raw', '2026-12', 42500), ('files', '2026-12', 18)
                    """
                )
                assert await rtu_det_loader(conn, RTU_CDR_DETAILS_BLOCK, {"month": "2026-12"}) == 42000
                assert await rtu_det_loader(conn, RTU_CDR_DETAILS_BLOCK, {"month": "2026-11"}) == 0
                assert await rtu_raw_loader(conn, RTU_CDR_RAW_BLOCK, {"month": "2026-12"}) == 42500
                assert await rtu_files_loader(conn, RTU_CDR_RAW_BLOCK, {"month": "2026-12"}) == 18

                # SMG monthly_node_stats check (synthetic RFC/example markers)
                await conn.execute("DELETE FROM block_smg_cdr.monthly_node_stats")
                await conn.execute("DELETE FROM block_smg_cdr.sources")
                smg_det_loader = make_smg_scoped_total_count_loader(SMG_VIEW_DETAILS)
                smg_raw_loader = make_smg_scoped_total_count_loader(SMG_VIEW_RAW)
                smg_files_loader = make_smg_scoped_total_count_loader(SMG_VIEW_FILES)

                assert await smg_det_loader(conn, SMG_CDR_DETAILS_BLOCK, {"month": "2026-12", "node": "SMG-TEST-01"}) is None
                assert await smg_det_loader(conn, SMG_CDR_DETAILS_BLOCK, {"month": "2026-12", "node": ALL_FILES_NODE_VALUE}) == 0
                assert await smg_det_loader(conn, SMG_CDR_DETAILS_BLOCK, {"month": "2026-12", "node": UNASSIGNED_NODE_VALUE}) == 0

                await conn.execute(
                    """
                    INSERT INTO block_smg_cdr.sources (source_marker, node_name, address, timezone, sort_order)
                    VALUES
                        ('SMG-TEST-01', 'Тест-Узел-1', '192.0.2.10', 'Europe/Moscow', 10),
                        ('SMG-TEST-02', 'Тест-Узел-2', '198.51.100.20', 'Asia/Novosibirsk', 20)
                    """
                )
                await conn.execute(
                    """
                    INSERT INTO block_smg_cdr.monthly_node_stats (view_key, month_key, source_marker, row_count)
                    VALUES
                        ('details', '2026-12', 'SMG-TEST-01', 1500),
                        ('details', '2026-12', 'SMG-TEST-02', 3200),
                        ('raw', '2026-12', 'SMG-TEST-01', 1505),
                        ('files', '2026-12', 'SMG-TEST-01', 10),
                        ('files', '2026-12', 'SMG-TEST-02', 14),
                        ('files', '2026-12', '', 3),
                        ('files', '2026-12', 'SMG-LEGACY-99', 2)
                    """
                )
                # Default node picks sort_order ASC -> SMG-TEST-01
                assert await smg_det_loader(conn, SMG_CDR_DETAILS_BLOCK, {"month": "2026-12"}) == 1500
                assert await smg_det_loader(conn, SMG_CDR_DETAILS_BLOCK, {"month": "2026-12", "node": "SMG-TEST-02"}) == 3200
                assert await smg_det_loader(conn, SMG_CDR_DETAILS_BLOCK, {"month": "2026-11", "node": "SMG-TEST-01"}) == 0
                assert await smg_raw_loader(conn, SMG_CDR_RAW_BLOCK, {"month": "2026-12", "node": "SMG-TEST-01"}) == 1505

                # Files view: all files (10+14+3+2=29), specific node (14), unassigned ('' + unknown = 3+2=5)
                assert await smg_files_loader(conn, SMG_CDR_RAW_BLOCK, {"month": "2026-12"}) == 29
                assert await smg_files_loader(conn, SMG_CDR_RAW_BLOCK, {"month": "2026-12", "node": ALL_FILES_NODE_VALUE}) == 29
                assert await smg_files_loader(conn, SMG_CDR_RAW_BLOCK, {"month": "2026-12", "node": "SMG-TEST-02"}) == 14
                assert await smg_files_loader(conn, SMG_CDR_RAW_BLOCK, {"month": "2026-12", "node": UNASSIGNED_NODE_VALUE}) == 5

                # Raise intentional rollback via savepoint? Instead clean up cleanly before commit.
                await conn.execute("DELETE FROM block_rtu_cdr.monthly_stats")
                await conn.execute("DELETE FROM block_smg_cdr.monthly_node_stats")
                await conn.execute("DELETE FROM block_smg_cdr.sources")
    finally:
        await db.close()


def test_worker_heartbeat_writes_fresh_timestamp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Worker healthcheck heartbeat writes a fresh Unix timestamp file in writable temp dir."""
    hb = tmp_path / "oss_worker_heartbeat"
    monkeypatch.setattr("app.worker.WORKER_HEARTBEAT_PATH", hb)
    worker = BlockWorker()
    before = time.time() - 1.0
    worker._write_heartbeat()
    assert hb.is_file()
    val = float(hb.read_text(encoding="ascii").strip())
    assert before <= val <= time.time() + 1.0
    assert time.time() - hb.stat().st_mtime < 5.0


def test_query_engine_invalidate_cache_does_not_raise_on_empty() -> None:
    """Calling invalidate_stats_cache on global query_engine is always safe."""
    query_engine.invalidate_stats_cache(block_id="nonexistent_block")
    query_engine.invalidate_stats_cache()
