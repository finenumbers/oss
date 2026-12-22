from __future__ import annotations

import math
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

import asyncpg
from pydantic import BaseModel, Field

from app.config import settings
from app.core.block_contract import (
    BlockDefinition,
    ColumnSpec,
    SortDirection,
    invoke_toolbar_options_loader,
    quote_ident,
)

PG_BIGINT_MIN = -(1 << 63)
PG_BIGINT_MAX = (1 << 63) - 1
MAX_QUERY_OFFSET = 100_000_000
MAX_FACET_OFFSET = 10_000_000


class QueryValidationError(ValueError):
    """Raised when a client submits invalid column names, filter values, or sort parameters."""


class ColumnFilter(BaseModel):
    contains: str | None = None
    values: list[str] | None = None
    include_null: bool = False
    min_value: str | int | float | None = None
    max_value: str | int | float | None = None

    def is_active(self) -> bool:
        return bool(
            (self.contains is not None and self.contains.strip() != "")
            or (self.values is not None and len(self.values) > 0)
            or self.include_null
            or (self.min_value is not None and str(self.min_value).strip() != "")
            or (self.max_value is not None and str(self.max_value).strip() != "")
        )


class SortSpec(BaseModel):
    column: str
    direction: SortDirection = "asc"


class TableQueryRequest(BaseModel):
    view: str | None = None
    global_search: str | None = None
    filters: dict[str, ColumnFilter] = Field(default_factory=dict)
    custom_filters: dict[str, Any] = Field(default_factory=dict)
    sort: SortSpec | None = None
    offset: int = Field(default=0, ge=0, le=MAX_QUERY_OFFSET)
    limit: int = Field(default=100, ge=1)
    include_totals: bool = True


class FacetQueryRequest(BaseModel):
    view: str | None = None
    global_search: str | None = None
    filters: dict[str, ColumnFilter] = Field(default_factory=dict)
    custom_filters: dict[str, Any] = Field(default_factory=dict)
    facet_search: str | None = None
    offset: int = Field(default=0, ge=0, le=MAX_FACET_OFFSET)
    limit: int = Field(default=50, ge=1, le=200)


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _text_expr(col: ColumnSpec) -> str:
    ident = quote_ident(col.key)
    if col.type in ("text", "enum"):
        return ident
    return f"CAST({ident} AS TEXT)"


def _boolean_search_expr(col: ColumnSpec) -> str:
    ident = quote_ident(col.key)
    return f"(CASE WHEN {ident} IS TRUE THEN 'да true' WHEN {ident} IS FALSE THEN 'нет false' ELSE NULL END)"


def _ilike_clause(col: ColumnSpec, param_placeholder: str) -> str:
    ident = quote_ident(col.key)
    if col.type == "boolean":
        return f"{_boolean_search_expr(col)} ILIKE {param_placeholder} ESCAPE '\\'"
    text_expr = _text_expr(col)
    if col.type == "date":
        return (
            f"({text_expr} ILIKE {param_placeholder} ESCAPE '\\' "
            f"OR to_char({ident}, 'DD.MM.YYYY') ILIKE {param_placeholder} ESCAPE '\\')"
        )
    if col.type == "datetime":
        return (
            f"({text_expr} ILIKE {param_placeholder} ESCAPE '\\' "
            f"OR to_char({ident}, 'DD.MM.YYYY HH24:MI:SS') ILIKE {param_placeholder} ESCAPE '\\')"
        )
    return f"{text_expr} ILIKE {param_placeholder} ESCAPE '\\'"


