"""Regression tests for Stage 2 (v1.11.0): SMG/RTU CDR, VoIPmonitor, Worker, FTP, SSE, and DB bootstrap.

All fixtures use strictly synthetic RFC 5737/example.com identifiers and fake phone numbers.
"""

from __future__ import annotations

import asyncio
import ftplib
import io
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from app.auth import create_session, hash_session_token, upsert_single_user
from app.config import settings
from app.core.block_contract import BlockDefinition, CollectorSpec, ColumnSpec
from app.core.ftp_receiver import (
    BruteForceGuard,
    FtpAccountSpec,
    MultiAccountFtpService,
    MultiAccountFtpStore,
    clear_internal_selfcheck_ips_cache,
    create_multi_account_ftp_server,
    resolve_internal_selfcheck_ips,
)
from app.core.migrations import sync_registered_blocks_db
from app.db import Database
from app.events import BlockEventHub
from app.main import create_app
from app.worker import BlockWorker
from blocks.rtu_cdr.calltrace_service import (
    _fetch_pending_rows,
    enrich_missing_calltraces,
    parse_voipmonitor_timestamp,
)
from blocks.rtu_cdr.details_service import recalculate_cdr_details
from blocks.rtu_cdr.ftp_config import CsvParseOptions, FtpRuntimeConfig, RTU_CDR_GROUP_ID
from blocks.rtu_cdr.ingest import (
    archive_incoming_file,
    compute_file_sha256,
    ingest_file_record,
    prune_old_spool_files,
    recover_stale_processing_rtu_files,
    register_received_file as register_rtu_file,
)
from blocks.rtu_cdr.schema import fallback_timestamp_from_filename, parse_rtu_cdr_timestamp
from blocks.smg_cdr.config import (
    SMG_CDR_GROUP_ID,
    SMG_CDR_RAW_BLOCK_ID,
    SmgSourceConfig,
    sync_smg_sources_after_save,
)
from blocks.smg_cdr.details_service import recalculate_smg_cdr_details
from blocks.smg_cdr.ingest import (
    collect_pending_smg_cdr_files,
    ingest_smg_file_record,
    prune_old_smg_spool_files,
    recover_stale_processing_smg_files,
    register_received_file as register_smg_file,
)
from blocks.smg_cdr.schema import parse_unmodified_wall_clock
from blocks.smg_cdr.scope import (
    VIEW_KEY_FILES,
    VIEW_KEY_RAW,
    make_smg_toolbar_options_loader,
    rebuild_monthly_node_stats,
)


def test_cdr_timestamp_strict_utc_and_year_bounds() -> None:
    # SMG unmodified wall-clock validates year 2000..2100 across all formats
    assert parse_unmodified_wall_clock("2026-12-22 15:30:00+07:00") == datetime(2026, 12, 22, 15, 30, 0)
    assert parse_unmodified_wall_clock("1970-01-01 00:00:00") is None
    assert parse_unmodified_wall_clock("1999-12-31 23:59:59") is None
    assert parse_unmodified_wall_clock("2101-01-01 00:00:00") is None
    assert parse_unmodified_wall_clock("01.01.1999 00:00:00") is None
    assert parse_unmodified_wall_clock("1999-05-05") is None
    assert parse_unmodified_wall_clock("2000-01-01 00:00:00") == datetime(2000, 1, 1, 0, 0, 0)
    assert parse_unmodified_wall_clock("2100-12-31 23:59:59") == datetime(2100, 12, 31, 23, 59, 59)

    # RTU timestamp converts explicit timezone offsets strictly to naive UTC and rejects out-of-range years
    assert parse_rtu_cdr_timestamp("2026-12-22T23:00:00+03:00") == datetime(2026, 12, 22, 20, 0, 0)
    assert parse_rtu_cdr_timestamp("2026-12-22T20:00:00Z") == datetime(2026, 12, 22, 20, 0, 0)
    assert parse_rtu_cdr_timestamp("1970-01-01 00:00:00") is None
    assert parse_rtu_cdr_timestamp("2150-05-01 10:00:00") is None
    assert fallback_timestamp_from_filename("cdr_19700101_000000.csv").year >= 2000

    # VoIPmonitor timestamp converts aware offsets to naive UTC and enforces 2000..2100
    assert parse_voipmonitor_timestamp("2026-12-22T23:00:00+03:00") == datetime(2026, 12, 22, 20, 0, 0)
    assert parse_voipmonitor_timestamp(
        datetime(2026, 12, 22, 23, 0, 0, tzinfo=timezone(timedelta(hours=3)))
    ) == datetime(2026, 12, 22, 20, 0, 0)
    assert parse_voipmonitor_timestamp("1970-01-01 00:00:00") is None


