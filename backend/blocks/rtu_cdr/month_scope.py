from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

import asyncpg

from app.core.block_contract import (
    AddParamFn,
    BlockDefinition,
    ExtraWhereBuilder,
    ScopedTotalCountLoader,
    ToolbarControlSpec,
    ToolbarOptionsLoader,
    quote_ident,
)
from app.core.query_engine import QueryValidationError

MONTH_CONTROL_ID = "month"

VIEW_KEY_RAW = "raw"
VIEW_KEY_FILES = "files"
VIEW_KEY_DETAILS = "details"
VIEW_KEY_MARKING = "marking"

_MONTH_KEY_RE = re.compile(r"^(\d{4})-(\d{2})$")

_RU_MONTH_NAMES: tuple[str, ...] = (
    "",
    "Январь",
    "Февраль",
    "Март",
    "Апрель",
    "Май",
    "Июнь",
    "Июль",
    "Август",
    "Сентябрь",
    "Октябрь",
    "Ноябрь",
    "Декабрь",
)

RTU_CDR_MONTH_CONTROL = ToolbarControlSpec(
    id=MONTH_CONTROL_ID,
    kind="month_select",
    label="Месяц",
    is_scope=True,
)


def current_utc_month_key() -> str:
    """Return the current UTC month key as `YYYY-MM`."""
    return datetime.now(timezone.utc).strftime("%Y-%m")


def parse_month_key(raw: Any) -> tuple[int, int, str]:
    """Validate and resolve a `YYYY-MM` month key, defaulting to the current UTC month."""
    if raw is None or str(raw).strip() == "":
        now = datetime.now(timezone.utc)
        return now.year, now.month, f"{now.year:04d}-{now.month:02d}"

    text = str(raw).strip()
    match = _MONTH_KEY_RE.match(text)
    if match is None:
        raise QueryValidationError(
            f"Некорректный формат месяца {raw!r} (ожидается YYYY-MM, например 2026-12)."
        )
    year = int(match.group(1))
    month = int(match.group(2))
    if year < 2000 or year > 2100 or month < 1 or month > 12:
        raise QueryValidationError(
            f"Некорректный месяц {raw!r} (год 2000–2100, месяц 01–12)."
        )
    return year, month, f"{year:04d}-{month:02d}"


def month_bounds_naive_utc(year: int, month: int) -> tuple[datetime, datetime]:
    """Return half-open naive UTC bounds `[month_start, next_month_start)`."""
    start = datetime(year, month, 1, 0, 0, 0)
    end = datetime(year + 1, 1, 1, 0, 0, 0) if month == 12 else datetime(year, month + 1, 1, 0, 0, 0)
    return start, end


