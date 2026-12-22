from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import AsyncIterator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.auth import Actor, get_current_actor
from app.core.block_contract import ActionSpec, BlockDefinition, ColumnSpec
from app.main import create_app


def bypass_auth_for_test(app) -> None:
    """Override auth dependency in non-auth block tests without touching core.auth_users."""
    app.dependency_overrides[get_current_actor] = lambda: Actor(subject="pytest", roles=("admin",))

TEST_BLOCK_ID = "test_telecom_routes"
TEST_SCHEMA = "block_test_telecom_routes"


def build_test_block() -> BlockDefinition:
    return BlockDefinition(
        id=TEST_BLOCK_ID,
        title="Test Routes",
        table_name="routes",
        schema_name=TEST_SCHEMA,
        pk_column="id",
        default_sort_column="id",
        default_sort_dir="asc",
        page_size=100,
        columns=(
            ColumnSpec(key="id", label="ID", type="integer", width=70),
            ColumnSpec(key="prefix", label="Prefix", type="text", width=110),
            ColumnSpec(key="operator", label="Operator", type="enum", width=120),
            ColumnSpec(key="region", label="Region", type="enum", width=120),
            ColumnSpec(key="status", label="Status", type="enum", width=90),
            ColumnSpec(key="asr", label="ASR %", type="number", width=80),
            ColumnSpec(key="active_date", label="Date", type="date", width=100),
            ColumnSpec(key="updated_at", label="Updated", type="datetime", width=150),
            ColumnSpec(key="note", label="Note", type="text", searchable=True, facetable=False),
        ),
        actions=(ActionSpec(id="ping", label="Ping"),),
        action_handlers={"ping": _ping_action},
    )


async def _ping_action(payload: dict, _ctx) -> dict:
    return {"pong": True, "echo": payload}


@pytest_asyncio.fixture
async def oss_client() -> AsyncIterator[tuple[AsyncClient, object]]:
    app = create_app(discover_blocks=False)
    bypass_auth_for_test(app)
    async with app.router.lifespan_context(app):
        block = build_test_block()
        pool = app.state.db.require_pool()

        async with pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{TEST_SCHEMA}" CASCADE')
            await conn.execute(f'CREATE SCHEMA "{TEST_SCHEMA}"')
            await conn.execute(
                f"""
                CREATE TABLE "{TEST_SCHEMA}".routes (
                    id INTEGER PRIMARY KEY,
                    prefix TEXT NOT NULL,
                    operator TEXT,
                    region TEXT NOT NULL,
                    status TEXT NOT NULL,
                    asr NUMERIC(5,2) NOT NULL,
                    active_date DATE NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL,
                    note TEXT
                );
                CREATE INDEX idx_routes_prefix_trgm ON "{TEST_SCHEMA}".routes USING gin (prefix gin_trgm_ops);
                """
            )

            operators = ["MTS", "Beeline", "MegaFon", "Tele2"]
            regions = ["Moscow", "SPb", "Novosibirsk"]
            statuses = ["active", "degraded", "down"]
            base_dt = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
            base_d = date(2026, 1, 1)

            rows = []
            for i in range(1, 256):  # 255 rows -> 3 infinite scroll chunks (100, 100, 55)
                if i % 25 == 0:
                    op = None  # include NULL operator rows for facet/NULL tests
                elif i % 3 == 0:
                    op = "MTS" if i % 2 == 0 else "Beeline"
                else:
                    op = operators[i % len(operators)]

                # Deliberately tie Tele2 strictly to Novosibirsk so mutual faceting is sharply testable
                if op == "Tele2":
                    reg = "Novosibirsk"
                else:
                    reg = regions[(i // 2) % 2]  # Moscow and SPb both get odd & even i

                st = statuses[i % len(statuses)]
                asr = round(30.0 + (i % 70), 2)
                prefix = f"7495{i:04d}" if reg == "Moscow" else (f"7812{i:04d}" if reg == "SPb" else f"7383{i:04d}")
                note = "special_100%_check" if i == 42 else f"trunk-{i}"
                rows.append(
                    (
                        i,
                        prefix,
                        op,
                        reg,
                        st,
                        asr,
                        base_d + timedelta(days=i % 30),
                        base_dt + timedelta(minutes=i),
                        note,
                    )
                )

            await conn.executemany(
                f"""
                INSERT INTO "{TEST_SCHEMA}".routes
                    (id, prefix, operator, region, status, asr, active_date, updated_at, note)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                """,
                rows,
            )
            await conn.execute(
                "INSERT INTO core.block_state (block_id, data_version, sync_status) VALUES ($1, 1, 'ok') "
                "ON CONFLICT (block_id) DO UPDATE SET data_version = 1, sync_status = 'ok'",
                TEST_BLOCK_ID,
            )

        app.state.registry.register(block)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            try:
                yield client, app
            finally:
                app.state.registry.unregister(TEST_BLOCK_ID)
                async with pool.acquire() as conn:
                    await conn.execute(f'DROP SCHEMA IF EXISTS "{TEST_SCHEMA}" CASCADE')
                    await conn.execute("DELETE FROM core.block_state WHERE block_id = $1", TEST_BLOCK_ID)
