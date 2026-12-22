from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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
from blocks.rtu_cdr.month_scope import (
    MONTH_CONTROL_ID,
    current_utc_month_key,
    format_ru_month_label,
    month_bounds_aware_utc,
    month_bounds_naive_utc,
    parse_month_key,
)

NODE_CONTROL_ID = "node"
ALL_FILES_NODE_VALUE = "__all__"
UNASSIGNED_NODE_VALUE = "__unassigned__"

VIEW_KEY_DETAILS = "details"
VIEW_KEY_RAW = "raw"
VIEW_KEY_FILES = "files"

SMG_CDR_MONTH_CONTROL = ToolbarControlSpec(
    id=MONTH_CONTROL_ID,
    kind="month_select",
    label="Месяц",
    placeholder="Выбор месяца (локальное время SMG)",
    is_scope=True,
)

SMG_CDR_NODE_CONTROL = ToolbarControlSpec(
    id=NODE_CONTROL_ID,
    kind="select",
    label="Узел связи",
    placeholder="Добавьте узел связи в настройках",
    is_scope=True,
)


_MIN_YEAR = 2000
_MAX_YEAR = 2100


def _is_valid_year_month(year: int, month: int) -> bool:
    return _MIN_YEAR <= year <= _MAX_YEAR and 1 <= month <= 12


def _current_local_month_key(tz_name: str | None) -> str:
    if tz_name:
        try:
            return datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m")
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            pass
    return current_utc_month_key()


def _format_count(count: int) -> str:
    return f"{max(0, int(count)):,}".replace(",", " ")


def make_smg_raw_scope_builder(
    *,
    time_column: str = "call_time",
    marker_column: str = "source_marker",
    view_key: str = VIEW_KEY_RAW,
) -> ExtraWhereBuilder:
    """Scope `raw_cdrs_view` / `cdr_details` strictly to ONE individual SMG node and ONE unmodified wall-clock month.

    Never returns a combined multi-SMG call array:
    - If `node` is explicitly provided (and not a reserved sentinel), filters by `source_marker = $3`.
    - If `node` is omitted, defaults strictly to the first configured SMG node in `block_smg_cdr.sources`,
      falling back to the first historical node with data if `sources` is empty (yielding 0 rows if none).
    - If a caller attempts to pass `ALL_FILES_NODE_VALUE` or `UNASSIGNED_NODE_VALUE`, returns `FALSE`.
    """
    time_ident = quote_ident(time_column)
    marker_ident = quote_ident(marker_column)

    def _build(custom_filters: dict[str, Any], add_param: AddParamFn) -> list[str]:
        year, month, _key = parse_month_key(custom_filters.get(MONTH_CONTROL_ID))
        start, end = month_bounds_naive_utc(year, month)
        p_start = add_param(start)
        p_end = add_param(end)
        clauses = [f"{time_ident} >= {p_start}", f"{time_ident} < {p_end}"]

        raw_node = custom_filters.get(NODE_CONTROL_ID)
        node_val = str(raw_node).strip() if raw_node is not None else ""
        if node_val in (ALL_FILES_NODE_VALUE, UNASSIGNED_NODE_VALUE):
            clauses.append("FALSE")
        elif node_val:
            p_node = add_param(node_val)
            clauses.append(f"{marker_ident} = {p_node}")
        else:
            p_view = add_param(view_key)
            clauses.append(
                f"{marker_ident} = COALESCE("
                "(SELECT source_marker FROM block_smg_cdr.sources "
                "ORDER BY sort_order ASC, node_name ASC LIMIT 1), "
                f"(SELECT source_marker FROM block_smg_cdr.monthly_node_stats "
                f"WHERE view_key = {p_view} AND source_marker <> '' AND row_count > 0 "
                "ORDER BY source_marker ASC LIMIT 1)"
                ")"
            )
        return clauses

    return _build