def month_bounds_aware_utc(year: int, month: int) -> tuple[datetime, datetime]:
    """Return half-open tz-aware UTC bounds `[month_start, next_month_start)`."""
    start = datetime(year, month, 1, 0, 0, 0, tzinfo=timezone.utc)
    end = (
        datetime(year + 1, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        if month == 12
        else datetime(year, month + 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    )
    return start, end


def format_ru_month_label(month_key: str, count: int) -> str:
    """Format a month option label like `'Декабрь 2026 года (162 972)'`."""
    year, month, _ = parse_month_key(month_key)
    count_str = f"{max(0, int(count)):,}".replace(",", " ")
    return f"{_RU_MONTH_NAMES[month]} {year} года ({count_str})"


def make_naive_utc_month_scope_builder(column_name: str = "cdr_date") -> ExtraWhereBuilder:
    """Build a partition-pruning UTC month predicate for `TIMESTAMP WITHOUT TIME ZONE` columns."""
    col_ident = quote_ident(column_name)

    def _build(custom_filters: dict[str, Any], add_param: AddParamFn) -> list[str]:
        year, month, _key = parse_month_key(custom_filters.get(MONTH_CONTROL_ID))
        start, end = month_bounds_naive_utc(year, month)
        p_start = add_param(start)
        p_end = add_param(end)
        return [f"{col_ident} >= {p_start}", f"{col_ident} < {p_end}"]

    return _build


def make_aware_utc_month_scope_builder(column_name: str = "received_at") -> ExtraWhereBuilder:
    """Build an index-friendly UTC month predicate for `TIMESTAMPTZ` columns."""
    col_ident = quote_ident(column_name)

    def _build(custom_filters: dict[str, Any], add_param: AddParamFn) -> list[str]:
        year, month, _key = parse_month_key(custom_filters.get(MONTH_CONTROL_ID))
        start, end = month_bounds_aware_utc(year, month)
        p_start = add_param(start)
        p_end = add_param(end)
        return [f"{col_ident} >= {p_start}", f"{col_ident} < {p_end}"]

    return _build


async def increment_monthly_stats(
    conn: asyncpg.Connection,
    *,
    view_key: str,
    deltas: Mapping[tuple[int, int] | str, int],
) -> None:
    """Atomically apply incremental monthly count deltas without scanning partitions or holding advisory locks."""
    if view_key not in (VIEW_KEY_RAW, VIEW_KEY_DETAILS, VIEW_KEY_FILES, VIEW_KEY_MARKING):
        raise ValueError(f"Unknown monthly_stats view_key: {view_key!r}")

    aggregated: dict[str, int] = {}
    for raw_key, raw_delta in deltas.items():
        delta = int(raw_delta)
        if delta == 0:
            continue
        if isinstance(raw_key, tuple):
            y, m = int(raw_key[0]), int(raw_key[1])
            if not (2000 <= y <= 2100 and 1 <= m <= 12):
                continue
            month_key = f"{y:04d}-{m:02d}"
        else:
            try:
                _, _, month_key = parse_month_key(raw_key)
            except QueryValidationError:
                continue
        aggregated[month_key] = aggregated.get(month_key, 0) + delta

    for month_key in sorted(aggregated.keys()):
        delta = aggregated[month_key]
        if delta > 0:
            await conn.execute(
                """
                INSERT INTO block_rtu_cdr.monthly_stats (view_key, month_key, row_count, updated_at)
                VALUES ($1, $2, $3, NOW())
                ON CONFLICT (view_key, month_key) DO UPDATE SET
                    row_count = block_rtu_cdr.monthly_stats.row_count + EXCLUDED.row_count,
                    updated_at = NOW()
                """,
                view_key,
                month_key,
                delta,
            )
        elif delta < 0:
            remaining = await conn.fetchval(
                """
                UPDATE block_rtu_cdr.monthly_stats
                SET row_count = GREATEST(0, row_count + $3),
                    updated_at = NOW()
                WHERE view_key = $1 AND month_key = $2
                RETURNING row_count
                """,
                view_key,
                month_key,
                delta,
            )
            if remaining is not None and int(remaining) <= 0:
                await conn.execute(
                    "DELETE FROM block_rtu_cdr.monthly_stats WHERE view_key = $1 AND month_key = $2",
                    view_key,
                    month_key,
                )


async def refresh_monthly_stats_for_months(
    conn: asyncpg.Connection,
    *,
    view_key: str,
    months: Iterable[tuple[int, int]],
) -> None:
    """Recount exact monthly row counts for affected `(year, month)` slices and upsert `monthly_stats`."""
    unique_months = sorted(
        {(int(y), int(m)) for y, m in months if 2000 <= int(y) <= 2100 and 1 <= int(m) <= 12}
    )
    if not unique_months:
        return

    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext($1))",
        f"block_rtu_cdr:monthly_stats:{view_key}",
    )

    for year, month in unique_months:
        month_key = f"{year:04d}-{month:02d}"
        if view_key == VIEW_KEY_RAW:
            start, end = month_bounds_naive_utc(year, month)
            cnt = int(
                await conn.fetchval(
                    "SELECT COUNT(*) FROM block_rtu_cdr.raw_cdrs WHERE cdr_date >= $1 AND cdr_date < $2",
                    start,
                    end,
                )
                or 0
            )
        elif view_key == VIEW_KEY_DETAILS:
            start, end = month_bounds_naive_utc(year, month)
            cnt = int(
                await conn.fetchval(
                    "SELECT COUNT(*) FROM block_rtu_cdr.cdr_details WHERE cdr_date >= $1 AND cdr_date < $2",
                    start,
                    end,
                )
                or 0
            )
        elif view_key == VIEW_KEY_MARKING:
            start, end = month_bounds_naive_utc(year, month)
            cnt = int(
                await conn.fetchval(
                    "SELECT COUNT(*) FROM block_rtu_cdr.cdr_marking_view WHERE cdr_date >= $1 AND cdr_date < $2",
                    start,
                    end,
                )
                or 0
            )
        elif view_key == VIEW_KEY_FILES:
            start_aw, end_aw = month_bounds_aware_utc(year, month)
            cnt = int(
                await conn.fetchval(
                    "SELECT COUNT(*) FROM block_rtu_cdr.ingested_files WHERE received_at >= $1 AND received_at < $2",
                    start_aw,
                    end_aw,
                )
                or 0
            )
        else:
            raise ValueError(f"Unknown monthly_stats view_key: {view_key!r}")

        if cnt > 0:
            await conn.execute(
                """
                INSERT INTO block_rtu_cdr.monthly_stats (view_key, month_key, row_count, updated_at)
                VALUES ($1, $2, $3, NOW())
                ON CONFLICT (view_key, month_key) DO UPDATE SET
                    row_count = EXCLUDED.row_count,
                    updated_at = EXCLUDED.updated_at
                """,
                view_key,
                month_key,
                cnt,
            )
        else:
            await conn.execute(
                "DELETE FROM block_rtu_cdr.monthly_stats WHERE view_key = $1 AND month_key = $2",
                view_key,
                month_key,
            )


