from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
import uuid
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Literal, Mapping, Sequence

import asyncpg

from app.core.block_contract import ActionHandler, CollectorContext
from app.core.settings_store import get_group_settings_raw
from app.db import BLOCK_UPDATED_CHANNEL, WORKER_COMMAND_CHANNEL
from app.worker import CANCELLED_SYNC_ERROR, STALE_SYNC_ERROR
from blocks.numbering.config import (
    NUMBERING_FREE_BLOCK_ID,
    NUMBERING_GROUP_ID,
    NUMBERING_PURCHASED_BLOCK_ID,
    NUMBERING_SCHEMA,
    NUMBERING_SYNC_BLOCK_ID,
    STAGE_STATUS_DONE,
    STAGE_STATUS_ERROR,
    STAGE_STATUS_IDLE,
    STAGE_STATUS_RUNNING,
    STAGE_STATUS_SKIPPED,
    SYNC_STAGE_BY_KEY,
    SYNC_STAGES,
    make_stage_id,
)
from blocks.numbering.enrichment import (
    delete_provider_numbers_in_db,
    reenrich_numbering_table,
    refresh_purchased_clients_from_rtu,
    replace_provider_numbers_in_db,
)
from blocks.numbering.providers.base import NumberingProvider, ProgressCallback
from blocks.numbering.providers.exolve import ExolveProvider
from blocks.numbering.providers.finenumbers import FinenumbersProvider
from blocks.numbering.providers.mcn import McnProvider
from blocks.numbering.providers.runexis import RunexisProvider
from blocks.numbering.providers.sipout import SipoutProvider
from blocks.numbering.providers.uis import UisProvider

logger = logging.getLogger("oss.numbering.sync")

_HISTORY_MAX_ROWS = 500
_PROGRESS_THROTTLE_SECONDS = 1.2
_NUMBERING_SYNC_LOCK_KEY = f"{NUMBERING_SCHEMA}.sync_group"
_PROCESS_SYNC_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def _get_process_sync_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _PROCESS_SYNC_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _PROCESS_SYNC_LOCKS[loop] = lock
    return lock


@asynccontextmanager
async def numbering_sync_lock(pool: asyncpg.Pool) -> AsyncIterator[None]:
    """Serialize numbering sync, re-enrichment, and cleanup across tasks and worker processes."""
    proc_lock = _get_process_sync_lock()
    async with proc_lock:
        async with pool.acquire() as lock_conn:
            await lock_conn.execute(
                "SELECT pg_advisory_lock(hashtext($1))",
                _NUMBERING_SYNC_LOCK_KEY,
            )
            try:
                yield
            finally:
                try:
                    await asyncio.wait_for(
                        lock_conn.execute(
                            "SELECT pg_advisory_unlock(hashtext($1))",
                            _NUMBERING_SYNC_LOCK_KEY,
                        ),
                        timeout=3.0,
                    )
                except BaseException:  # noqa: BLE001
                    lock_conn.terminate()

REGISTERED_PROVIDERS: tuple[NumberingProvider, ...] = (
    RunexisProvider(),
    UisProvider(),
    McnProvider(),
    ExolveProvider(),
    SipoutProvider(),
    FinenumbersProvider(),
)


async def _open_provider_session(
    provider: NumberingProvider,
    raw_settings: Mapping[str, str],
    on_progress: ProgressCallback,
    pool: asyncpg.Pool,
) -> tuple[Any, str]:
    sig = inspect.signature(provider.open_session)
    if "pool" in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    ):
        return await provider.open_session(raw_settings, on_progress, pool=pool)  # type: ignore[call-arg]
    return await provider.open_session(raw_settings, on_progress)


def make_provider_sync_action_id(provider_id: str) -> str:
    return f"sync_provider_{provider_id}"


async def notify_numbering_block(
    pool: asyncpg.Pool,
    *,
    block_id: str,
    sync_status: str = "ok",
    row_count_estimate: int | None = None,
    last_error: str | None = None,
) -> int:
    """Bump `core.block_state` for a numbering section and emit PG NOTIFY for live SSE."""
    now = datetime.now(timezone.utc)
    async with pool.acquire() as conn:
        version: int = await conn.fetchval(
            """
            INSERT INTO core.block_state (
                block_id, data_version, sync_status, last_synced_at, last_error, row_count_estimate, updated_at
            )
            VALUES ($1, 1, $2, $3, $4, $5, $3)
            ON CONFLICT (block_id) DO UPDATE SET
                data_version = core.block_state.data_version + 1,
                sync_status = $2,
                last_synced_at = CASE WHEN $2 = 'ok' THEN $3 ELSE core.block_state.last_synced_at END,
                last_error = $4,
                row_count_estimate = COALESCE($5, core.block_state.row_count_estimate),
                updated_at = $3
            RETURNING data_version
            """,
            block_id,
            sync_status,
            now,
            last_error,
            row_count_estimate,
        )
        payload = json.dumps(
            {
                "block_id": block_id,
                "version": version,
                "sync_status": sync_status,
                "last_error": last_error,
                "ts": now.isoformat(),
            }
        )
        await conn.execute("SELECT pg_notify($1, $2)", BLOCK_UPDATED_CHANNEL, payload)
    return version


async def ensure_sync_stages_seeded(
    pool: asyncpg.Pool,
    providers: Sequence[NumberingProvider] = REGISTERED_PROVIDERS,
) -> int:
    """Idempotently seed default `Ожидание` rows in `block_numbering.sync_stages` for every provider."""
    async with pool.acquire() as conn:
        has_table = await conn.fetchval(
            f"SELECT to_regclass('{NUMBERING_SCHEMA}.sync_stages') IS NOT NULL"
        )
        if not has_table:
            return 0
        async with conn.transaction():
            for provider in providers:
                for spec in SYNC_STAGES:
                    await conn.execute(
                        f"""
                        INSERT INTO {NUMBERING_SCHEMA}.sync_stages (
                            stage_id, source, target, stage_order, stage, status, progress, details
                        )
                        VALUES ($1, $2, $3, $4, $5, $6, NULL, 'Готово к запуску')
                        ON CONFLICT (stage_id) DO NOTHING
                        """,
                        make_stage_id(provider.id, spec.key),
                        provider.label,
                        spec.target,
                        spec.order,
                        spec.label,
                        STAGE_STATUS_IDLE,
                    )
        return int(await conn.fetchval(f"SELECT COUNT(*) FROM {NUMBERING_SCHEMA}.sync_stages") or 0)