def make_smg_files_scope_builder(
    *,
    time_column: str = "received_at",
    marker_column: str = "source_marker",
) -> ExtraWhereBuilder:
    """Scope `ingested_files_view` by receipt month and optional SMG node / unassigned filter."""
    time_ident = quote_ident(time_column)
    marker_ident = quote_ident(marker_column)

    def _build(custom_filters: dict[str, Any], add_param: AddParamFn) -> list[str]:
        year, month, _key = parse_month_key(custom_filters.get(MONTH_CONTROL_ID))
        start, end = month_bounds_aware_utc(year, month)
        p_start = add_param(start)
        p_end = add_param(end)
        clauses = [f"{time_ident} >= {p_start}", f"{time_ident} < {p_end}"]

        raw_node = custom_filters.get(NODE_CONTROL_ID)
        node_val = str(raw_node).strip() if raw_node is not None else ""
        if node_val == UNASSIGNED_NODE_VALUE:
            clauses.append("NOT is_known_source")
        elif node_val and node_val != ALL_FILES_NODE_VALUE:
            p_node = add_param(node_val)
            clauses.append(f"{marker_ident} = {p_node}")
        return clauses

    return _build


async def increment_monthly_node_stats(
    conn: asyncpg.Connection,
    *,
    view_key: str,
    deltas: Mapping[tuple[str, str], int],
) -> None:
    """Atomically apply incremental `(month_key, source_marker)` row count deltas without scanning partitions."""
    if view_key not in (VIEW_KEY_RAW, VIEW_KEY_DETAILS, VIEW_KEY_FILES):
        raise ValueError(f"Unknown SMG monthly_node_stats view_key: {view_key!r}")

    aggregated: dict[tuple[str, str], int] = {}
    for (raw_month, raw_marker), raw_delta in deltas.items():
        delta = int(raw_delta)
        if delta == 0:
            continue
        try:
            _, _, month_key = parse_month_key(raw_month)
        except QueryValidationError:
            continue
        marker = str(raw_marker or "")
        key = (month_key, marker)
        aggregated[key] = aggregated.get(key, 0) + delta

    for month_key, marker in sorted(aggregated.keys()):
        delta = aggregated[(month_key, marker)]
        if delta > 0:
            await conn.execute(
                """
                INSERT INTO block_smg_cdr.monthly_node_stats (
                    view_key, month_key, source_marker, row_count, updated_at
                )
                VALUES ($1, $2, $3, $4, NOW())
                ON CONFLICT (view_key, month_key, source_marker) DO UPDATE SET
                    row_count = block_smg_cdr.monthly_node_stats.row_count + EXCLUDED.row_count,
                    updated_at = NOW()
                """,
                view_key,
                month_key,
                marker,
                delta,
            )
        elif delta < 0:
            remaining = await conn.fetchval(
                """
                UPDATE block_smg_cdr.monthly_node_stats
                SET row_count = GREATEST(0, row_count + $4),
                    updated_at = NOW()
                WHERE view_key = $1 AND month_key = $2 AND source_marker = $3
                RETURNING row_count
                """,
                view_key,
                month_key,
                marker,
                delta,
            )
            if remaining is not None and int(remaining) <= 0:
                await conn.execute(
                    """
                    DELETE FROM block_smg_cdr.monthly_node_stats
                    WHERE view_key = $1 AND month_key = $2 AND source_marker = $3
                    """,
                    view_key,
                    month_key,
                    marker,
                )