async def rebuild_monthly_stats(conn: asyncpg.Connection, *, view_key: str) -> None:
    """Recompute all monthly counts for a given `view_key` cleanly."""
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext($1))",
        f"block_rtu_cdr:monthly_stats:{view_key}",
    )
    await conn.execute("DELETE FROM block_rtu_cdr.monthly_stats WHERE view_key = $1", view_key)
    if view_key == VIEW_KEY_RAW:
        await conn.execute(
            """
            INSERT INTO block_rtu_cdr.monthly_stats (view_key, month_key, row_count, updated_at)
            SELECT 'raw', to_char(date_trunc('month', cdr_date), 'YYYY-MM'), COUNT(*)::bigint, NOW()
            FROM block_rtu_cdr.raw_cdrs
            WHERE cdr_date >= TIMESTAMP '2000-01-01 00:00:00'
              AND cdr_date < TIMESTAMP '2101-01-01 00:00:00'
            GROUP BY 1, 2
            ON CONFLICT (view_key, month_key) DO UPDATE SET
                row_count = EXCLUDED.row_count,
                updated_at = EXCLUDED.updated_at
            """
        )
    elif view_key == VIEW_KEY_DETAILS:
        await conn.execute(
            """
            INSERT INTO block_rtu_cdr.monthly_stats (view_key, month_key, row_count, updated_at)
            SELECT 'details', to_char(date_trunc('month', cdr_date), 'YYYY-MM'), COUNT(*)::bigint, NOW()
            FROM block_rtu_cdr.cdr_details
            WHERE cdr_date >= TIMESTAMP '2000-01-01 00:00:00'
              AND cdr_date < TIMESTAMP '2101-01-01 00:00:00'
            GROUP BY 1, 2
            ON CONFLICT (view_key, month_key) DO UPDATE SET
                row_count = EXCLUDED.row_count,
                updated_at = EXCLUDED.updated_at
            """
        )
    elif view_key == VIEW_KEY_MARKING:
        await conn.execute(
            """
            INSERT INTO block_rtu_cdr.monthly_stats (view_key, month_key, row_count, updated_at)
            SELECT 'marking', to_char(date_trunc('month', cdr_date), 'YYYY-MM'), COUNT(*)::bigint, NOW()
            FROM block_rtu_cdr.cdr_marking_view
            WHERE cdr_date >= TIMESTAMP '2000-01-01 00:00:00'
              AND cdr_date < TIMESTAMP '2101-01-01 00:00:00'
            GROUP BY 1, 2
            ON CONFLICT (view_key, month_key) DO UPDATE SET
                row_count = EXCLUDED.row_count,
                updated_at = EXCLUDED.updated_at
            """
        )
    elif view_key == VIEW_KEY_FILES:
        await conn.execute(
            """
            INSERT INTO block_rtu_cdr.monthly_stats (view_key, month_key, row_count, updated_at)
            SELECT 'files', to_char(date_trunc('month', received_at AT TIME ZONE 'UTC'), 'YYYY-MM'), COUNT(*)::bigint, NOW()
            FROM block_rtu_cdr.ingested_files
            WHERE received_at >= TIMESTAMPTZ '2000-01-01 00:00:00+00'
              AND received_at < TIMESTAMPTZ '2101-01-01 00:00:00+00'
            GROUP BY 1, 2
            ON CONFLICT (view_key, month_key) DO UPDATE SET
                row_count = EXCLUDED.row_count,
                updated_at = EXCLUDED.updated_at
            """
        )
    else:
        raise ValueError(f"Unknown monthly_stats view_key: {view_key!r}")