async def recover_stale_numbering_sync_stages(pool: asyncpg.Pool) -> tuple[int, int]:
    """Reset orphaned `Выполняется` rows in `sync_stages` and `sync_history` to `Ошибка` on startup."""
    now = datetime.now(timezone.utc)
    async with pool.acquire() as conn:
        has_stages = await conn.fetchval(
            f"SELECT to_regclass('{NUMBERING_SCHEMA}.sync_stages') IS NOT NULL"
        )
        has_history = await conn.fetchval(
            f"SELECT to_regclass('{NUMBERING_SCHEMA}.sync_history') IS NOT NULL"
        )
        if not has_stages and not has_history:
            return 0, 0

        stages_recovered = 0
        history_recovered = 0
        async with conn.transaction():
            if has_stages:
                stage_rows = await conn.fetch(
                    f"""
                    UPDATE {NUMBERING_SCHEMA}.sync_stages
                    SET status = $1,
                        progress = 'Ошибка',
                        finished_at = $2,
                        duration_sec = CASE
                            WHEN started_at IS NOT NULL
                            THEN ROUND(GREATEST(0, EXTRACT(EPOCH FROM ($2 - started_at)))::numeric, 2)
                            ELSE duration_sec
                        END,
                        details = $3
                    WHERE status = $4
                    RETURNING stage_id
                    """,
                    STAGE_STATUS_ERROR,
                    now,
                    STALE_SYNC_ERROR,
                    STAGE_STATUS_RUNNING,
                )
                stages_recovered = len(stage_rows)

            if has_history:
                hist_rows = await conn.fetch(
                    f"""
                    UPDATE {NUMBERING_SCHEMA}.sync_history
                    SET status = $1,
                        progress = 'Ошибка',
                        finished_at = $2,
                        duration_sec = CASE
                            WHEN started_at IS NOT NULL
                            THEN ROUND(GREATEST(0, EXTRACT(EPOCH FROM ($2 - started_at)))::numeric, 2)
                            ELSE duration_sec
                        END,
                        details = $3
                    WHERE status = $4
                    RETURNING id
                    """,
                    STAGE_STATUS_ERROR,
                    now,
                    STALE_SYNC_ERROR,
                    STAGE_STATUS_RUNNING,
                )
                history_recovered = len(hist_rows)

    if stages_recovered or history_recovered:
        logger.warning(
            "Recovered stale running numbering sync rows on startup: %d stage(s), %d history row(s)",
            stages_recovered,
            history_recovered,
        )
    return stages_recovered, history_recovered


async def startup_seed_numbering_sync_stages(pool: asyncpg.Pool) -> int | None:
    count = await ensure_sync_stages_seeded(pool)
    await recover_stale_numbering_sync_stages(pool)
    return count


