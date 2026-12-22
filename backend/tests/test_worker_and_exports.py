from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.config import settings
from app.core.block_contract import BlockDefinition, CollectorSpec, ColumnSpec
from app.core.migrations import apply_directory_migrations
from app.core.xlsx_export import TableExportRequest, export_block_to_xlsx, get_xlsx_export_semaphore
from app.db import Database
from app.worker import (
    CANCELLED_SYNC_ERROR,
    STALE_CMD_ERROR,
    STALE_SYNC_ERROR,
    BlockWorker,
    prune_expired_core_records,
    recover_stale_running_states,
)


def test_database_and_worker_command_timeouts_are_separated() -> None:
    api_db = Database(settings.database_url)
    assert api_db.command_timeout == 30.0

    worker = BlockWorker()
    assert worker.db.command_timeout is None


@pytest.mark.asyncio
async def test_worker_startup_recovery_and_cancelled_error_cleanup() -> None:
    db = Database(settings.database_url, command_timeout=None)
    await db.connect()
    pool = db.require_pool()
    synthetic_block_id = "test_worker_recovery_block"
    cmd_id: int | None = None

    try:
        # Seed synthetic stuck 'running' block_state and sync_command rows
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO core.block_state (block_id, sync_status, last_error)
                VALUES ($1, 'running', NULL)
                ON CONFLICT (block_id) DO UPDATE SET sync_status = 'running', last_error = NULL
                """,
                synthetic_block_id,
            )
            cmd_id = await conn.fetchval(
                """
                INSERT INTO core.sync_commands (block_id, action_id, payload, status)
                VALUES ($1, 'sync_now', '{}'::jsonb, 'running')
                RETURNING id
                """,
                synthetic_block_id,
            )

        recovered_blocks, recovered_cmds = await recover_stale_running_states(pool)
        assert recovered_blocks >= 1
        assert recovered_cmds >= 1

        async with pool.acquire() as conn:
            st_row = await conn.fetchrow(
                "SELECT sync_status, last_error FROM core.block_state WHERE block_id = $1",
                synthetic_block_id,
            )
            cmd_row = await conn.fetchrow(
                "SELECT status, error, processed_at FROM core.sync_commands WHERE id = $1",
                cmd_id,
            )

        assert st_row["sync_status"] == "error"
        assert st_row["last_error"] == STALE_SYNC_ERROR
        assert cmd_row["status"] == "error"
        assert cmd_row["error"] == STALE_CMD_ERROR
        assert cmd_row["processed_at"] is not None

        # Verify CancelledError inside run_collector_once resets block_state out of 'running'
        started = asyncio.Event()

        async def _slow_collector(_ctx):
            started.set()
            await asyncio.sleep(30.0)
            return 0

        worker = BlockWorker()
        worker.db = db
        block = BlockDefinition(
            id=synthetic_block_id,
            title="Synthetic Worker Block",
            table_name="dummy_tbl",
            columns=(ColumnSpec(key="id", label="ID"),),
            collector=CollectorSpec(handler=_slow_collector, interval_seconds=60.0),
        )

        task = asyncio.create_task(worker.run_collector_once(block))
        await asyncio.wait_for(started.wait(), timeout=5.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        async with pool.acquire() as conn:
            st_after_cancel = await conn.fetchrow(
                "SELECT sync_status, last_error FROM core.block_state WHERE block_id = $1",
                synthetic_block_id,
            )
        assert st_after_cancel["sync_status"] == "error"
        assert st_after_cancel["last_error"] == CANCELLED_SYNC_ERROR
    finally:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM core.block_state WHERE block_id = $1", synthetic_block_id)
            if cmd_id is not None:
                await conn.execute("DELETE FROM core.sync_commands WHERE id = $1", cmd_id)
        await db.close()


@pytest.mark.asyncio
async def test_scheduler_loop_backs_off_when_collector_already_running() -> None:
    db = Database(settings.database_url, command_timeout=None)
    await db.connect()
    pool = db.require_pool()
    synthetic_block_id = "test_scheduler_spin_guard"

    try:
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO core.block_state (block_id, data_version, sync_status, last_synced_at)
                VALUES ($1, 1, 'running', $2)
                ON CONFLICT (block_id) DO UPDATE
                SET data_version = 1, sync_status = 'running', last_synced_at = $2
                """,
                synthetic_block_id,
                datetime.now(timezone.utc) - timedelta(hours=2),
            )

        worker = BlockWorker()
        worker.db = db

        async def _dummy(_ctx):
            return 0

        block = BlockDefinition(
            id=synthetic_block_id,
            title="Spin Guard",
            group_id="test_spin_group",
            table_name="dummy_tbl",
            columns=(ColumnSpec(key="id", label="ID"),),
            collector=CollectorSpec(handler=_dummy, interval_seconds=60.0, run_on_start=False),
        )

        # Hold the per-block lock so run_collector_once returns skipped/already_running
        wait_timeouts: list[float | None] = []

        async def _spy_wait(block_id: str, timeout: float | None) -> bool:
            wait_timeouts.append(timeout)
            worker.request_stop()
            return True

        worker._wait_for_schedule_or_stop = _spy_wait  # type: ignore[method-assign]

        async with worker._lock_for(synthetic_block_id):
            await asyncio.wait_for(worker._scheduler_loop(block), timeout=5.0)

        assert wait_timeouts == [5.0]
    finally:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM core.block_state WHERE block_id = $1", synthetic_block_id)
        await db.close()