async def refresh_monthly_node_stats_for_slices(
    conn: asyncpg.Connection,
    *,
    view_key: str,
    months: Iterable[tuple[int, int]],
) -> None:
    """Recompute exact `(month_key, source_marker)` row counts for affected months."""
    unique_months = sorted(
        {(int(y), int(m)) for y, m in months if _is_valid_year_month(int(y), int(m))}
    )
    if not unique_months:
        return

    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext($1))",
        f"block_smg_cdr:monthly_node_stats:{view_key}",
    )

    for year, month in unique_months:
        month_key = f"{year:04d}-{month:02d}"
        await conn.execute(
            """
            DELETE FROM block_smg_cdr.monthly_node_stats
            WHERE view_key = $1 AND month_key = $2
            """,
            view_key,
            month_key,
        )
        if view_key == VIEW_KEY_RAW:
            start, end = month_bounds_naive_utc(year, month)
            await conn.execute(
                """
                INSERT INTO block_smg_cdr.monthly_node_stats (
                    view_key, month_key, source_marker, row_count, updated_at
                )
                SELECT 'raw', $1, source_marker, COUNT(*)::bigint, NOW()
                FROM block_smg_cdr.raw_cdrs
                WHERE call_time >= $2 AND call_time < $3
                GROUP BY source_marker
                ON CONFLICT (view_key, month_key, source_marker) DO UPDATE SET
                    row_count = EXCLUDED.row_count,
                    updated_at = EXCLUDED.updated_at
                """,
                month_key,
                start,
                end,
            )
        elif view_key == VIEW_KEY_DETAILS:
            start, end = month_bounds_naive_utc(year, month)
            await conn.execute(
                """
                INSERT INTO block_smg_cdr.monthly_node_stats (
                    view_key, month_key, source_marker, row_count, updated_at
                )
                SELECT 'details', $1, source_marker, COUNT(*)::bigint, NOW()
                FROM block_smg_cdr.cdr_details
                WHERE call_time >= $2 AND call_time < $3
                GROUP BY source_marker
                ON CONFLICT (view_key, month_key, source_marker) DO UPDATE SET
                    row_count = EXCLUDED.row_count,
                    updated_at = EXCLUDED.updated_at
                """,
                month_key,
                start,
                end,
            )
        elif view_key == VIEW_KEY_FILES:
            start_aw, end_aw = month_bounds_aware_utc(year, month)
            await conn.execute(
                """
                INSERT INTO block_smg_cdr.monthly_node_stats (
                    view_key, month_key, source_marker, row_count, updated_at
                )
                SELECT 'files', $1, COALESCE(source_marker, ''), COUNT(*)::bigint, NOW()
                FROM block_smg_cdr.ingested_files
                WHERE received_at >= $2 AND received_at < $3
                GROUP BY COALESCE(source_marker, '')
                ON CONFLICT (view_key, month_key, source_marker) DO UPDATE SET
                    row_count = EXCLUDED.row_count,
                    updated_at = EXCLUDED.updated_at
                """,
                month_key,
                start_aw,
                end_aw,
            )
        else:
            raise ValueError(f"Unknown SMG monthly_node_stats view_key: {view_key!r}")


async def rebuild_monthly_node_stats(conn: asyncpg.Connection, *, view_key: str) -> None:
    """Full rebuild of `block_smg_cdr.monthly_node_stats` for a given view."""
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext($1))",
        f"block_smg_cdr:monthly_node_stats:{view_key}",
    )
    await conn.execute(
        "DELETE FROM block_smg_cdr.monthly_node_stats WHERE view_key = $1",
        view_key,
    )
    if view_key == VIEW_KEY_RAW:
        await conn.execute(
            """
            INSERT INTO block_smg_cdr.monthly_node_stats (
                view_key, month_key, source_marker, row_count, updated_at
            )
            SELECT
                'raw',
                to_char(date_trunc('month', call_time), 'YYYY-MM'),
                source_marker,
                COUNT(*)::bigint,
                NOW()
            FROM block_smg_cdr.raw_cdrs
            WHERE call_time >= TIMESTAMP '2000-01-01 00:00:00'
              AND call_time < TIMESTAMP '2101-01-01 00:00:00'
            GROUP BY 2, 3
            ON CONFLICT (view_key, month_key, source_marker) DO UPDATE SET
                row_count = EXCLUDED.row_count,
                updated_at = EXCLUDED.updated_at
            """
        )
    elif view_key == VIEW_KEY_DETAILS:
        await conn.execute(
            """
            INSERT INTO block_smg_cdr.monthly_node_stats (
                view_key, month_key, source_marker, row_count, updated_at
            )
            SELECT
                'details',
                to_char(date_trunc('month', call_time), 'YYYY-MM'),
                source_marker,
                COUNT(*)::bigint,
                NOW()
            FROM block_smg_cdr.cdr_details
            WHERE call_time >= TIMESTAMP '2000-01-01 00:00:00'
              AND call_time < TIMESTAMP '2101-01-01 00:00:00'
            GROUP BY 2, 3
            ON CONFLICT (view_key, month_key, source_marker) DO UPDATE SET
                row_count = EXCLUDED.row_count,
                updated_at = EXCLUDED.updated_at
            """
        )
    elif view_key == VIEW_KEY_FILES:
        await conn.execute(
            """
            INSERT INTO block_smg_cdr.monthly_node_stats (
                view_key, month_key, source_marker, row_count, updated_at
            )
            SELECT
                'files',
                to_char(date_trunc('month', received_at AT TIME ZONE 'UTC'), 'YYYY-MM'),
                COALESCE(source_marker, ''),
                COUNT(*)::bigint,
                NOW()
            FROM block_smg_cdr.ingested_files
            WHERE received_at >= TIMESTAMPTZ '2000-01-01 00:00:00+00'
              AND received_at < TIMESTAMPTZ '2101-01-01 00:00:00+00'
            GROUP BY 2, 3
            ON CONFLICT (view_key, month_key, source_marker) DO UPDATE SET
                row_count = EXCLUDED.row_count,
                updated_at = EXCLUDED.updated_at
            """
        )
    else:
        raise ValueError(f"Unknown SMG monthly_node_stats view_key: {view_key!r}")