class _StageTracker:
    """Persists live stage progress to `sync_stages` + `sync_history` and notifies SSE clients."""

    def __init__(self, pool: asyncpg.Pool, run_id: str) -> None:
        self.pool = pool
        self.run_id = run_id
        self._stage_starts: dict[str, datetime] = {}
        self._history_ids: dict[str, int] = {}
        self._last_progress_emit: dict[str, float] = {}

    async def start(
        self,
        provider: NumberingProvider,
        stage_key: str,
        *,
        progress: str = "0%",
        details: str | None = None,
        emit_notify: bool = True,
    ) -> None:
        spec = SYNC_STAGE_BY_KEY[stage_key]
        stage_id = make_stage_id(provider.id, stage_key)
        now = datetime.now(timezone.utc)
        self._stage_starts[stage_id] = now
        self._last_progress_emit[stage_id] = time.monotonic()

        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    f"""
                    INSERT INTO {NUMBERING_SCHEMA}.sync_stages (
                        stage_id, source, target, stage_order, stage, status,
                        progress, rows_loaded, started_at, finished_at, duration_sec, details
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, NULL, $8, NULL, NULL, $9)
                    ON CONFLICT (stage_id) DO UPDATE SET
                        source = EXCLUDED.source,
                        target = EXCLUDED.target,
                        stage_order = EXCLUDED.stage_order,
                        stage = EXCLUDED.stage,
                        status = EXCLUDED.status,
                        progress = EXCLUDED.progress,
                        rows_loaded = NULL,
                        started_at = EXCLUDED.started_at,
                        finished_at = NULL,
                        duration_sec = NULL,
                        details = EXCLUDED.details
                    """,
                    stage_id,
                    provider.label,
                    spec.target,
                    spec.order,
                    spec.label,
                    STAGE_STATUS_RUNNING,
                    progress,
                    now,
                    details,
                )
                hist_id: int = await conn.fetchval(
                    f"""
                    INSERT INTO {NUMBERING_SCHEMA}.sync_history (
                        run_id, source, target, stage_order, stage, status,
                        progress, rows_loaded, started_at, finished_at, duration_sec, details
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, NULL, $8, NULL, NULL, $9)
                    RETURNING id
                    """,
                    self.run_id,
                    provider.label,
                    spec.target,
                    spec.order,
                    spec.label,
                    STAGE_STATUS_RUNNING,
                    progress,
                    now,
                    details,
                )
                self._history_ids[stage_id] = hist_id
                await conn.execute(
                    f"""
                    DELETE FROM {NUMBERING_SCHEMA}.sync_history
                    WHERE id IN (
                        SELECT id FROM {NUMBERING_SCHEMA}.sync_history
                        ORDER BY id DESC
                        OFFSET $1
                    )
                    """,
                    _HISTORY_MAX_ROWS,
                )
        if emit_notify:
            await self._emit_sync_board_notify(sync_status="running")

    def make_batch_progress_callback(
        self,
        providers: Sequence[NumberingProvider],
        stage_key: str,
    ) -> ProgressCallback:
        stage_ids = [make_stage_id(p.id, stage_key) for p in providers]
        throttle_key = f"__batch__:{stage_key}"

        async def _cb(progress: str, rows_loaded: int | None, details: str | None) -> None:
            if not stage_ids:
                return
            now_mono = time.monotonic()
            last_mono = self._last_progress_emit.get(throttle_key, 0.0)
            if now_mono - last_mono < _PROGRESS_THROTTLE_SECONDS:
                return
            self._last_progress_emit[throttle_key] = now_mono
            hist_ids = [
                self._history_ids[sid]
                for sid in stage_ids
                if sid in self._history_ids
            ]
            async with self.pool.acquire() as conn:
                await conn.execute(
                    f"""
                    UPDATE {NUMBERING_SCHEMA}.sync_stages
                    SET progress = $2,
                        rows_loaded = COALESCE($3, rows_loaded),
                        details = COALESCE($4, details)
                    WHERE stage_id = ANY($1::text[])
                    """,
                    stage_ids,
                    progress,
                    rows_loaded,
                    details,
                )
                if hist_ids:
                    await conn.execute(
                        f"""
                        UPDATE {NUMBERING_SCHEMA}.sync_history
                        SET progress = $2,
                            rows_loaded = COALESCE($3, rows_loaded),
                            details = COALESCE($4, details)
                        WHERE id = ANY($1::bigint[])
                        """,
                        hist_ids,
                        progress,
                        rows_loaded,
                        details,
                    )
            await self._emit_sync_board_notify(sync_status="running")

        return _cb

    def make_progress_callback(
        self,
        provider: NumberingProvider,
        stage_key: str,
    ) -> ProgressCallback:
        stage_id = make_stage_id(provider.id, stage_key)

        async def _cb(progress: str, rows_loaded: int | None, details: str | None) -> None:
            now_mono = time.monotonic()
            last_mono = self._last_progress_emit.get(stage_id, 0.0)
            if now_mono - last_mono < _PROGRESS_THROTTLE_SECONDS:
                return
            self._last_progress_emit[stage_id] = now_mono
            async with self.pool.acquire() as conn:
                await conn.execute(
                    f"""
                    UPDATE {NUMBERING_SCHEMA}.sync_stages
                    SET progress = $2,
                        rows_loaded = COALESCE($3, rows_loaded),
                        details = COALESCE($4, details)
                    WHERE stage_id = $1
                    """,
                    stage_id,
                    progress,
                    rows_loaded,
                    details,
                )
                hist_id = self._history_ids.get(stage_id)
                if hist_id is not None:
                    await conn.execute(
                        f"""
                        UPDATE {NUMBERING_SCHEMA}.sync_history
                        SET progress = $2,
                            rows_loaded = COALESCE($3, rows_loaded),
                            details = COALESCE($4, details)
                        WHERE id = $1
                        """,
                        hist_id,
                        progress,
                        rows_loaded,
                        details,
                    )
            await self._emit_sync_board_notify(sync_status="running")

        return _cb

    async def finish(
        self,
        provider: NumberingProvider,
        stage_key: str,
        *,
        status: str,
        progress: str | None = None,
        rows_loaded: int | None = None,
        details: str | None = None,
        emit_notify: bool = True,
    ) -> None:
        spec = SYNC_STAGE_BY_KEY[stage_key]
        stage_id = make_stage_id(provider.id, stage_key)
        now = datetime.now(timezone.utc)
        started_at = self._stage_starts.get(stage_id, now)
        dur = Decimal(f"{max(0.0, (now - started_at).total_seconds()):.2f}")

        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    f"""
                    INSERT INTO {NUMBERING_SCHEMA}.sync_stages (
                        stage_id, source, target, stage_order, stage, status,
                        progress, rows_loaded, started_at, finished_at, duration_sec, details
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
                    ON CONFLICT (stage_id) DO UPDATE SET
                        status = EXCLUDED.status,
                        progress = EXCLUDED.progress,
                        rows_loaded = EXCLUDED.rows_loaded,
                        started_at = EXCLUDED.started_at,
                        finished_at = EXCLUDED.finished_at,
                        duration_sec = EXCLUDED.duration_sec,
                        details = EXCLUDED.details
                    """,
                    stage_id,
                    provider.label,
                    spec.target,
                    spec.order,
                    spec.label,
                    status,
                    progress,
                    rows_loaded,
                    started_at,
                    now,
                    dur,
                    details,
                )
                hist_id = self._history_ids.get(stage_id)
                if hist_id is not None:
                    await conn.execute(
                        f"""
                        UPDATE {NUMBERING_SCHEMA}.sync_history
                        SET status = $2,
                            progress = $3,
                            rows_loaded = $4,
                            finished_at = $5,
                            duration_sec = $6,
                            details = $7
                        WHERE id = $1
                        """,
                        hist_id,
                        status,
                        progress,
                        rows_loaded,
                        now,
                        dur,
                        details,
                    )
                else:
                    await conn.execute(
                        f"""
                        INSERT INTO {NUMBERING_SCHEMA}.sync_history (
                            run_id, source, target, stage_order, stage, status,
                            progress, rows_loaded, started_at, finished_at, duration_sec, details
                        )
                        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
                        """,
                        self.run_id,
                        provider.label,
                        spec.target,
                        spec.order,
                        spec.label,
                        status,
                        progress,
                        rows_loaded,
                        started_at,
                        now,
                        dur,
                        details,
                    )
        if emit_notify:
            await self._emit_sync_board_notify(sync_status="running")

    async def reset_stages(
        self,
        providers: Sequence[NumberingProvider],
        stage_keys: Sequence[str],
        *,
        details: str = "В очереди на синхронизацию",
        emit_notify: bool = True,
    ) -> int:
        """Reset monitoring rows in `sync_stages` for the selected providers/stages to `Ожидание`."""
        stage_ids = [
            make_stage_id(provider.id, skey)
            for provider in providers
            for skey in stage_keys
        ]
        if not stage_ids:
            return 0
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                UPDATE {NUMBERING_SCHEMA}.sync_stages
                SET status = $2,
                    progress = NULL,
                    rows_loaded = NULL,
                    started_at = NULL,
                    finished_at = NULL,
                    duration_sec = NULL,
                    details = $3
                WHERE stage_id = ANY($1::text[])
                RETURNING stage_id
                """,
                stage_ids,
                STAGE_STATUS_IDLE,
                details,
            )
        if emit_notify:
            await self._emit_sync_board_notify(sync_status="running")
        return len(rows)

    async def _emit_sync_board_notify(self, *, sync_status: str = "ok") -> None:
        async with self.pool.acquire() as conn:
            stage_count = int(
                await conn.fetchval(f"SELECT COUNT(*) FROM {NUMBERING_SCHEMA}.sync_stages") or 0
            )
        await notify_numbering_block(
            self.pool,
            block_id=NUMBERING_SYNC_BLOCK_ID,
            sync_status=sync_status,
            row_count_estimate=stage_count,
            last_error=None,
        )


def _stage_keys_for_scope(scope: Literal["all", "free", "purchased"]) -> tuple[str, ...]:
    if scope == "free":
        return ("auth", "free_fetch", "free_enrich")
    if scope == "purchased":
        return ("auth", "purchased_fetch", "purchased_enrich")
    return ("auth", "free_fetch", "free_enrich", "purchased_fetch", "purchased_enrich")


async def run_numbering_sync(
    pool: asyncpg.Pool,
    *,
    scope: Literal["all", "free", "purchased"] = "all",
    providers: Sequence[NumberingProvider] = REGISTERED_PROVIDERS,
    provider_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Execute staged numbering synchronization for all (or selected) registered providers."""
    if provider_ids is not None:
        wanted = set(provider_ids)
        target_providers: Sequence[NumberingProvider] = tuple(p for p in providers if p.id in wanted)
        if not target_providers:
            raise ValueError(f"Unknown numbering provider_ids: {sorted(wanted)}")
    else:
        target_providers = providers

    async with numbering_sync_lock(pool):
        await ensure_sync_stages_seeded(pool, providers=providers)
        raw_settings = await get_group_settings_raw(pool, NUMBERING_GROUP_ID)

        run_id = uuid.uuid4().hex[:12]
        tracker = _StageTracker(pool, run_id)
        await tracker.reset_stages(target_providers, _stage_keys_for_scope(scope))

        errors: list[str] = []
        free_errors: list[str] = []
        purchased_errors: list[str] = []
        free_updated = False
        purchased_updated = False
        configured_count = 0
        free_total: int | None = None
        purchased_total: int | None = None
        active_stage: tuple[NumberingProvider, str] | None = None

        try:
            for provider in target_providers:
                ready, skip_reason = provider.is_configured(raw_settings)
                if not ready:
                    for skey in _stage_keys_for_scope(scope):
                        await tracker.finish(
                            provider,
                            skey,
                            status=STAGE_STATUS_SKIPPED,
                            progress="—",
                            rows_loaded=None,
                            details=skip_reason,
                        )
                    continue

                configured_count += 1
                session: Any = None
                try:
                    active_stage = (provider, "auth")
                    await tracker.start(provider, "auth", progress="10%", details="Подключение к API…")
                    session, auth_details = await _open_provider_session(
                        provider,
                        raw_settings,
                        tracker.make_progress_callback(provider, "auth"),
                        pool,
                    )
                    await tracker.finish(
                        provider,
                        "auth",
                        status=STAGE_STATUS_DONE,
                        progress="100%",
                        rows_loaded=None,
                        details=auth_details,
                    )
                    active_stage = None
                except Exception as exc:  # noqa: BLE001
                    err_text = f"{provider.label} (авторизация): {exc}"
                    errors.append(err_text)
                    if scope in ("all", "free"):
                        free_errors.append(err_text)
                    if scope in ("all", "purchased"):
                        purchased_errors.append(err_text)
                    logger.exception("Numbering auth stage failed for provider=%s", provider.id)
                    await tracker.finish(
                        provider,
                        "auth",
                        status=STAGE_STATUS_ERROR,
                        progress="Ошибка",
                        rows_loaded=None,
                        details=str(exc),
                    )
                    active_stage = None
                    for skey in _stage_keys_for_scope(scope):
                        if skey == "auth":
                            continue
                        await tracker.finish(
                            provider,
                            skey,
                            status=STAGE_STATUS_SKIPPED,
                            progress="—",
                            rows_loaded=None,
                            details="Пропущено из-за ошибки на этапе авторизации",
                        )
                    continue

                try:
                    if scope in ("all", "free"):
                        current_free_stage = "free_fetch"
                        try:
                            active_stage = (provider, "free_fetch")
                            await tracker.start(
                                provider,
                                "free_fetch",
                                progress="0%",
                                details="Запрос свободных номеров из API…",
                            )
                            fetch_res = await provider.fetch_free_numbers(
                                session,
                                tracker.make_progress_callback(provider, "free_fetch"),
                            )
                            await tracker.finish(
                                provider,
                                "free_fetch",
                                status=STAGE_STATUS_DONE,
                                progress="100%",
                                rows_loaded=len(fetch_res.items),
                                details=fetch_res.details,
                            )
                            active_stage = None

                            current_free_stage = "free_enrich"
                            active_stage = (provider, "free_enrich")
                            await tracker.start(
                                provider,
                                "free_enrich",
                                progress="0%",
                                details=f"Обогащение {len(fetch_res.items)} свободных номеров…",
                            )
                            stats = await replace_provider_numbers_in_db(
                                pool,
                                table_name="free_numbers",
                                source_label=provider.label,
                                items=fetch_res.items,
                                on_progress=tracker.make_progress_callback(provider, "free_enrich"),
                            )
                            free_total = stats["total"]
                            free_updated = True
                            dropped_no_op = int(stats.get("dropped_no_operator") or 0)
                            dropped_note = (
                                f"удалено без оператора Минцифры: {dropped_no_op}; "
                                if dropped_no_op > 0
                                else ""
                            )
                            await tracker.finish(
                                provider,
                                "free_enrich",
                                status=STAGE_STATUS_DONE,
                                progress="100%",
                                rows_loaded=stats["saved"],
                                details=(
                                    f"Сохранено: {stats['saved']} "
                                    f"({dropped_note}всего в разделе: {stats['total']})"
                                ),
                            )
                            active_stage = None
                        except Exception as exc:  # noqa: BLE001
                            err_text = f"{provider.label} (свободные): {exc}"
                            errors.append(err_text)
                            free_errors.append(err_text)
                            logger.exception("Numbering free stage failed for provider=%s", provider.id)
                            await tracker.finish(
                                provider,
                                current_free_stage,
                                status=STAGE_STATUS_ERROR,
                                progress="Ошибка",
                                rows_loaded=None,
                                details=str(exc),
                            )
                            active_stage = None
                            if current_free_stage == "free_fetch":
                                await tracker.finish(
                                    provider,
                                    "free_enrich",
                                    status=STAGE_STATUS_SKIPPED,
                                    progress="—",
                                    rows_loaded=None,
                                    details="Пропущено из-за ошибки загрузки из API",
                                )

                    if scope in ("all", "purchased"):
                        current_purchased_stage = "purchased_fetch"
                        try:
                            active_stage = (provider, "purchased_fetch")
                            await tracker.start(
                                provider,
                                "purchased_fetch",
                                progress="0%",
                                details="Запрос купленных номеров из API…",
                            )
                            fetch_res = await provider.fetch_purchased_numbers(
                                session,
                                tracker.make_progress_callback(provider, "purchased_fetch"),
                            )
                            await tracker.finish(
                                provider,
                                "purchased_fetch",
                                status=STAGE_STATUS_DONE,
                                progress="100%",
                                rows_loaded=len(fetch_res.items),
                                details=fetch_res.details,
                            )
                            active_stage = None

                            current_purchased_stage = "purchased_enrich"
                            active_stage = (provider, "purchased_enrich")
                            await tracker.start(
                                provider,
                                "purchased_enrich",
                                progress="0%",
                                details=f"Обогащение {len(fetch_res.items)} купленных номеров…",
                            )
                            stats = await replace_provider_numbers_in_db(
                                pool,
                                table_name="purchased_numbers",
                                source_label=provider.label,
                                items=fetch_res.items,
                                on_progress=tracker.make_progress_callback(provider, "purchased_enrich"),
                            )
                            purchased_total = stats["total"]
                            purchased_updated = True
                            await tracker.finish(
                                provider,
                                "purchased_enrich",
                                status=STAGE_STATUS_DONE,
                                progress="100%",
                                rows_loaded=stats["saved"],
                                details=f"Сохранено: {stats['saved']} (всего в разделе: {stats['total']})",
                            )
                            active_stage = None
                        except Exception as exc:  # noqa: BLE001
                            err_text = f"{provider.label} (купленные): {exc}"
                            errors.append(err_text)
                            purchased_errors.append(err_text)
                            logger.exception("Numbering purchased stage failed for provider=%s", provider.id)
                            await tracker.finish(
                                provider,
                                current_purchased_stage,
                                status=STAGE_STATUS_ERROR,
                                progress="Ошибка",
                                rows_loaded=None,
                                details=str(exc),
                            )
                            active_stage = None
                            if current_purchased_stage == "purchased_fetch":
                                await tracker.finish(
                                    provider,
                                    "purchased_enrich",
                                    status=STAGE_STATUS_SKIPPED,
                                    progress="—",
                                    rows_loaded=None,
                                    details="Пропущено из-за ошибки загрузки из API",
                                )
                finally:
                    if session is not None:
                        await provider.close_session(session)
        except asyncio.CancelledError:
            if active_stage is not None:
                act_provider, act_stage_key = active_stage
                logger.warning(
                    "Numbering sync cancelled during provider=%s stage=%s",
                    act_provider.id,
                    act_stage_key,
                )
                with suppress(BaseException):
                    await asyncio.wait_for(
                        tracker.finish(
                            act_provider,
                            act_stage_key,
                            status=STAGE_STATUS_ERROR,
                            progress="Ошибка",
                            rows_loaded=None,
                            details=CANCELLED_SYNC_ERROR,
                        ),
                        timeout=3.0,
                    )
            with suppress(BaseException):
                await asyncio.wait_for(
                    notify_numbering_block(
                        pool,
                        block_id=NUMBERING_SYNC_BLOCK_ID,
                        sync_status="error",
                        last_error=CANCELLED_SYNC_ERROR,
                    ),
                    timeout=3.0,
                )
            raise

        async with pool.acquire() as conn:
            stage_count = int(
                await conn.fetchval(f"SELECT COUNT(*) FROM {NUMBERING_SCHEMA}.sync_stages") or 0
            )
            if free_total is None:
                free_total = int(
                    await conn.fetchval(f"SELECT COUNT(*) FROM {NUMBERING_SCHEMA}.free_numbers") or 0
                )
            if purchased_total is None:
                purchased_total = int(
                    await conn.fetchval(f"SELECT COUNT(*) FROM {NUMBERING_SCHEMA}.purchased_numbers") or 0
                )

        if free_updated:
            free_err = "; ".join(free_errors) if free_errors else None
            await notify_numbering_block(
                pool,
                block_id=NUMBERING_FREE_BLOCK_ID,
                sync_status="error" if free_err else "ok",
                row_count_estimate=free_total,
                last_error=free_err,
            )
        if purchased_updated:
            purchased_err = "; ".join(purchased_errors) if purchased_errors else None
            await notify_numbering_block(
                pool,
                block_id=NUMBERING_PURCHASED_BLOCK_ID,
                sync_status="error" if purchased_err else "ok",
                row_count_estimate=purchased_total,
                last_error=purchased_err,
            )
            try:
                from blocks.management.rtu_descriptions_service import (
                    rebuild_rtu_descriptions_and_notify,
                )

                await rebuild_rtu_descriptions_and_notify(pool)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "Downstream rebuild of block_management.rtu_descriptions failed after purchased sync",
                    exc_info=True,
                )

        final_err = "; ".join(errors) if errors else None
        await notify_numbering_block(
            pool,
            block_id=NUMBERING_SYNC_BLOCK_ID,
            sync_status="error" if final_err else "ok",
            row_count_estimate=stage_count,
            last_error=final_err,
        )

        return {
            "run_id": run_id,
            "scope": scope,
            "configured_providers": configured_count,
            "free_updated": free_updated,
            "purchased_updated": purchased_updated,
            "free_total": free_total,
            "purchased_total": purchased_total,
            "errors": errors,
        }