@pytest.mark.asyncio
async def test_apply_directory_migrations_serializes_concurrent_runs_with_advisory_lock(
    tmp_path: Path,
) -> None:
    db = Database(settings.database_url, command_timeout=30.0)
    await db.connect()
    pool = db.require_pool()
    scope = "test:advisory_lock_scope"
    schema = "test_advisory_mig_schema"

    mig_dir = tmp_path / "migs"
    mig_dir.mkdir()
    (mig_dir / "001_init.sql").write_text(
        f"SELECT pg_sleep(0.15); CREATE TABLE {schema}.items (id INT PRIMARY KEY);",
        encoding="utf-8",
    )

    try:
        res_a, res_b = await asyncio.gather(
            apply_directory_migrations(pool, scope=scope, migrations_dir=mig_dir, ensure_schema=schema),
            apply_directory_migrations(pool, scope=scope, migrations_dir=mig_dir, ensure_schema=schema),
        )
        # Exactly one caller applies the migration; the second waits on advisory lock and sees it already applied
        assert sorted([len(res_a), len(res_b)]) == [0, 1]
    finally:
        async with pool.acquire() as conn:
            await conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            await conn.execute("DELETE FROM core.schema_migrations WHERE scope = $1", scope)
        await db.close()


@pytest.mark.asyncio
async def test_xlsx_export_cleans_temp_file_on_cancelled_error_and_respects_semaphore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "oss_xlsx_export_max_concurrency", 1)
    sem = get_xlsx_export_semaphore()
    assert sem._value == 1

    created_paths: list[Path] = []
    real_mkstemp = __import__("tempfile").mkstemp

    def _tracking_mkstemp(*args, **kwargs):
        fd, name = real_mkstemp(*args, **kwargs)
        created_paths.append(Path(name))
        return fd, name

    monkeypatch.setattr("app.core.xlsx_export.tempfile.mkstemp", _tracking_mkstemp)

    class _CancelCursor:
        async def fetch(self, _n: int, timeout=None):
            raise asyncio.CancelledError()

    class _FakeConn:
        async def fetchrow(self, *args, **kwargs):
            return {"row_count_estimate": 10}

        async def fetchval(self, *args, **kwargs):
            return 10

        def transaction(self, readonly: bool = False):
            class _Tx:
                async def __aenter__(self):
                    return None

                async def __aexit__(self, *exc):
                    return None

            return _Tx()

        async def cursor(self, *args, **kwargs):
            return _CancelCursor()

    class _FakePool:
        def acquire(self):
            conn = _FakeConn()

            class _Acq:
                async def __aenter__(self):
                    return conn

                async def __aexit__(self, *exc):
                    return None

            return _Acq()

    block = BlockDefinition(
        id="test_xlsx_cancel",
        title="Cancel Test",
        table_name="dummy_tbl",
        columns=(ColumnSpec(key="id", label="ID", type="integer"),),
        export_xlsx_enabled=True,
    )

    with pytest.raises(asyncio.CancelledError):
        await export_block_to_xlsx(_FakePool(), block, TableExportRequest())  # type: ignore[arg-type]

    xlsx_paths = [p for p in created_paths if p.name.startswith("oss_export_test_xlsx_cancel_")]
    assert len(xlsx_paths) == 1
    assert all(not p.exists() for p in created_paths), "All temp XLSX and xlsxwriter files must be unlinked on CancelledError"
    assert sem._value == 1, "Semaphore must be released on CancelledError"