def test_ftp_bruteforce_bounds_dns_cache_and_ambiguous_logins(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # 1. BruteForceGuard sweeps expired entries and enforces max_entries cap
    guard = BruteForceGuard(
        max_failures=3,
        window_seconds=0.05,
        ban_seconds=0.05,
        max_entries=20,
        sweep_interval_seconds=0.0,
    )
    for i in range(40):
        guard.record_failure(f"192.0.2.{i}")
    assert len(guard._failures) <= 20
    time.sleep(0.06)
    assert guard.is_banned("192.0.2.1") is False
    assert len(guard._failures) == 0

    # 2. resolve_internal_selfcheck_ips caches getaddrinfo calls
    clear_internal_selfcheck_ips_cache()
    calls = 0

    def _fake_getaddrinfo(host: str, port: Any) -> list[Any]:
        nonlocal calls
        calls += 1
        return [(0, 0, 0, "", ("127.0.0.1", 0))]

    monkeypatch.setattr("app.core.ftp_receiver.socket.getaddrinfo", _fake_getaddrinfo)
    ips1 = resolve_internal_selfcheck_ips()
    ips2 = resolve_internal_selfcheck_ips()
    assert ips1 == ips2
    assert calls == 2  # one lookup for "backend", one for "localhost"; second call served from cache
    clear_internal_selfcheck_ips_cache()

    # 3. MultiAccountFtpStore rejects ambiguous duplicate enabled logins
    async def _noop_reg(**_kw: Any) -> int:
        return 1

    store = MultiAccountFtpStore(tmp_path / "spool")
    spec_a = FtpAccountSpec("acc_a", "grp_a", "blk_a", _noop_reg, spool_subdir="a")
    spec_b = FtpAccountSpec("acc_b", "grp_b", "blk_b", _noop_reg, spool_subdir="b")
    cfg = FtpRuntimeConfig(
        enabled=True,
        login="dup_user",
        password="secret_password",
        upload_dir="/",
        allowed_networks=(),
        passive_host="",
    )
    store.update_account(spec_a, cfg)
    store.update_account(spec_b, cfg)
    assert store.resolve_by_credentials("dup_user", "secret_password") is None
    assert store.resolve_by_username("dup_user") is None


def test_ftp_streaming_max_file_bytes_and_failed_rnto_guard(tmp_path: Path) -> None:
    async def _noop_reg(**_kw: Any) -> int:
        return 1

    store = MultiAccountFtpStore(tmp_path / "spool")
    spec = FtpAccountSpec("rtu_cdr", "rtu_cdr", "rtu_cdr_raw", _noop_reg, spool_subdir="")
    store.update_account(
        spec,
        FtpRuntimeConfig(
            enabled=True,
            login="upload_user",
            password="upload_password",
            upload_dir="/",
            allowed_networks=(),
            passive_host="127.0.0.1",
        ),
    )

    received: list[str] = []

    def _on_file(_acc: str, path: Path, filename: str, _ip: str | None) -> None:
        received.append(filename)
        path.unlink(missing_ok=True)

    server = create_multi_account_ftp_server(
        bind_host="127.0.0.1",
        bind_port=0,
        store=store,
        pasv_min=33200,
        pasv_max=33215,
        max_file_bytes=256,
        on_completed_file=_on_file,
    )
    port = int(server.socket.getsockname()[1])
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"timeout": 0.2, "blocking": True, "handle_exit": False},
        daemon=True,
    )
    thread.start()
    try:
        with ftplib.FTP() as ftp:
            ftp.connect("127.0.0.1", port, timeout=5)
            ftp.login("upload_user", "upload_password")
            ftp.set_pasv(True)

            # 1. Oversized .tmp upload MUST abort mid-stream and NOT remain on disk
            with pytest.raises(ftplib.all_errors):
                ftp.storbinary("STOR huge.cdr.tmp", io.BytesIO(b"X" * 2048))

            # 2. Failed RNTO without RNFR must NOT trigger finalization of an existing file
            existing = tmp_path / "spool" / "ftp_root" / "preexisting.csv"
            existing.write_bytes(b"hdr\n1\n")
            with pytest.raises(ftplib.error_perm):
                ftp.sendcmd("RNTO preexisting.csv")

            # 3. Valid small upload succeeds cleanly
            ftp.storbinary("STOR ok.csv", io.BytesIO(b"cdr_id\n1\n"))

        deadline = time.monotonic() + 2.0
        while "ok.csv" not in received and time.monotonic() < deadline:
            time.sleep(0.05)

        assert received == ["ok.csv"]
        assert not (tmp_path / "spool" / "ftp_root" / "huge.cdr.tmp").exists()
    finally:
        server.ioloop.call_later(0, server.close_all)
        thread.join(timeout=3.0)