async def collect_numbering_free(ctx: CollectorContext) -> int:
    result = await run_numbering_sync(ctx.pool, scope="free")
    if result["errors"]:
        raise RuntimeError("; ".join(result["errors"]))
    if not result["free_updated"]:
        ctx.data_changed = False
    return int(result["free_total"] or 0)


async def collect_numbering_purchased(ctx: CollectorContext) -> int:
    result = await run_numbering_sync(ctx.pool, scope="purchased")
    if result["errors"]:
        raise RuntimeError("; ".join(result["errors"]))
    if not result["purchased_updated"]:
        ctx.data_changed = False
    return int(result["purchased_total"] or 0)


async def handle_sync_all_action(
    _payload: dict[str, Any],
    ctx: CollectorContext,
) -> dict[str, Any]:
    result = await run_numbering_sync(ctx.pool, scope="all")
    if result["errors"]:
        raise RuntimeError("; ".join(result["errors"]))
    return result


async def handle_sync_free_action(
    _payload: dict[str, Any],
    ctx: CollectorContext,
) -> dict[str, Any]:
    result = await run_numbering_sync(ctx.pool, scope="free")
    if result["errors"]:
        raise RuntimeError("; ".join(result["errors"]))
    return result


async def handle_sync_purchased_action(
    _payload: dict[str, Any],
    ctx: CollectorContext,
) -> dict[str, Any]:
    result = await run_numbering_sync(ctx.pool, scope="purchased")
    if result["errors"]:
        raise RuntimeError("; ".join(result["errors"]))
    return result