@pytest.mark.asyncio
async def test_sync_now_command_deduplication_and_api_csrf(oss_client) -> None:
    from app.core.block_contract import (
        ConnectionTestResult,
        ConnectionTestSpec,
        GroupSettingsSpec,
        SettingFieldSpec,
    )
    from tests.conftest import TEST_BLOCK_ID

    client, app = oss_client
    db = app.state.db
    pool = db.require_pool()

    # 1. Verify CSRF Origin check on actions and settings endpoints
    bad_headers = {"Origin": "https://evil.example"}
    r_action = await client.post(
        f"/api/blocks/{TEST_BLOCK_ID}/actions/ping",
        json={"payload": {}},
        headers=bad_headers,
    )
    assert r_action.status_code == 403

    synthetic_group = "test_csrf_group"
    app.state.registry.register_group_settings(
        GroupSettingsSpec(
            group_id=synthetic_group,
            group_title="CSRF Test Group",
            fields=(SettingFieldSpec(key="note", label="Note", section="Main"),),
            connection_tests=(
                ConnectionTestSpec(
                    id="noop",
                    section="Main",
                    label="Test",
                    handler=lambda _eff: asyncio.sleep(0, result=ConnectionTestResult(ok=True, message="ok")),
                ),
            ),
        )
    )
    try:
        r_put = await client.put(
            f"/api/block-groups/{synthetic_group}/settings",
            json={"values": {"note": "x"}},
            headers=bad_headers,
        )
        assert r_put.status_code == 403

        r_test = await client.post(
            f"/api/block-groups/{synthetic_group}/settings/test-connection/noop",
            json={"values": {}},
            headers=bad_headers,
        )
        assert r_test.status_code == 403
    finally:
        app.state.registry._group_settings.pop(synthetic_group, None)

    # 2. Verify deduplication of sync_now commands (both DB helper and HTTP action endpoint)
    from app.core.block_contract import ActionSpec

    synth_block = "test_dedup_sync_block"
    app.state.registry.register(
        BlockDefinition(
            id=synth_block,
            title="Dedup Test",
            table_name="dummy_tbl",
            columns=(ColumnSpec(key="id", label="ID"),),
            actions=(ActionSpec(id="sync_now", label="Sync"),),
        )
    )
    try:
        # 2a. Empty queue -> inserts a new command and returns deduplicated=False
        cmd_id_new, was_dup = await db.enqueue_worker_command_ex(
            synth_block, "sync_now", {}, deduplicate=True
        )
        assert cmd_id_new > 0
        assert was_dup is False

        # 2b. Seed an active 'running' command (untouched by the live worker container)
        #     and verify concurrent DB calls + HTTP endpoint all deduplicate to running_id
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM core.sync_commands WHERE block_id = $1", synth_block)
            running_id = await conn.fetchval(
                """
                INSERT INTO core.sync_commands (block_id, action_id, payload, status)
                VALUES ($1, 'sync_now', '{}'::jsonb, 'running')
                RETURNING id
                """,
                synth_block,
            )

        results = await asyncio.gather(
            db.enqueue_worker_command_ex(synth_block, "sync_now", {}, deduplicate=True),
            db.enqueue_worker_command_ex(synth_block, "sync_now", {}, deduplicate=True),
            db.enqueue_worker_command_ex(synth_block, "sync_now", {}, deduplicate=True),
        )
        assert all(cid == running_id and dup is True for cid, dup in results)

        http_res = await client.post(
            f"/api/blocks/{synth_block}/actions/sync_now",
            json={"payload": {}},
        )
        assert http_res.status_code == 200
        http_body = http_res.json()
        assert http_body["status"] == "queued"
        assert http_body["command_id"] == running_id
        assert http_body["deduplicated"] is True

        async with pool.acquire() as conn:
            cnt = await conn.fetchval(
                "SELECT COUNT(*) FROM core.sync_commands WHERE block_id = $1 AND action_id = 'sync_now'",
                synth_block,
            )
        assert cnt == 1
    finally:
        app.state.registry.unregister(synth_block)
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM core.sync_commands WHERE block_id = $1", synth_block)