def make_month_options_loader(view_key: str) -> ToolbarOptionsLoader:
    """Create a fast ToolbarOptionsLoader returning UTC month options sorted newest-first."""

    async def _load(pool: asyncpg.Pool, _block: BlockDefinition) -> dict[str, list[dict[str, Any]]]:
        curr_key = current_utc_month_key()
        counts_by_month: dict[str, int] = {}

        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT month_key, row_count
                FROM block_rtu_cdr.monthly_stats
                WHERE view_key = $1
                ORDER BY month_key DESC
                """,
                view_key,
            )

        for row in rows:
            mk_raw = str(row["month_key"] or "").strip()
            try:
                _, _, mk = parse_month_key(mk_raw)
            except QueryValidationError:
                continue
            cnt = int(row["row_count"] or 0)
            if cnt > 0 or mk == curr_key:
                counts_by_month[mk] = cnt

        if curr_key not in counts_by_month:
            counts_by_month[curr_key] = 0

        ordered_keys = sorted(counts_by_month.keys(), reverse=True)
        options = [
            {
                "value": mk,
                "label": format_ru_month_label(mk, counts_by_month[mk]),
                "count": counts_by_month[mk],
                "default": mk == curr_key,
            }
            for mk in ordered_keys
        ]
        return {MONTH_CONTROL_ID: options}

    return _load


def make_rtu_scoped_total_count_loader(view_key: str) -> ScopedTotalCountLoader:
    """Create a fast PK lookup loader returning exact monthly row counts from `block_rtu_cdr.monthly_stats`."""

    async def _load(
        conn: asyncpg.Connection,
        _block: BlockDefinition,
        custom_filters: dict[str, Any],
    ) -> int | None:
        _, _, month_key = parse_month_key(custom_filters.get(MONTH_CONTROL_ID))
        row = await conn.fetchrow(
            """
            SELECT
                (
                    SELECT row_count
                    FROM block_rtu_cdr.monthly_stats
                    WHERE view_key = $1 AND month_key = $2
                ) AS cnt,
                EXISTS(
                    SELECT 1 FROM block_rtu_cdr.monthly_stats WHERE view_key = $1
                ) AS has_any
            """,
            view_key,
            month_key,
        )
        if row is None:
            return None
        if row["cnt"] is not None:
            return int(row["cnt"])
        if row["has_any"]:
            return 0
        return None

    return _load