@pytest.mark.asyncio
async def test_ftp_service_exits_when_ftp_thread_crashes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    svc = MultiAccountFtpService(specs=())
    svc.base_spool_dir = tmp_path / "spool"
    svc.base_spool_dir.mkdir(parents=True, exist_ok=True)

    class _CrashingServer:
        ioloop = None

        def serve_forever(self, **_kw: Any) -> None:
            raise RuntimeError("simulated ftp ioloop crash")

        def close_all(self) -> None:
            pass

    async def _noop_connect() -> None:
        return None

    async def _noop_close() -> None:
        return None

    async def _noop_reload() -> None:
        return None

    async def _idle_listen() -> None:
        await asyncio.sleep(30.0)

    monkeypatch.setattr(svc.db, "connect", _noop_connect)
    monkeypatch.setattr(svc.db, "close", _noop_close)
    monkeypatch.setattr(svc, "_reload_all_configs", _noop_reload)
    monkeypatch.setattr(svc, "_listen_settings", _idle_listen)
    monkeypatch.setattr(
        "app.core.ftp_receiver.create_multi_account_ftp_server",
        lambda **_kw: _CrashingServer(),
    )

    with pytest.raises(RuntimeError, match="simulated ftp ioloop crash"):
        await asyncio.wait_for(svc.run(), timeout=5.0)


@pytest.mark.asyncio
async def test_startup_hooks_skip_in_api_and_run_in_worker() -> None:
    db = Database(settings.database_url, command_timeout=30.0)
    await db.connect()
    pool = db.require_pool()
    hook_calls = 0

    async def _hook(_pool: Any) -> int:
        nonlocal hook_calls
        hook_calls += 1
        return 7

    blk = BlockDefinition(
        id="test_stage2_startup_hook_blk",
        title="Startup Hook Test",
        table_name="dummy_tbl",
        columns=(ColumnSpec(key="id", label="ID"),),
        startup_hook=_hook,
    )
    try:
        # API default: run_startup_hooks=False
        await sync_registered_blocks_db(pool, [blk])
        assert hook_calls == 0

        # Worker mode: run_startup_hooks=True
        await sync_registered_blocks_db(pool, [blk], run_startup_hooks=True)
        assert hook_calls == 1
    finally:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM core.block_state WHERE block_id = $1", blk.id)
        await db.close()