@pytest.mark.asyncio
async def test_prune_expired_core_records_removes_only_old_finished_and_expired() -> None:
    db = Database(settings.database_url, command_timeout=30.0)
    await db.connect()
    pool = db.require_pool()
    synth_block = "test_housekeeping_block"
    synth_token_hash = "test_expired_session_hash_stage2a"

    try:
        old_ts = datetime.now(timezone.utc) - timedelta(days=45)
        recent_ts = datetime.now(timezone.utc) - timedelta(days=2)
        async with pool.acquire() as conn:
            old_done_id = await conn.fetchval(
                """
                INSERT INTO core.sync_commands (block_id, action_id, status, created_at, processed_at)
                VALUES ($1, 'sync_now', 'done', $2, $2)
                RETURNING id
                """,
                synth_block,
                old_ts,
            )
            recent_done_id = await conn.fetchval(
                """
                INSERT INTO core.sync_commands (block_id, action_id, status, created_at, processed_at)
                VALUES ($1, 'sync_now', 'done', $2, $2)
                RETURNING id
                """,
                synth_block,
                recent_ts,
            )
            old_pending_id = await conn.fetchval(
                """
                INSERT INTO core.sync_commands (block_id, action_id, status, created_at)
                VALUES ($1, 'sync_now', 'pending', $2)
                RETURNING id
                """,
                synth_block,
                old_ts,
            )
            has_user = await conn.fetchval("SELECT EXISTS(SELECT 1 FROM core.auth_users WHERE id = 1)")
            if has_user:
                await conn.execute(
                    """
                    INSERT INTO core.auth_sessions (token_hash, user_id, created_at, last_seen_at, expires_at)
                    VALUES ($1, 1, $2, $2, $2)
                    ON CONFLICT (token_hash) DO NOTHING
                    """,
                    synth_token_hash,
                    old_ts,
                )

        del_sessions, del_cmds = await prune_expired_core_records(pool, command_retention_days=30)
        assert del_cmds >= 1
        if has_user:
            assert del_sessions >= 1

        async with pool.acquire() as conn:
            remaining_ids = [
                row["id"]
                for row in await conn.fetch(
                    "SELECT id FROM core.sync_commands WHERE block_id = $1 ORDER BY id",
                    synth_block,
                )
            ]
            session_exists = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM core.auth_sessions WHERE token_hash = $1)",
                synth_token_hash,
            )

        assert old_done_id not in remaining_ids
        assert recent_done_id in remaining_ids
        assert old_pending_id in remaining_ids
        assert session_exists is False
    finally:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM core.sync_commands WHERE block_id = $1", synth_block)
            await conn.execute("DELETE FROM core.auth_sessions WHERE token_hash = $1", synth_token_hash)
        await db.close()