def make_sync_provider_action_handler(
    provider_id: str,
    *,
    scope: Literal["all", "free", "purchased"] = "all",
) -> ActionHandler:
    """Create a worker action handler that syncs a single numbering provider."""

    async def _handler(
        _payload: dict[str, Any],
        ctx: CollectorContext,
    ) -> dict[str, Any]:
        result = await run_numbering_sync(
            ctx.pool,
            scope=scope,
            provider_ids=(provider_id,),
        )
        if result["errors"]:
            raise RuntimeError("; ".join(result["errors"]))

        # Ensure the invoked section's sync_status transitions out of 'running' even if the provider was skipped.
        if scope == "free" and not result["free_updated"]:
            await notify_numbering_block(
                ctx.pool,
                block_id=NUMBERING_FREE_BLOCK_ID,
                sync_status="ok",
                row_count_estimate=result["free_total"],
                last_error=None,
            )
        elif scope == "purchased" and not result["purchased_updated"]:
            await notify_numbering_block(
                ctx.pool,
                block_id=NUMBERING_PURCHASED_BLOCK_ID,
                sync_status="ok",
                row_count_estimate=result["purchased_total"],
                last_error=None,
            )
        return result

    return _handler


async def reenrich_all_numbering_tables(
    pool: asyncpg.Pool,
    providers: Sequence[NumberingProvider] = REGISTERED_PROVIDERS,
) -> dict[str, int]:
    """Re-enrich both `free_numbers` and `purchased_numbers` from local Tariffs/Masks/Mintsifry."""
    async with numbering_sync_lock(pool):
        await ensure_sync_stages_seeded(pool, providers=providers)
        run_id = uuid.uuid4().hex[:12]
        tracker = _StageTracker(pool, run_id)
        active_batch_stage: str | None = None

        try:
            if providers:
                await tracker.reset_stages(
                    providers,
                    ("purchased_enrich",),
                    details="В очереди на пересчёт",
                    emit_notify=False,
                )
                active_batch_stage = "free_enrich"
                for provider in providers:
                    await tracker.start(
                        provider,
                        "free_enrich",
                        progress="0%",
                        details="Пересчёт разбора свободных номеров из локальных справочников…",
                        emit_notify=False,
                    )
                await tracker._emit_sync_board_notify(sync_status="running")

            free_stats = await reenrich_numbering_table(
                pool,
                table_name="free_numbers",
                on_progress=(
                    tracker.make_batch_progress_callback(providers, "free_enrich")
                    if providers
                    else None
                ),
            )

            if providers:
                async with pool.acquire() as conn:
                    free_by_src = {
                        str(r["source"]): int(r["cnt"])
                        for r in await conn.fetch(
                            f"SELECT source, COUNT(*) AS cnt FROM {NUMBERING_SCHEMA}.free_numbers GROUP BY source"
                        )
                    }
                dropped_by_source = free_stats.get("dropped_by_source") or {}
                for provider in providers:
                    p_free = free_by_src.get(provider.label, 0)
                    p_dropped = int(dropped_by_source.get(provider.label, 0))
                    dropped_note = (
                        f"удалено без оператора Минцифры: {p_dropped}; "
                        if p_dropped > 0
                        else ""
                    )
                    await tracker.finish(
                        provider,
                        "free_enrich",
                        status=STAGE_STATUS_DONE,
                        progress="100%",
                        rows_loaded=p_free,
                        details=(
                            f"Пересчитано из локальных справочников: {p_free} строк "
                            f"({dropped_note}всего в разделе: {free_stats['total']})"
                        ),
                        emit_notify=False,
                    )
                active_batch_stage = "purchased_enrich"
                for provider in providers:
                    await tracker.start(
                        provider,
                        "purchased_enrich",
                        progress="0%",
                        details="Пересчёт разбора купленных номеров из локальных справочников…",
                        emit_notify=False,
                    )
                await tracker._emit_sync_board_notify(sync_status="running")

            purchased_stats = await reenrich_numbering_table(
                pool,
                table_name="purchased_numbers",
                on_progress=(
                    tracker.make_batch_progress_callback(providers, "purchased_enrich")
                    if providers
                    else None
                ),
            )

            if providers:
                async with pool.acquire() as conn:
                    purchased_by_src = {
                        str(r["source"]): int(r["cnt"])
                        for r in await conn.fetch(
                            f"SELECT source, COUNT(*) AS cnt FROM {NUMBERING_SCHEMA}.purchased_numbers GROUP BY source"
                        )
                    }
                for provider in providers:
                    p_purch = purchased_by_src.get(provider.label, 0)
                    await tracker.finish(
                        provider,
                        "purchased_enrich",
                        status=STAGE_STATUS_DONE,
                        progress="100%",
                        rows_loaded=p_purch,
                        details=(
                            f"Пересчитано из локальных справочников: {p_purch} строк "
                            f"(всего в разделе: {purchased_stats['total']})"
                        ),
                        emit_notify=False,
                    )
                active_batch_stage = None
        except asyncio.CancelledError:
            if active_batch_stage is not None and providers:
                with suppress(BaseException):
                    for provider in providers:
                        await asyncio.wait_for(
                            tracker.finish(
                                provider,
                                active_batch_stage,
                                status=STAGE_STATUS_ERROR,
                                progress="Ошибка",
                                rows_loaded=None,
                                details=CANCELLED_SYNC_ERROR,
                                emit_notify=False,
                            ),
                            timeout=3.0,
                        )
            with suppress(BaseException):
                await asyncio.wait_for(
                    notify_numbering_block(
                        pool,
                        block_id=NUMBERING_SYNC_BLOCK_ID,
                        sync_status="error",
                        last_error=CANCELLED_SYNC_ERROR,
                    ),
                    timeout=3.0,
                )
            raise
        except Exception as exc:
            if active_batch_stage is not None and providers:
                with suppress(Exception):
                    for provider in providers:
                        await tracker.finish(
                            provider,
                            active_batch_stage,
                            status=STAGE_STATUS_ERROR,
                            progress="Ошибка",
                            rows_loaded=None,
                            details=str(exc),
                            emit_notify=False,
                        )
            with suppress(Exception):
                await notify_numbering_block(
                    pool,
                    block_id=NUMBERING_SYNC_BLOCK_ID,
                    sync_status="error",
                    last_error=str(exc),
                )
            raise

        await notify_numbering_block(
            pool,
            block_id=NUMBERING_FREE_BLOCK_ID,
            sync_status="ok",
            row_count_estimate=free_stats["total"],
            last_error=None,
        )
        await notify_numbering_block(
            pool,
            block_id=NUMBERING_PURCHASED_BLOCK_ID,
            sync_status="ok",
            row_count_estimate=purchased_stats["total"],
            last_error=None,
        )
        async with pool.acquire() as conn:
            stage_count = int(
                await conn.fetchval(f"SELECT COUNT(*) FROM {NUMBERING_SCHEMA}.sync_stages") or 0
            )
        await notify_numbering_block(
            pool,
            block_id=NUMBERING_SYNC_BLOCK_ID,
            sync_status="ok",
            row_count_estimate=stage_count,
            last_error=None,
        )
        return {
            "free_total": free_stats["total"],
            "purchased_total": purchased_stats["total"],
        }