def make_smg_toolbar_options_loader(view_key: str) -> ToolbarOptionsLoader:
    """Return mutually-consistent dropdown options for `month` and `node` (`Узел связи`).

    - In `raw` / `details` views: `node` lists strictly individual SMG nodes (configured +
      historical archived nodes that still have data; never a combined multi-SMG option).
    - In `files` view («Журнал FTP-файлов»): `node` lists `Все файлы`, each configured node,
      and `Неопознанные / без узла` (so `unknown_source` / `empty` / `error` files are always visible).
    """

    async def _load(
        pool: asyncpg.Pool,
        _block: BlockDefinition,
        custom_filters: dict[str, Any] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        cflt = custom_filters or {}
        raw_month_in = cflt.get(MONTH_CONTROL_ID)
        has_explicit_month = raw_month_in is not None and str(raw_month_in).strip() != ""
        explicit_month: str | None = None
        if has_explicit_month:
            try:
                _, _, explicit_month = parse_month_key(raw_month_in)
            except QueryValidationError:
                explicit_month = None

        async with pool.acquire() as conn:
            source_rows = await conn.fetch(
                """
                SELECT source_marker, node_name, timezone, sort_order
                FROM block_smg_cdr.sources
                ORDER BY sort_order ASC, node_name ASC
                """
            )
            stat_rows = await conn.fetch(
                """
                SELECT month_key, source_marker, row_count
                FROM block_smg_cdr.monthly_node_stats
                WHERE view_key = $1
                """,
                view_key,
            )

            known_markers = {str(r["source_marker"]) for r in source_rows}
            tz_by_marker = {str(r["source_marker"]): str(r["timezone"] or "") for r in source_rows}
            # Map: (month_key, source_marker) -> count (skip any corrupt/out-of-range month_key rows)
            counts: dict[tuple[str, str], int] = {}
            marker_totals: dict[str, int] = {}
            for sr in stat_rows:
                mk_raw = str(sr["month_key"] or "").strip()
                try:
                    _, _, mk = parse_month_key(mk_raw)
                except QueryValidationError:
                    continue
                sm = str(sr["source_marker"] or "")
                cnt = int(sr["row_count"] or 0)
                counts[(mk, sm)] = cnt
                if sm and cnt > 0:
                    marker_totals[sm] = marker_totals.get(sm, 0) + cnt

            historical_markers = sorted(
                sm for sm, total in marker_totals.items() if total > 0 and sm not in known_markers
            )
            hist_names: dict[str, str] = {}
            if historical_markers and view_key in (VIEW_KEY_RAW, VIEW_KEY_DETAILS):
                hist_rows = await conn.fetch(
                    """
                    SELECT DISTINCT ON (source_marker) source_marker, source_node_name
                    FROM block_smg_cdr.ingested_files
                    WHERE source_marker = ANY($1::text[])
                      AND source_node_name IS NOT NULL
                      AND btrim(source_node_name) <> ''
                    ORDER BY source_marker, id DESC
                    """,
                    historical_markers,
                )
                hist_names = {str(r["source_marker"]): str(r["source_node_name"]) for r in hist_rows}

        raw_node = cflt.get(NODE_CONTROL_ID)
        req_node = str(raw_node).strip() if raw_node is not None else ""

        if view_key in (VIEW_KEY_RAW, VIEW_KEY_DETAILS):
            all_valid_markers = known_markers | set(historical_markers)
            if source_rows:
                default_node = str(source_rows[0]["source_marker"])
            elif historical_markers:
                default_node = historical_markers[0]
            else:
                default_node = ""

            active_node = req_node if req_node in all_valid_markers else default_node
            local_curr_key = _current_local_month_key(tz_by_marker.get(active_node))

            month_counts: dict[str, int] = {}
            if active_node:
                for (mk, sm), cnt in counts.items():
                    if sm == active_node and cnt > 0:
                        month_counts[mk] = month_counts.get(mk, 0) + cnt
            if local_curr_key not in month_counts:
                month_counts[local_curr_key] = 0

            non_empty_months = [mk for mk, cnt in month_counts.items() if cnt > 0]
            if month_counts.get(local_curr_key, 0) > 0 or not non_empty_months:
                default_month = local_curr_key
            else:
                default_month = max(non_empty_months)

            active_month = explicit_month or default_month
            if active_month not in month_counts:
                month_counts[active_month] = 0

            node_options: list[dict[str, Any]] = []
            for src in source_rows:
                marker = str(src["source_marker"])
                name = str(src["node_name"])
                cnt_in_month = counts.get((active_month, marker), 0)
                node_options.append(
                    {
                        "value": marker,
                        "label": f"{name} ({_format_count(cnt_in_month)})",
                        "count": cnt_in_month,
                        "default": marker == default_node,
                    }
                )
            for marker in historical_markers:
                hist_label_base = hist_names.get(marker, marker)
                cnt_in_month = counts.get((active_month, marker), 0)
                node_options.append(
                    {
                        "value": marker,
                        "label": f"{hist_label_base} (архив) ({_format_count(cnt_in_month)})",
                        "count": cnt_in_month,
                        "default": marker == default_node,
                    }
                )

            month_options = [
                {
                    "value": mk,
                    "label": format_ru_month_label(mk, month_counts[mk]),
                    "count": month_counts[mk],
                    "default": mk == default_month,
                }
                for mk in sorted(month_counts.keys(), reverse=True)
            ]
            return {
                MONTH_CONTROL_ID: month_options,
                NODE_CONTROL_ID: node_options,
            }

        # VIEW_KEY_FILES («Журнал FTP-файлов»)
        curr_key = current_utc_month_key()
        month_counts = {}
        for (mk, sm), cnt in counts.items():
            if cnt <= 0:
                continue
            if req_node == UNASSIGNED_NODE_VALUE:
                if not sm or sm not in known_markers:
                    month_counts[mk] = month_counts.get(mk, 0) + cnt
            elif req_node and req_node != ALL_FILES_NODE_VALUE:
                if sm == req_node:
                    month_counts[mk] = month_counts.get(mk, 0) + cnt
            else:
                month_counts[mk] = month_counts.get(mk, 0) + cnt

        if curr_key not in month_counts:
            month_counts[curr_key] = 0
        non_empty_file_months = [mk for mk, cnt in month_counts.items() if cnt > 0]
        if month_counts.get(curr_key, 0) > 0 or not non_empty_file_months:
            default_month = curr_key
        else:
            default_month = max(non_empty_file_months)

        active_month = explicit_month or default_month
        if active_month not in month_counts:
            month_counts[active_month] = 0

        total_in_month = sum(cnt for (mk, _sm), cnt in counts.items() if mk == active_month)
        unassigned_in_month = sum(
            cnt
            for (mk, sm), cnt in counts.items()
            if mk == active_month and (not sm or sm not in known_markers)
        )

        node_options = [
            {
                "value": ALL_FILES_NODE_VALUE,
                "label": f"Все файлы ({_format_count(total_in_month)})",
                "count": total_in_month,
                "default": True,
            }
        ]
        for src in source_rows:
            marker = str(src["source_marker"])
            name = str(src["node_name"])
            cnt_in_month = counts.get((active_month, marker), 0)
            node_options.append(
                {
                    "value": marker,
                    "label": f"{name} ({_format_count(cnt_in_month)})",
                    "count": cnt_in_month,
                    "default": False,
                }
            )
        if unassigned_in_month > 0 or req_node == UNASSIGNED_NODE_VALUE:
            node_options.append(
                {
                    "value": UNASSIGNED_NODE_VALUE,
                    "label": f"Неопознанные / без узла ({_format_count(unassigned_in_month)})",
                    "count": unassigned_in_month,
                    "default": False,
                }
            )

        month_options = [
            {
                "value": mk,
                "label": format_ru_month_label(mk, month_counts[mk]),
                "count": month_counts[mk],
                "default": mk == default_month,
            }
            for mk in sorted(month_counts.keys(), reverse=True)
        ]
        return {
            MONTH_CONTROL_ID: month_options,
            NODE_CONTROL_ID: node_options,
        }

    return _load


def make_smg_scoped_total_count_loader(view_key: str) -> ScopedTotalCountLoader:
    """Create a fast lookup loader returning exact `(month, node)` counts from `block_smg_cdr.monthly_node_stats`."""

    async def _load(
        conn: asyncpg.Connection,
        _block: BlockDefinition,
        custom_filters: dict[str, Any],
    ) -> int | None:
        _, _, month_key = parse_month_key(custom_filters.get(MONTH_CONTROL_ID))
        raw_node = custom_filters.get(NODE_CONTROL_ID)
        node_val = str(raw_node).strip() if raw_node is not None else ""

        if view_key in (VIEW_KEY_RAW, VIEW_KEY_DETAILS):
            if node_val in (ALL_FILES_NODE_VALUE, UNASSIGNED_NODE_VALUE):
                return 0
            if node_val:
                resolved_marker: str | None = node_val
            else:
                resolved_marker = await conn.fetchval(
                    """
                    SELECT COALESCE(
                        (
                            SELECT source_marker
                            FROM block_smg_cdr.sources
                            ORDER BY sort_order ASC, node_name ASC
                            LIMIT 1
                        ),
                        (
                            SELECT source_marker
                            FROM block_smg_cdr.monthly_node_stats
                            WHERE view_key = $1 AND source_marker <> '' AND row_count > 0
                            ORDER BY source_marker ASC
                            LIMIT 1
                        )
                    )
                    """,
                    view_key,
                )
                if not resolved_marker:
                    return 0

            row = await conn.fetchrow(
                """
                SELECT
                    (
                        SELECT row_count
                        FROM block_smg_cdr.monthly_node_stats
                        WHERE view_key = $1 AND month_key = $2 AND source_marker = $3
                    ) AS cnt,
                    EXISTS(
                        SELECT 1 FROM block_smg_cdr.monthly_node_stats WHERE view_key = $1
                    ) AS has_any
                """,
                view_key,
                month_key,
                resolved_marker,
            )
            if row is None:
                return None
            if row["cnt"] is not None:
                return int(row["cnt"])
            if row["has_any"]:
                return 0
            return None

        if view_key == VIEW_KEY_FILES:
            has_any = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM block_smg_cdr.monthly_node_stats WHERE view_key = $1)",
                VIEW_KEY_FILES,
            )
            if not has_any:
                return None
            if node_val == UNASSIGNED_NODE_VALUE:
                val = await conn.fetchval(
                    """
                    SELECT COALESCE(SUM(m.row_count), 0)::bigint
                    FROM block_smg_cdr.monthly_node_stats m
                    LEFT JOIN block_smg_cdr.sources s
                      ON s.source_marker = m.source_marker
                    WHERE m.view_key = $1
                      AND m.month_key = $2
                      AND s.source_marker IS NULL
                    """,
                    VIEW_KEY_FILES,
                    month_key,
                )
                return int(val or 0)
            if node_val and node_val != ALL_FILES_NODE_VALUE:
                val = await conn.fetchval(
                    """
                    SELECT COALESCE(
                        (
                            SELECT row_count
                            FROM block_smg_cdr.monthly_node_stats
                            WHERE view_key = $1 AND month_key = $2 AND source_marker = $3
                        ),
                        0
                    )::bigint
                    """,
                    VIEW_KEY_FILES,
                    month_key,
                    node_val,
                )
                return int(val or 0)
            val = await conn.fetchval(
                """
                SELECT COALESCE(SUM(row_count), 0)::bigint
                FROM block_smg_cdr.monthly_node_stats
                WHERE view_key = $1 AND month_key = $2
                """,
                VIEW_KEY_FILES,
                month_key,
            )
            return int(val or 0)

        return None

    return _load