def _parse_bool_value(col: ColumnSpec, raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in ("true", "1", "yes", "да"):
        return True
    if text in ("false", "0", "no", "нет"):
        return False
    raise QueryValidationError(f"Column '{col.key}' expects a boolean value, got {raw!r}")


def _parse_bound(col: ColumnSpec, raw: str | int | float) -> Any:
    if col.type == "integer":
        try:
            val = int(str(raw).strip())
        except ValueError as exc:
            raise QueryValidationError(f"Column '{col.key}' expects an integer value, got {raw!r}") from exc
        if val < PG_BIGINT_MIN or val > PG_BIGINT_MAX:
            raise QueryValidationError(
                f"Column '{col.key}' integer value out of 64-bit range: {raw!r}"
            )
        return val
    if col.type == "number":
        try:
            val = float(str(raw).strip())
        except ValueError as exc:
            raise QueryValidationError(f"Column '{col.key}' expects a numeric value, got {raw!r}") from exc
        if not math.isfinite(val):
            raise QueryValidationError(f"Column '{col.key}' expects a finite numeric value, got {raw!r}")
        return val
    if col.type == "date":
        text = str(raw).strip()
        for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(text, fmt).date()
            except ValueError:
                continue
        iso_candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
        try:
            return datetime.fromisoformat(iso_candidate).date()
        except ValueError as exc:
            raise QueryValidationError(
                f"Column '{col.key}' expects date DD.MM.YYYY or YYYY-MM-DD, got {raw!r}"
            ) from exc
    if col.type == "datetime":
        text = str(raw).strip()
        parsed_dt: datetime | None = None
        for fmt in ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M", "%d.%m.%Y"):
            try:
                parsed_dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        if parsed_dt is None:
            iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
            try:
                parsed_dt = datetime.fromisoformat(iso_text)
            except ValueError as exc:
                raise QueryValidationError(f"Column '{col.key}' expects ISO or DD.MM.YYYY datetime, got {raw!r}") from exc
        if col.tz_aware:
            if parsed_dt.tzinfo is None:
                return parsed_dt.replace(tzinfo=timezone.utc)
            return parsed_dt.astimezone(timezone.utc)
        if parsed_dt.tzinfo is not None:
            return parsed_dt.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed_dt
    return str(raw)


def _serialize_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [_serialize_value(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _serialize_value(v) for k, v in value.items()}
    return str(value)


class QueryEngine:
    """Strictly server-side SQL engine for dense OSS tables, mutual facets, and 100-row infinite scroll."""

    def _build_scope_where(
        self,
        block: BlockDefinition,
        custom_filters: dict[str, Any] | None = None,
    ) -> tuple[str, list[Any]]:
        if block.scope_where_builder is None:
            return "", []
        params: list[Any] = []

        def add_param(value: Any) -> str:
            params.append(value)
            return f"${len(params)}"

        clauses = block.scope_where_builder(custom_filters or {}, add_param)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where_sql, params

    def _build_where(
        self,
        block: BlockDefinition,
        global_search: str | None,
        filters: dict[str, ColumnFilter],
        custom_filters: dict[str, Any] | None = None,
        *,
        exclude_column: str | None = None,
    ) -> tuple[str, list[Any]]:
        col_map = block.column_map()
        clauses: list[str] = []
        params: list[Any] = []

        def add_param(value: Any) -> str:
            params.append(value)
            return f"${len(params)}"

        if block.scope_where_builder is not None:
            scope_clauses = block.scope_where_builder(custom_filters or {}, add_param)
            clauses.extend(scope_clauses)

        if custom_filters and block.extra_where_builder is not None:
            extra_clauses = block.extra_where_builder(custom_filters, add_param)
            clauses.extend(extra_clauses)

        if block.global_search_enabled and global_search and global_search.strip():
            searchable_cols = block.effective_searchable_columns()
            extra_cols = block.global_search_extra_columns
            if searchable_cols or extra_cols:
                pattern = f"%{_escape_like(global_search.strip())}%"
                p = add_param(pattern)
                or_parts = [_ilike_clause(c, p) for c in searchable_cols]
                seen_keys = {c.key for c in searchable_cols}
                for extra_col in extra_cols:
                    if extra_col not in seen_keys:
                        or_parts.append(f"{quote_ident(extra_col)} ILIKE {p} ESCAPE '\\'")
                clauses.append(f"({' OR '.join(or_parts)})")

        for col_key, flt in filters.items():
            if col_key == exclude_column:
                continue
            if not flt.is_active():
                continue

            col = col_map.get(col_key)
            if col is None or not col.filterable:
                raise QueryValidationError(f"Column '{col_key}' is not filterable in block '{block.id}'")

            ident = quote_ident(col.key)
            text_expr = _text_expr(col)

            if flt.contains is not None and flt.contains.strip() != "":
                p = add_param(f"%{_escape_like(flt.contains.strip())}%")
                clauses.append(_ilike_clause(col, p))

            has_values = bool(flt.values)
            if has_values or flt.include_null:
                value_parts: list[str] = []
                if has_values:
                    if col.type == "integer":
                        parsed_ints = [_parse_bound(col, v) for v in (flt.values or [])]
                        p = add_param(parsed_ints)
                        value_parts.append(f"{ident} = ANY({p}::bigint[])")
                    elif col.type == "boolean":
                        parsed_bools = [_parse_bool_value(col, v) for v in (flt.values or [])]
                        p = add_param(parsed_bools)
                        value_parts.append(f"{ident} = ANY({p}::boolean[])")
                    else:
                        p = add_param([str(v) for v in (flt.values or [])])
                        value_parts.append(f"{text_expr} = ANY({p}::text[])")
                if flt.include_null:
                    null_sql = block.null_predicate_overrides.get(col.key)
                    value_parts.append(null_sql if null_sql else f"{ident} IS NULL")
                clauses.append(f"({' OR '.join(value_parts)})")

            if flt.min_value is not None and str(flt.min_value).strip() != "":
                p = add_param(_parse_bound(col, flt.min_value))
                clauses.append(f"{ident} >= {p}")

            if flt.max_value is not None and str(flt.max_value).strip() != "":
                p = add_param(_parse_bound(col, flt.max_value))
                clauses.append(f"{ident} <= {p}")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where_sql, params

    async def _try_cached_single_column_count(
        self,
        conn: asyncpg.Connection,
        block: BlockDefinition,
        req: TableQueryRequest,
    ) -> int | None:
        """Compute exact filtered_total from unfiltered_facets_table when only one facetable column is filtered."""
        facets_cache_tbl = block.qualified_unfiltered_facets_table
        if facets_cache_tbl is None:
            return None
        if block.scope_where_builder is not None:
            return None
        if block.global_search_enabled and req.global_search and req.global_search.strip():
            return None
        if req.custom_filters and block.extra_where_builder is not None:
            if block.extra_where_builder(req.custom_filters, lambda _v: "$0"):
                return None

        active_filters = [(k, f) for k, f in req.filters.items() if f.is_active()]
        if len(active_filters) != 1:
            return None

        col_key, flt = active_filters[0]
        col = block.column_map().get(col_key)
        if col is None or not col.facetable:
            return None
        if (flt.min_value is not None and str(flt.min_value).strip() != "") or (
            flt.max_value is not None and str(flt.max_value).strip() != ""
        ):
            return None
        if (
            flt.contains is not None
            and flt.contains.strip() != ""
            and col.type in ("boolean", "date", "datetime")
        ):
            return None

        cache_has_col = await conn.fetchval(
            f"SELECT EXISTS(SELECT 1 FROM {facets_cache_tbl} WHERE col_key = $1)",
            col.key,
        )
        if not cache_has_col:
            return None

        c_params: list[Any] = [col.key]
        c_clauses: list[str] = ["col_key = $1"]

        if flt.contains is not None and flt.contains.strip() != "":
            c_params.append(f"%{_escape_like(flt.contains.strip())}%")
            c_clauses.append(f"val ILIKE ${len(c_params)} ESCAPE '\\'")

        has_values = bool(flt.values)
        if has_values or flt.include_null:
            v_parts: list[str] = []
            if has_values:
                if col.type == "integer":
                    str_vals = [str(_parse_bound(col, v)) for v in (flt.values or [])]
                elif col.type == "boolean":
                    str_vals = [
                        "true" if _parse_bool_value(col, v) else "false"
                        for v in (flt.values or [])
                    ]
                else:
                    str_vals = [str(v) for v in (flt.values or [])]
                c_params.append(str_vals)
                v_parts.append(f"val = ANY(${len(c_params)}::text[])")
            if flt.include_null:
                v_parts.append("val IS NULL")
            c_clauses.append(f"({' OR '.join(v_parts)})")

        sql = f"SELECT COALESCE(SUM(cnt), 0)::bigint FROM {facets_cache_tbl} WHERE {' AND '.join(c_clauses)}"
        return int(await conn.fetchval(sql, *c_params))

    async def query_rows(
        self,
        pool: asyncpg.Pool,
        block: BlockDefinition,
        req: TableQueryRequest,
    ) -> dict[str, Any]:
        col_map = block.column_map()
        limit = min(max(req.limit, 1), settings.oss_max_page_size)

        sort_col_key = req.sort.column if req.sort else (block.default_sort_column or block.pk_column)
        sort_dir = req.sort.direction if req.sort else block.default_sort_dir

        if sort_col_key != block.pk_column:
            sort_col = col_map.get(sort_col_key)
            if sort_col is None or not sort_col.sortable:
                raise QueryValidationError(f"Column '{sort_col_key}' is not sortable in block '{block.id}'")

        where_sql, params = self._build_where(
            block,
            req.global_search,
            req.filters,
            req.custom_filters,
        )
        scope_where_sql, scope_params = self._build_scope_where(block, req.custom_filters)

        select_cols: list[str] = []
        seen: set[str] = set()
        if block.pk_column not in col_map:
            select_cols.append(quote_ident(block.pk_column))
            seen.add(block.pk_column)
        for c in block.columns:
            if c.key not in seen:
                select_cols.append(quote_ident(c.key))
                seen.add(c.key)
        for rh in block.row_highlights:
            if rh.column not in seen:
                select_cols.append(quote_ident(rh.column))
                seen.add(rh.column)
        select_sql = ", ".join(select_cols)

        dir_sql = "DESC" if sort_dir == "desc" else "ASC"
        pk_ident = quote_ident(block.pk_column)
        effective_sort_col_key = block.sort_column_overrides.get(sort_col_key, sort_col_key)
        sort_ident = quote_ident(effective_sort_col_key)
        if effective_sort_col_key == block.pk_column:
            order_sql = f"ORDER BY {pk_ident} {dir_sql}"
        else:
            order_sql = f"ORDER BY {sort_ident} {dir_sql} NULLS LAST, {pk_ident} ASC"

        limit_param_idx = len(params) + 1
        offset_param_idx = len(params) + 2

        rows_sql = (
            f"SELECT {select_sql} "
            f"FROM {block.qualified_table} "
            f"{where_sql} "
            f"{order_sql} "
            f"LIMIT ${limit_param_idx} OFFSET ${offset_param_idx}"
        )
        filtered_count_sql = f"SELECT COUNT(*) FROM {block.qualified_table} {where_sql}"
        total_count_sql = f"SELECT COUNT(*) FROM {block.qualified_table} {scope_where_sql}"

        async with pool.acquire() as conn:
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                records = await conn.fetch(rows_sql, *params, limit + 1, req.offset)
                state_row = await conn.fetchrow(
                    """
                    SELECT data_version, sync_status, last_synced_at, last_error, row_count_estimate
                    FROM core.block_state
                    WHERE block_id = $1
                    """,
                    block.id,
                )
                filtered_total: int | None
                table_total: int | None
                if req.include_totals:
                    cached_total = (
                        int(state_row["row_count_estimate"])
                        if state_row and state_row["row_count_estimate"]
                        else 0
                    )
                    use_cached = (
                        block.use_cached_total_count
                        and cached_total > 0
                        and block.scope_where_builder is None
                    )

                    if where_sql == scope_where_sql and params == scope_params:
                        if use_cached:
                            filtered_total = cached_total
                            table_total = cached_total
                        else:
                            filtered_total = await conn.fetchval(filtered_count_sql, *params)
                            table_total = filtered_total
                    elif where_sql:
                        cached_filtered = await self._try_cached_single_column_count(conn, block, req)
                        filtered_total = (
                            cached_filtered
                            if cached_filtered is not None
                            else await conn.fetchval(filtered_count_sql, *params)
                        )
                        table_total = (
                            cached_total
                            if use_cached
                            else await conn.fetchval(total_count_sql, *scope_params)
                        )
                    elif use_cached:
                        filtered_total = cached_total
                        table_total = cached_total
                    else:
                        filtered_total = await conn.fetchval(filtered_count_sql, *params)
                        table_total = filtered_total
                else:
                    filtered_total = None
                    table_total = None

        has_more = len(records) > limit
        page_records = records[:limit]
        serialized_rows = [
            {k: _serialize_value(v) for k, v in dict(rec).items()}
            for rec in page_records
        ]

        toolbar_badges: dict[str, int] | None
        toolbar_options: dict[str, list[dict[str, Any]]] | None
        if req.include_totals:
            toolbar_badges = {}
            if block.toolbar_badges_loader is not None:
                toolbar_badges = await block.toolbar_badges_loader(pool, block)
            toolbar_options = await invoke_toolbar_options_loader(
                block.toolbar_options_loader,
                pool,
                block,
                req.custom_filters,
            )
        else:
            toolbar_badges = None
            toolbar_options = None

        return {
            "block_id": block.id,
            "pk_column": block.pk_column,
            "rows": serialized_rows,
            "offset": req.offset,
            "limit": limit,
            "has_more": has_more,
            "filtered_total": filtered_total,
            "table_total": table_total,
            "toolbar_badges": toolbar_badges,
            "toolbar_options": toolbar_options,
            "data_version": state_row["data_version"] if state_row else 0,
            "sync_status": state_row["sync_status"] if state_row else "idle",
            "last_synced_at": _serialize_value(state_row["last_synced_at"]) if state_row else None,
            "last_error": state_row["last_error"] if state_row else None,
        }

    async def query_facets(
        self,
        pool: asyncpg.Pool,
        block: BlockDefinition,
        column_key: str,
        req: FacetQueryRequest,
    ) -> dict[str, Any]:
        col_map = block.column_map()
        col = col_map.get(column_key)
        if col is None or not col.filterable:
            raise QueryValidationError(f"Column '{column_key}' is not filterable in block '{block.id}'")

        # Disjunctive mutual faceting: apply global_search + all OTHER column filters,
        # excluding this column's own filter so users can multi-select or adjust bounds freely.
        base_where, base_params = self._build_where(
            block,
            req.global_search,
            req.filters,
            req.custom_filters,
            exclude_column=column_key,
        )

        ident = quote_ident(col.key)
        text_expr = _text_expr(col)

        facet_where = base_where
        facet_params = list(base_params)
        if req.facet_search and req.facet_search.strip():
            facet_params.append(f"%{_escape_like(req.facet_search.strip())}%")
            search_clause = _ilike_clause(col, f"${len(facet_params)}")
            if facet_where:
                facet_where = f"{facet_where} AND {search_clause}"
            else:
                facet_where = f"WHERE {search_clause}"

        limit = min(max(req.limit, 1), 200)
        items: list[dict[str, Any]] = []
        has_more = False
        distinct_total = 0
        bounds: dict[str, Any] | None = None

        async with pool.acquire() as conn:
            facets_cache_tbl = block.qualified_unfiltered_facets_table
            used_cache = False
            can_use_facet_cache = (
                col.facetable
                and not base_where
                and facets_cache_tbl is not None
                and not (
                    req.facet_search
                    and req.facet_search.strip()
                    and col.type in ("boolean", "date", "datetime")
                )
            )
            if can_use_facet_cache:
                cache_has_col = await conn.fetchval(
                    f"SELECT EXISTS(SELECT 1 FROM {facets_cache_tbl} WHERE col_key = $1)",
                    col.key,
                )
                if cache_has_col:
                    used_cache = True
                    c_params: list[Any] = [col.key]
                    c_where = "WHERE col_key = $1"
                    if req.facet_search and req.facet_search.strip():
                        c_params.append(f"%{_escape_like(req.facet_search.strip())}%")
                        c_where += f" AND val ILIKE ${len(c_params)} ESCAPE '\\'"
                    lim_idx = len(c_params) + 1
                    off_idx = len(c_params) + 2
                    records = await conn.fetch(
                        f"SELECT val, cnt, COUNT(*) OVER()::bigint AS distinct_total "
                        f"FROM {facets_cache_tbl} {c_where} "
                        f"ORDER BY cnt DESC, val ASC NULLS LAST LIMIT ${lim_idx} OFFSET ${off_idx}",
                        *c_params,
                        limit + 1,
                        req.offset,
                    )
                    has_more = len(records) > limit
                    for rec in records[:limit]:
                        val = rec["val"]
                        items.append(
                            {
                                "value": None if val is None else str(val),
                                "is_null": val is None,
                                "count": int(rec["cnt"]),
                            }
                        )
                    if records:
                        distinct_total = int(records[0]["distinct_total"])
                    elif req.offset == 0:
                        distinct_total = 0
                    else:
                        distinct_total = int(
                            await conn.fetchval(
                                f"SELECT COUNT(*) FROM {facets_cache_tbl} {c_where}",
                                *c_params,
                            )
                        )

            if col.facetable and not used_cache:
                lim_idx = len(facet_params) + 1
                off_idx = len(facet_params) + 2
                facet_sql = (
                    f"SELECT {text_expr} AS val, "
                    f"COUNT(*)::bigint AS cnt, "
                    f"COUNT(*) OVER()::bigint AS distinct_total "
                    f"FROM {block.qualified_table} "
                    f"{facet_where} "
                    f"GROUP BY {text_expr} "
                    f"ORDER BY cnt DESC, val ASC NULLS LAST "
                    f"LIMIT ${lim_idx} OFFSET ${off_idx}"
                )
                records = await conn.fetch(facet_sql, *facet_params, limit + 1, req.offset)
                has_more = len(records) > limit
                for rec in records[:limit]:
                    val = rec["val"]
                    items.append(
                        {
                            "value": None if val is None else str(val),
                            "is_null": val is None,
                            "count": int(rec["cnt"]),
                        }
                    )

                if records:
                    distinct_total = int(records[0]["distinct_total"])
                elif req.offset == 0:
                    distinct_total = 0
                else:
                    distinct_sql = (
                        f"SELECT COUNT(*) FROM ("
                        f"SELECT 1 FROM {block.qualified_table} {facet_where} GROUP BY {text_expr}"
                        f") AS sub"
                    )
                    distinct_total = int(await conn.fetchval(distinct_sql, *facet_params))

            if col.type in ("integer", "number", "date", "datetime"):
                if used_cache and facets_cache_tbl is not None and col.type == "integer":
                    b_row = await conn.fetchrow(
                        f"SELECT MIN(val::bigint) AS min_val, MAX(val::bigint) AS max_val "
                        f"FROM {facets_cache_tbl} WHERE col_key = $1 AND val IS NOT NULL",
                        col.key,
                    )
                else:
                    bounds_sql = (
                        f"SELECT MIN({ident}) AS min_val, MAX({ident}) AS max_val "
                        f"FROM {block.qualified_table} {base_where}"
                    )
                    b_row = await conn.fetchrow(bounds_sql, *base_params)
                if b_row is not None:
                    bounds = {
                        "min": _serialize_value(b_row["min_val"]),
                        "max": _serialize_value(b_row["max_val"]),
                    }

        return {
            "block_id": block.id,
            "column": col.key,
            "column_type": col.type,
            "facetable": col.facetable,
            "items": items,
            "offset": req.offset,
            "limit": limit,
            "has_more": has_more,
            "distinct_total": distinct_total,
            "bounds": bounds,
        }


query_engine = QueryEngine()