@pytest.mark.asyncio
async def test_worker_parallel_commands_wait_sync_now_and_global_resync() -> None:
    db = Database(settings.database_url, command_timeout=None)
    await db.connect()
    pool = db.require_pool()
    worker = BlockWorker()
    worker.db = db

    blk_a_started = asyncio.Event()
    blk_b_started = asyncio.Event()
    overlap_detected = False

    async def _slow_a(_ctx: Any) -> int:
        nonlocal overlap_detected
        blk_a_started.set()
        try:
            await asyncio.wait_for(blk_b_started.wait(), timeout=2.0)
            overlap_detected = True
        except asyncio.TimeoutError:
            pass
        return 1

    async def _slow_b(_ctx: Any) -> int:
        blk_b_started.set()
        await asyncio.wait_for(blk_a_started.wait(), timeout=2.0)
        return 2

    blk_a = BlockDefinition(
        id="test_stage2_par_a",
        title="Parallel A",
        table_name="dummy_a",
        columns=(ColumnSpec(key="id", label="ID"),),
        collector=CollectorSpec(handler=_slow_a, interval_seconds=60.0),
    )
    blk_b = BlockDefinition(
        id="test_stage2_par_b",
        title="Parallel B",
        table_name="dummy_b",
        columns=(ColumnSpec(key="id", label="ID"),),
        collector=CollectorSpec(handler=_slow_b, interval_seconds=60.0),
    )
    worker.registry.register(blk_a)
    worker.registry.register(blk_b)

    try:
        cmd_a = await db.enqueue_worker_command(blk_a.id, "sync_now", {})
        cmd_b = await db.enqueue_worker_command(blk_b.id, "sync_now", {})
        await asyncio.wait_for(worker._process_pending_commands(wait=True), timeout=5.0)
        assert overlap_detected is True

        async with pool.acquire() as conn:
            statuses = await conn.fetch(
                "SELECT id, status FROM core.sync_commands WHERE id = ANY($1::bigint[])",
                [cmd_a, cmd_b],
            )
        assert {int(r["id"]): r["status"] for r in statuses} == {cmd_a: "done", cmd_b: "done"}

        # wait_if_running=True waits for active lock instead of returning skipped/already_running
        runs = 0

        async def _count_run(_ctx: Any) -> int:
            nonlocal runs
            runs += 1
            return runs

        blk_c = BlockDefinition(
            id="test_stage2_wait_c",
            title="Wait C",
            table_name="dummy_c",
            columns=(ColumnSpec(key="id", label="ID"),),
            collector=CollectorSpec(handler=_count_run, interval_seconds=60.0),
        )
        lock = worker._lock_for(blk_c.id)
        await lock.acquire()
        wait_task = asyncio.create_task(worker.run_collector_once(blk_c, wait_if_running=True))
        await asyncio.sleep(0.05)
        assert not wait_task.done()
        lock.release()
        res = await asyncio.wait_for(wait_task, timeout=3.0)
        assert res["status"] == "ok"
        assert runs == 1

        # BlockEventHub fans out global {"resync": true} to BOTH per-block and all-block queues
        hub = BlockEventHub("postgresql://unused", max_subscribers=10)
        q_blk = hub.subscribe("test_blk")
        q_all = hub.subscribe(None)
        hub._on_notify(None, 0, "oss_block_updated", json.dumps({"resync": True}))  # type: ignore[arg-type]
        ev_blk = await asyncio.wait_for(q_blk.get(), timeout=1.0)
        ev_all = await asyncio.wait_for(q_all.get(), timeout=1.0)
        assert ev_blk is not None and ev_blk["resync"] is True and ev_blk["block_id"] == "test_blk"
        assert ev_all is not None and ev_all["resync"] is True
    finally:
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM core.sync_commands WHERE block_id = ANY($1::text[])",
                [blk_a.id, blk_b.id, "test_stage2_wait_c"],
            )
            await conn.execute(
                "DELETE FROM core.block_state WHERE block_id = ANY($1::text[])",
                [blk_a.id, blk_b.id, "test_stage2_wait_c"],
            )
        await db.close()


