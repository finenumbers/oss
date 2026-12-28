from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI

from app.api.auth import router as auth_router
from app.api.blocks import router as blocks_router
from app.api.health import router as health_router
from app.api.management import router as management_router
from app.api.query import router as query_router
from app.api.settings import router as settings_router
from app.api.smg_parking import router as smg_parking_router
from app.api.smg_syslog import router as smg_syslog_router
from app.api.stream import router as stream_router
from app.auth import (
    LoginRateLimiter,
    SameOriginProtectionMiddleware,
    SessionCookieRefreshMiddleware,
)
from app.config import settings
from app.core.migrations import sync_registered_blocks_db
from app.core.registry import BlockRegistry
from app.core.secrets_crypto import migrate_plaintext_secrets_in_db
from app.db import Database
from app.events import BlockEventHub
from app.live_poller import LiveBlockPoller


def configure_logging() -> None:
    logging.basicConfig(
        level=getattr(logging, settings.oss_log_level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def create_app(*, discover_blocks: bool = True, run_startup_hooks: bool = False) -> FastAPI:
    configure_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        db = Database(settings.database_url, command_timeout=settings.oss_db_command_timeout)
        await db.connect()

        reg = BlockRegistry()
        if discover_blocks:
            reg.discover("blocks")

        await sync_registered_blocks_db(
            db.require_pool(),
            reg.list_blocks(),
            run_startup_hooks=run_startup_hooks,
        )
        await migrate_plaintext_secrets_in_db(db.require_pool())

        hub = BlockEventHub(settings.database_url)
        await hub.start()

        live_poller = LiveBlockPoller(db, reg)

        app.state.db = db
        app.state.registry = reg
        app.state.event_hub = hub
        app.state.live_poller = live_poller
        app.state.login_rate_limiter = LoginRateLimiter()
        app.state.password_change_rate_limiter = LoginRateLimiter()
        try:
            yield
        finally:
            await live_poller.stop()
            await hub.stop()
            await db.close()

    app = FastAPI(
        title="Finenumbers OSS Platform",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.add_middleware(SessionCookieRefreshMiddleware)
    app.add_middleware(SameOriginProtectionMiddleware)
    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(blocks_router)
    app.include_router(management_router)
    app.include_router(smg_parking_router)
    app.include_router(smg_syslog_router)
    app.include_router(settings_router)
    app.include_router(query_router)
    app.include_router(stream_router)
    return app


app = create_app()