async def refresh_purchased_clients_and_notify(pool: asyncpg.Pool) -> dict[str, int]:
    """Refresh `purchased_numbers.client` from RTU equipment and broadcast SSE if any row changed."""
    stats = await refresh_purchased_clients_from_rtu(pool)
    if stats["updated"] > 0:
        await notify_numbering_block(
            pool,
            block_id=NUMBERING_PURCHASED_BLOCK_ID,
            sync_status="ok",
            row_count_estimate=stats["total"],
            last_error=None,
        )
    return stats


async def startup_refresh_purchased_clients(pool: asyncpg.Pool) -> int | None:
    stats = await refresh_purchased_clients_and_notify(pool)
    return stats["total"] if stats["updated"] > 0 else None


def _is_provider_enabled(
    provider: NumberingProvider,
    raw_settings: Mapping[str, str],
) -> bool:
    raw = raw_settings.get(f"{provider.id}_enabled")
    if raw is None or raw.strip() == "":
        return True
    return raw.strip().lower() in ("1", "true", "yes", "on")


async def clear_disabled_providers(
    pool: asyncpg.Pool,
    *,
    providers: Sequence[NumberingProvider] = REGISTERED_PROVIDERS,
) -> dict[str, Any]:
    """Delete stored free/purchased numbers for providers currently disabled in group settings."""
    async with numbering_sync_lock(pool):
        await ensure_sync_stages_seeded(pool, providers=providers)
        raw_settings = await get_group_settings_raw(pool, NUMBERING_GROUP_ID)
        disabled_providers = [p for p in providers if not _is_provider_enabled(p, raw_settings)]
        labels = [p.label for p in disabled_providers]

        free_stats = await delete_provider_numbers_in_db(
            pool,
            table_name="free_numbers",
            source_labels=labels,
        )
        purchased_stats = await delete_provider_numbers_in_db(
            pool,
            table_name="purchased_numbers",
            source_labels=labels,
        )

        if disabled_providers:
            run_id = uuid.uuid4().hex[:12]
            tracker = _StageTracker(pool, run_id)
            free_deleted_by_source = free_stats.get("deleted_by_source") or {}
            purchased_deleted_by_source = purchased_stats.get("deleted_by_source") or {}
            for provider in disabled_providers:
                f_del = int(free_deleted_by_source.get(provider.label, 0))
                p_del = int(purchased_deleted_by_source.get(provider.label, 0))
                await tracker.finish(
                    provider,
                    "free_enrich",
                    status=STAGE_STATUS_SKIPPED,
                    progress="—",
                    rows_loaded=0,
                    details=(
                        f"Данные отключённого источника очищены "
                        f"(удалено: {f_del}, всего в разделе: {free_stats['total']})"
                    ),
                    emit_notify=False,
                )
                await tracker.finish(
                    provider,
                    "purchased_enrich",
                    status=STAGE_STATUS_SKIPPED,
                    progress="—",
                    rows_loaded=0,
                    details=(
                        f"Данные отключённого источника очищены "
                        f"(удалено: {p_del}, всего в разделе: {purchased_stats['total']})"
                    ),
                    emit_notify=False,
                )

        if free_stats["deleted"] > 0:
            await notify_numbering_block(
                pool,
                block_id=NUMBERING_FREE_BLOCK_ID,
                sync_status="ok",
                row_count_estimate=free_stats["total"],
                last_error=None,
            )
        if purchased_stats["deleted"] > 0:
            await notify_numbering_block(
                pool,
                block_id=NUMBERING_PURCHASED_BLOCK_ID,
                sync_status="ok",
                row_count_estimate=purchased_stats["total"],
                last_error=None,
            )
            try:
                from blocks.management.rtu_descriptions_service import (
                    rebuild_rtu_descriptions_and_notify,
                )

                await rebuild_rtu_descriptions_and_notify(pool)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "Downstream rebuild of block_management.rtu_descriptions failed after clearing disabled providers",
                    exc_info=True,
                )
        async with pool.acquire() as conn:
            stage_count = int(
                await conn.fetchval(f"SELECT COUNT(*) FROM {NUMBERING_SCHEMA}.sync_stages") or 0
            )
        await notify_numbering_block(
            pool,
            block_id=NUMBERING_SYNC_BLOCK_ID,
            sync_status="ok",
            row_count_estimate=stage_count,
            last_error=None,
        )
        return {
            "disabled_providers": [p.id for p in disabled_providers],
            "free_deleted": free_stats["deleted"],
            "purchased_deleted": purchased_stats["deleted"],
            "free_total": free_stats["total"],
            "purchased_total": purchased_stats["total"],
        }