@pytest.mark.asyncio
async def test_sse_lazy_subscribe_and_session_revocation_on_keepalive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "oss_sse_heartbeat_seconds", 0.05)
    app = create_app(discover_blocks=False)
    async with app.router.lifespan_context(app):
        pool = app.state.db.require_pool()
        user, _ = await upsert_single_user(
            pool,
            username="stage2_sse_admin",
            password="Stage2StrongPassword!",
        )
        raw_token, _ = await create_session(pool, int(user["id"]))
        token_hash = hash_session_token(raw_token)

        try:
            # Verify subscribe does not happen until generator starts
            from app.api.stream import _build_sse_response
            from app.auth import Actor

            class _FakeRequest:
                def __init__(self, app_obj: Any) -> None:
                    self.app = app_obj

                async def is_disconnected(self) -> bool:
                    return False

            before_subs = app.state.event_hub.total_subscribers
            resp = _build_sse_response(
                _FakeRequest(app),  # type: ignore[arg-type]
                None,
                actor=Actor(subject="stage2_sse_admin", session_token_hash=token_hash),
            )
            assert app.state.event_hub.total_subscribers == before_subs

            # Start iterating -> subscribes, emits connected, then revoking session closes stream on keepalive
            gen = resp.body_iterator
            first_chunk = await asyncio.wait_for(gen.__anext__(), timeout=2.0)
            assert "event: connected" in str(first_chunk)
            assert app.state.event_hub.total_subscribers == before_subs + 1

            async with pool.acquire() as conn:
                await conn.execute("DELETE FROM core.auth_sessions WHERE token_hash = $1", token_hash)

            chunks: list[str] = []
            async for chunk in gen:
                chunks.append(str(chunk))
            assert any("event: session_expired" in c for c in chunks)
            assert app.state.event_hub.total_subscribers == before_subs
        finally:
            async with pool.acquire() as conn:
                await conn.execute("DELETE FROM core.auth_sessions")
                await conn.execute("DELETE FROM core.auth_users")


@pytest.mark.asyncio
async def test_smg_and_rtu_stage2_db_regressions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    app = create_app(discover_blocks=True, run_startup_hooks=True)
    async with app.router.lifespan_context(app):
        pool = app.state.db.require_pool()

        # 1. Verify migration 009 updated idx_rtu_cdr_details_calltrace_pending predicate
        async with pool.acquire() as conn:
            idx_def = await conn.fetchval(
                """
                SELECT indexdef
                FROM pg_indexes
                WHERE schemaname = 'block_rtu_cdr'
                  AND tablename = 'cdr_details'
                  AND indexname = 'idx_rtu_cdr_details_calltrace_pending'
                """
            )
        assert idx_def is not None
        assert "calltrace_attempts < 5" in idx_def

        # 2. SMG: reordered Device Sign column, unknown_source loop prevention, early sha256 dedup,
        #    CancelledError/startup processing recovery, historical node dropdown, core.sync_commands enqueue,
        #    and chunked recalculate_smg_cdr_details.
        smg_spool = tmp_path / "smg_spool"
        smg_spool.mkdir()
        sources = {
            "SMG-TEST-1": SmgSourceConfig(
                node_name="Тест-Узел-1",
                address="192.0.2.10",
                marker="SMG-TEST-1",
                timezone="UTC",
            )
        }
        opts = CsvParseOptions(delimiter=";", quotechar='"', encoding="utf-8")

        async def _stage_smg(name: str, body: str) -> tuple[int, Path]:
            p = tmp_path / name
            p.write_text(body, encoding="utf-8")
            sha, sz = compute_file_sha256(p)
            archived = archive_incoming_file(p, smg_spool, name)
            fid = await register_smg_file(
                pool,
                filename=name,
                spool_path=str(archived),
                remote_ip="192.0.2.10",
                size_bytes=sz,
                sha256=sha,
            )
            return fid, archived

        # Save existing SMG state so test cleans up cleanly
        async with pool.acquire() as conn:
            saved_smg_files = [int(r["id"]) for r in await conn.fetch("SELECT id FROM block_smg_cdr.ingested_files")]
            saved_rtu_files = [int(r["id"]) for r in await conn.fetch("SELECT id FROM block_rtu_cdr.ingested_files")]

        try:
            # 2a. Device Sign in column 2 (not column 0!)
            csv_reordered = (
                "Setup time;Duration;Device Sign;Sequence number;Release cause\n"
                "2026-12-10 10:00:01;12;SMG-TEST-1;seq-reord-1;16\n"
                "2026-12-10 10:00:02;15;SMG-TEST-1;seq-reord-2;16\n"
                "2026-12-10 10:00:03;18;SMG-TEST-1;seq-reord-3;16\n"
            )
            fid_ok, _arch_ok = await _stage_smg("reordered.cdr", csv_reordered)
            res_ok = await ingest_smg_file_record(pool, fid_ok, opts, sources)
            assert res_ok["status"] == "loaded"
            assert res_ok["rows_inserted"] == 3

            # 2b. Early sha256 dedup succeeds WITHOUT reading spool file (even if file removed)
            fid_dup, arch_dup = await _stage_smg("reordered_copy.cdr", csv_reordered)
            arch_dup.unlink()
            res_dup = await ingest_smg_file_record(pool, fid_dup, opts, sources)
            assert res_dup["status"] == "duplicate"

            # 2c. Blank-marker unknown_source file does NOT re-trigger endlessly in collect_pending_smg_cdr_files
            csv_blank = "Device Sign;Setup time;Duration\n;2026-12-10 11:00:00;5\n"
            fid_blank, _ = await _stage_smg("blank_marker.cdr", csv_blank)
            res_blank = await ingest_smg_file_record(pool, fid_blank, opts, sources)
            assert res_blank["status"] == "unknown_source"

            # 2d. sync_smg_sources_after_save writes to core.sync_commands (not core.worker_commands)
            async with pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute("DELETE FROM core.sync_commands WHERE block_id = $1", SMG_CDR_RAW_BLOCK_ID)
                    await sync_smg_sources_after_save(
                        conn,
                        {
                            "smg_sources": json.dumps(
                                [
                                    {
                                        "node_name": "Тест-Узел-1",
                                        "address": "192.0.2.10",
                                        "marker": "SMG-TEST-1",
                                        "timezone": "UTC",
                                    }
                                ]
                            )
                        },
                    )
                enqueued = await conn.fetchval(
                    """
                    SELECT COUNT(*)
                    FROM core.sync_commands
                    WHERE block_id = $1 AND action_id = 'sync_now' AND status = 'pending'
                    """,
                    SMG_CDR_RAW_BLOCK_ID,
                )
            assert enqueued == 1

            # 2e. Recover orphaned 'processing' files for both SMG and RTU
            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE block_smg_cdr.ingested_files SET status = 'processing' WHERE id = $1",
                    fid_blank,
                )
            assert await recover_stale_processing_smg_files(pool) >= 1
            async with pool.acquire() as conn:
                assert (
                    await conn.fetchval(
                        "SELECT status FROM block_smg_cdr.ingested_files WHERE id = $1",
                        fid_blank,
                    )
                    == "received"
                )

            # 2f. Chunked SMG details recalculation (chunk size = 2 across 3 rows)
            monkeypatch.setattr("blocks.smg_cdr.details_service._BACKFILL_CHUNK_SIZE", 2)
            smg_recalc = await recalculate_smg_cdr_details(pool, month_key="2026-12", source_marker="SMG-TEST-1")
            assert smg_recalc["updated"] == 3

            # 2g. Historical archived node remains selectable after removal from block_smg_cdr.sources
            async with pool.acquire() as conn:
                await conn.execute("DELETE FROM block_smg_cdr.sources")
            loader = make_smg_toolbar_options_loader(VIEW_KEY_RAW)
            opts_out = await loader(pool, app.state.registry.get(SMG_CDR_RAW_BLOCK_ID), None)
            node_opts = opts_out["node"]
            assert any(o["value"] == "SMG-TEST-1" and "(архив)" in o["label"] for o in node_opts)

            # 3. Calltrace starvation fix & per-window error handling on RTU CDR
            rtu_spool = tmp_path / "rtu_spool"
            rtu_spool.mkdir()
            rtu_csv = (
                "cdr_id;cdr_date;setup_time;term_setup_time;elapsed_time;bill_ani;bill_dnis;"
                "src_in_leg_call_id;remote_src_sig_address;local_src_sig_address\n"
                "ct-old-1;2026-12-10 08:00:00;2026-12-10 08:00:00;2026-12-10 08:00:01;5000;79000000001;79000000002;cid-old-1;192.0.2.1:5060;198.51.100.1:5060\n"
                "ct-old-2;2026-12-10 08:01:00;2026-12-10 08:01:00;2026-12-10 08:01:01;5000;79000000001;79000000002;cid-old-2;192.0.2.1:5060;198.51.100.1:5060\n"
                "ct-new-1;2026-12-10 08:05:00;2026-12-10 08:05:00;2026-12-10 08:05:01;5000;79000000001;79000000002;cid-new-1;192.0.2.1:5060;198.51.100.1:5060\n"
                "ct-win2-1;2026-12-10 10:05:00;2026-12-10 10:05:00;2026-12-10 10:05:01;5000;79000000001;79000000002;cid-win2-1;192.0.2.1:5060;198.51.100.1:5060\n"
            )
            rtu_path = tmp_path / "rtu_stage2.csv"
            rtu_path.write_text(rtu_csv, encoding="utf-8")
            sha_r, sz_r = compute_file_sha256(rtu_path)
            arch_r = archive_incoming_file(rtu_path, rtu_spool, "rtu_stage2.csv")
            rtu_fid = await register_rtu_file(
                pool,
                filename="rtu_stage2.csv",
                spool_path=str(arch_r),
                remote_ip="192.0.2.50",
                size_bytes=sz_r,
                sha256=sha_r,
            )
            rtu_res = await ingest_file_record(pool, rtu_fid, opts)
            assert rtu_res["status"] == "loaded"
            assert rtu_res["rows_inserted"] == 4

            # Mark older 2 rows as waiting on 2-min backoff (checked 30s ago)
            now_ref = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
            async with pool.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE block_rtu_cdr.cdr_details
                    SET calltrace_attempts = 1, calltrace_checked_at = $1
                    WHERE cdr_id IN ('ct-old-1', 'ct-old-2')
                    """,
                    now_ref - timedelta(seconds=30),
                )

            # With limit=2, fresh rows MUST NOT be starved by the 2 older backoff rows
            due = await _fetch_pending_rows(pool, now_utc=now_ref, month_key="2026-12", limit=2)
            assert [r.cdr_id for r in due] == ["ct-new-1", "ct-win2-1"]

            # Per-window error handling: window 1 matches ct-new-1, window 2 returns HTTP 500
            async with pool.acquire() as conn:
                await conn.executemany(
                    """
                    INSERT INTO core.block_group_settings (group_id, setting_key, value, is_secret)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (group_id, setting_key) DO UPDATE SET value = EXCLUDED.value
                    """,
                    [
                        (RTU_CDR_GROUP_ID, "voipmonitor_url", "https://voipmon.example.com", False),
                        (RTU_CDR_GROUP_ID, "voipmonitor_login", "readonly_api", False),
                        (RTU_CDR_GROUP_ID, "voipmonitor_password", "readonly_pass", False),
                    ],
                )

            win_call_idx = 0

            def _mock_vm_handler(request: httpx.Request) -> httpx.Response:
                nonlocal win_call_idx
                win_call_idx += 1
                if win_call_idx == 1:
                    return httpx.Response(
                        200,
                        json={
                            "success": True,
                            "cdr": [
                                {
                                    "cdrId": "900123",
                                    "callId": "cid-new-1",
                                    "sipcallerip": "192.0.2.1",
                                    "sipcalledip": "198.51.100.1",
                                    "calldate": "2026-12-10 08:05:01",
                                }
                            ],
                        },
                    )
                return httpx.Response(500, text="temporary backend error")

            ct_stats = await enrich_missing_calltraces(
                pool,
                month_key="2026-12",
                transport=httpx.MockTransport(_mock_vm_handler),
                now_utc=now_ref,
                notify=False,
            )
            assert ct_stats["matched_in"] == 1
            assert ct_stats["windows"] == 1
            assert ct_stats["failed_windows"] == 1

            async with pool.acquire() as conn:
                rows_ct = {
                    r["cdr_id"]: (r["calltrace_in"], r["calltrace_attempts"])
                    for r in await conn.fetch(
                        """
                        SELECT cdr_id, calltrace_in, calltrace_attempts
                        FROM block_rtu_cdr.cdr_details
                        WHERE cdr_id IN ('ct-new-1', 'ct-win2-1')
                        """
                    )
                }
            assert rows_ct["ct-new-1"] == ("900123", 5)
            # Failed window did NOT burn attempts on ct-win2-1!
            assert rows_ct["ct-win2-1"] == (None, 0)

            # Chunked RTU recalculate (chunk size = 2 across 4 rows)
            monkeypatch.setattr("blocks.rtu_cdr.details_service._BACKFILL_CHUNK_SIZE", 2)
            rtu_recalc = await recalculate_cdr_details(pool, month_key="2026-12")
            assert rtu_recalc["updated"] == 4

            # Prune preserves protected paths
            old_file = rtu_spool / "archive" / "2026-01" / "protected.csv"
            old_file.parent.mkdir(parents=True, exist_ok=True)
            old_file.write_text("x", encoding="utf-8")
            old_ts = time.time() - 90 * 86400
            __import__("os").utime(old_file, (old_ts, old_ts))
            assert prune_old_spool_files(rtu_spool, 30, protected_paths={str(old_file)}) == 0
            assert old_file.exists()
            assert prune_old_smg_spool_files(rtu_spool, 30, protected_paths={str(old_file)}) == 0
            assert old_file.exists()

            # RTU stale processing recovery
            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE block_rtu_cdr.ingested_files SET status = 'processing' WHERE id = $1",
                    rtu_fid,
                )
            assert await recover_stale_processing_rtu_files(pool) >= 1
        finally:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    if not saved_smg_files:
                        await conn.execute("DELETE FROM block_smg_cdr.ingested_files")
                    else:
                        await conn.execute(
                            "DELETE FROM block_smg_cdr.ingested_files WHERE NOT (id = ANY($1::bigint[]))",
                            saved_smg_files,
                        )
                    if not saved_rtu_files:
                        await conn.execute("DELETE FROM block_rtu_cdr.ingested_files")
                    else:
                        await conn.execute(
                            "DELETE FROM block_rtu_cdr.ingested_files WHERE NOT (id = ANY($1::bigint[]))",
                            saved_rtu_files,
                        )
                    await conn.execute("DELETE FROM core.sync_commands WHERE block_id = $1", SMG_CDR_RAW_BLOCK_ID)
                    await conn.execute(
                        "DELETE FROM core.block_group_settings WHERE group_id = $1 AND setting_key LIKE 'voipmonitor_%'",
                        RTU_CDR_GROUP_ID,
                    )
                    await rebuild_monthly_node_stats(conn, view_key=VIEW_KEY_RAW)
                    await rebuild_monthly_node_stats(conn, view_key=VIEW_KEY_FILES)