async def handle_clear_disabled_providers_action(
    _payload: dict[str, Any],
    ctx: CollectorContext,
) -> dict[str, Any]:
    return await clear_disabled_providers(ctx.pool)


async def handle_recalculate_enrichment_action(
    _payload: dict[str, Any],
    ctx: CollectorContext,
) -> dict[str, Any]:
    return await reenrich_all_numbering_tables(ctx.pool)


async def enqueue_numbering_reenrich_if_nonempty(pool: asyncpg.Pool) -> int | None:
    """Enqueue a deduplicated worker `recalculate` command on `numbering_sync` if any numbering rows exist."""
    try:
        async with pool.acquire() as conn:
            has_free = await conn.fetchval(
                f"SELECT to_regclass('{NUMBERING_SCHEMA}.free_numbers') IS NOT NULL"
            )
            has_purchased = await conn.fetchval(
                f"SELECT to_regclass('{NUMBERING_SCHEMA}.purchased_numbers') IS NOT NULL"
            )
            has_commands = await conn.fetchval(
                "SELECT to_regclass('core.sync_commands') IS NOT NULL"
            )
            if not (has_free and has_purchased and has_commands):
                return None

            has_any = await conn.fetchval(
                f"""
                SELECT EXISTS(SELECT 1 FROM {NUMBERING_SCHEMA}.free_numbers LIMIT 1)
                    OR EXISTS(SELECT 1 FROM {NUMBERING_SCHEMA}.purchased_numbers LIMIT 1)
                """
            )
            if not has_any:
                return None

            existing = await conn.fetchval(
                """
                SELECT id FROM core.sync_commands
                WHERE block_id = $1
                  AND action_id = 'recalculate'
                  AND status IN ('pending', 'running')
                ORDER BY id ASC
                LIMIT 1
                """,
                NUMBERING_SYNC_BLOCK_ID,
            )
            if existing is not None:
                return int(existing)

            cmd_id: int = await conn.fetchval(
                """
                INSERT INTO core.sync_commands (block_id, action_id, payload, status)
                VALUES ($1, 'recalculate', '{}'::jsonb, 'pending')
                RETURNING id
                """,
                NUMBERING_SYNC_BLOCK_ID,
            )
            await conn.execute(
                "SELECT pg_notify($1, $2)",
                WORKER_COMMAND_CHANNEL,
                json.dumps(
                    {
                        "id": cmd_id,
                        "block_id": NUMBERING_SYNC_BLOCK_ID,
                        "action_id": "recalculate",
                    }
                ),
            )
            return cmd_id
    except Exception:  # noqa: BLE001
        logger.warning("Failed to enqueue numbering re-enrichment command", exc_info=True)
        return None


async def enqueue_finenumbers_sync_if_configured(pool: asyncpg.Pool) -> int | None:
    """Enqueue a deduplicated worker `sync_provider_finenumbers` command when Finenumbers is enabled & configured."""
    try:
        async with pool.acquire() as conn:
            has_commands = await conn.fetchval(
                "SELECT to_regclass('core.sync_commands') IS NOT NULL"
            )
            has_settings = await conn.fetchval(
                "SELECT to_regclass('core.block_group_settings') IS NOT NULL"
            )
            if not (has_commands and has_settings):
                return None

        raw_settings = await get_group_settings_raw(pool, NUMBERING_GROUP_ID)
        provider = FinenumbersProvider()
        ready, _reason = provider.is_configured(raw_settings)
        if not ready:
            return None

        action_id = make_provider_sync_action_id(provider.id)
        async with pool.acquire() as conn:
            existing = await conn.fetchval(
                """
                SELECT id FROM core.sync_commands
                WHERE block_id = $1
                  AND action_id IN ($2, 'sync_all')
                  AND status IN ('pending', 'running')
                ORDER BY id ASC
                LIMIT 1
                """,
                NUMBERING_SYNC_BLOCK_ID,
                action_id,
            )
            if existing is not None:
                return int(existing)

            cmd_id: int = await conn.fetchval(
                """
                INSERT INTO core.sync_commands (block_id, action_id, payload, status)
                VALUES ($1, $2, '{}'::jsonb, 'pending')
                RETURNING id
                """,
                NUMBERING_SYNC_BLOCK_ID,
                action_id,
            )
            await conn.execute(
                "SELECT pg_notify($1, $2)",
                WORKER_COMMAND_CHANNEL,
                json.dumps(
                    {
                        "id": cmd_id,
                        "block_id": NUMBERING_SYNC_BLOCK_ID,
                        "action_id": action_id,
                    }
                ),
            )
            return cmd_id
    except Exception:  # noqa: BLE001
        logger.warning("Failed to enqueue Finenumbers numbering sync command", exc_info=True)
        return None
