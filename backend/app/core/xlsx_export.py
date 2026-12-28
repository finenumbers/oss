from __future__ import annotations

import asyncio
import math
import os
import re
import tempfile
import weakref
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import quote

import asyncpg
import xlsxwriter
from pydantic import BaseModel, Field

from app.config import settings
from app.core.block_contract import BlockDefinition, ColumnSpec, quote_ident
from app.core.query_engine import (
    ColumnFilter,
    QueryValidationError,
    SortSpec,
    TableQueryRequest,
    query_engine,
)

# Excel OOXML hard specification limits
EXCEL_MAX_DATA_ROWS = 1_048_575
EXCEL_MAX_HYPERLINKS = 65_530
EXCEL_MAX_URL_LENGTH = 2_079
EXCEL_MAX_CELL_CHARS = 32_767

EXPORT_FETCH_BATCH_SIZE = 5_000
LOCAL_PHONE_7_RE = re.compile(r"^\d{7}$")
SHEET_INVALID_CHARS_RE = re.compile(r"[\[\]:*?/\\]")
FILENAME_INVALID_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
XLSX_HEADER_BG_COLOR = "#F1F5F9"
XLSX_HEADER_FONT_COLOR = "#0F172A"
XLSX_EDITABLE_HEADER_BG_COLOR = "#DCFCE7"
XLSX_EDITABLE_HEADER_FONT_COLOR = "#14532D"

_XLSX_EXPORT_SEMAPHORES: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, tuple[int, asyncio.Semaphore]
] = weakref.WeakKeyDictionary()


def get_xlsx_export_semaphore() -> asyncio.Semaphore:
    """Return a per-event-loop semaphore bounding concurrent heavy XLSX exports."""
    loop = asyncio.get_running_loop()
    limit = max(1, int(settings.oss_xlsx_export_max_concurrency))
    entry = _XLSX_EXPORT_SEMAPHORES.get(loop)
    if entry is None or entry[0] != limit:
        sem = asyncio.Semaphore(limit)
        _XLSX_EXPORT_SEMAPHORES[loop] = (limit, sem)
        return sem
    return entry[1]


class TableExportRequest(BaseModel):
    view: str | None = None
    global_search: str | None = None
    filters: dict[str, ColumnFilter] = Field(default_factory=dict)
    custom_filters: dict[str, Any] = Field(default_factory=dict)
    sort: SortSpec | None = None


def _sanitize_sheet_name(title: str) -> str:
    cleaned = SHEET_INVALID_CHARS_RE.sub(" ", title).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return (cleaned or "Export")[:31]


def _build_export_filenames(block: BlockDefinition) -> tuple[str, str]:
    """Return (ascii_fallback_filename, utf8_filename) with UTC timestamp."""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M")
    ascii_name = f"{block.id}_{ts}.xlsx"
    pretty_base = FILENAME_INVALID_CHARS_RE.sub("_", block.title).strip(" ._") or block.id
    utf8_name = f"{pretty_base}_{ts}.xlsx"
    return ascii_name, utf8_name


def _estimate_column_width(col: ColumnSpec) -> float:
    px = col.width or col.min_width or 110
    if col.width is None:
        # Unbounded text columns (e.g. operator, GAR territory, AS org) need generous readable width in Excel
        px = max(px, 240)
    # Approximate Excel character width from CSS pixel width + header label room
    est = max(px / 7.2, len(col.label) + 4)
    return round(min(max(est, 8.0), 48.0), 1)


def _format_phone_local_7(val: Any) -> str:
    text = str(val).strip()
    if LOCAL_PHONE_7_RE.match(text):
        return f"{text[:3]}-{text[3:5]}-{text[5:7]}"
    return text


def _build_link_url(raw_val: Any, template: str) -> str | None:
    text = str(raw_val).strip()
    if not text:
        return None
    href = template.replace("{value}", quote(text, safe=""))
    if not (href.startswith("https://") or href.startswith("http://")):
        return None
    return href


def _format_count_ru(n: int) -> str:
    return f"{n:,}".replace(",", " ")


async def export_block_to_xlsx(
    pool: asyncpg.Pool,
    block: BlockDefinition,
    req: TableExportRequest,
) -> tuple[Path, str, str, int]:
    """Stream filtered & sorted block rows into a bordered XLSX temp file.

    Returns (temp_file_path, ascii_filename, utf8_filename, exported_row_count).
    Caller is responsible for deleting temp_file_path after sending the response.
    """
    if not block.export_xlsx_enabled:
        raise QueryValidationError(f"Экспорт XLSX отключен для раздела «{block.title}»")

    col_map = block.column_map()
    sort_col_key = req.sort.column if req.sort else (block.default_sort_column or block.pk_column)
    sort_dir = req.sort.direction if req.sort else block.default_sort_dir

    if sort_col_key != block.pk_column:
        sort_col = col_map.get(sort_col_key)
        if sort_col is None or not sort_col.sortable:
            raise QueryValidationError(f"Column '{sort_col_key}' is not sortable in block '{block.id}'")

    where_sql, params = query_engine._build_where(
        block,
        req.global_search,
        req.filters,
        req.custom_filters,
    )
    scope_where_sql, scope_params = query_engine._build_scope_where(block, req.custom_filters)
    is_unfiltered_scope = where_sql == scope_where_sql and params == scope_params

    max_rows = min(max(int(settings.oss_xlsx_export_max_rows), 1), EXCEL_MAX_DATA_ROWS)
    export_timeout = max(float(settings.oss_xlsx_export_timeout_seconds), 30.0)

    async with get_xlsx_export_semaphore():
        # Check exact row count first (using cached counts when available) to fail fast on huge unfiltered exports
        count_probe_req = TableQueryRequest(
            view=req.view,
            global_search=req.global_search,
            filters=req.filters,
            custom_filters=req.custom_filters,
            sort=req.sort,
            offset=0,
            limit=1,
        )
        async with pool.acquire() as conn:
            state_row = await conn.fetchrow(
                "SELECT data_version, row_count_estimate FROM core.block_state WHERE block_id = $1",
                block.id,
            )
            raw_version = state_row.get("data_version") if state_row else None
            data_version = int(raw_version) if raw_version is not None else 0
            raw_est = state_row.get("row_count_estimate") if state_row else None
            cached_total = int(raw_est) if raw_est else 0
            use_cached = (
                block.use_cached_total_count
                and cached_total > 0
                and block.scope_where_builder is None
            )

            if is_unfiltered_scope and block.scoped_total_count_loader is not None:
                scoped_total = await query_engine.get_scoped_total_count(
                    pool,
                    conn,
                    block,
                    req.custom_filters,
                    data_version,
                )
                if scoped_total is not None:
                    total_to_export = scoped_total
                else:
                    total_to_export = int(
                        await conn.fetchval(
                            f"SELECT COUNT(*) FROM {block.qualified_table} {where_sql}",
                            *params,
                            timeout=export_timeout,
                        )
                    )
            elif where_sql:
                cached_filtered = await query_engine._try_cached_single_column_count(conn, block, count_probe_req)
                if cached_filtered is not None:
                    total_to_export = cached_filtered
                else:
                    total_to_export = int(
                        await conn.fetchval(
                            f"SELECT COUNT(*) FROM {block.qualified_table} {where_sql}",
                            *params,
                            timeout=export_timeout,
                        )
                    )
            elif use_cached:
                total_to_export = cached_total
            else:
                total_to_export = int(
                    await conn.fetchval(
                        f"SELECT COUNT(*) FROM {block.qualified_table}",
                        timeout=export_timeout,
                    )
                )

        if total_to_export > max_rows:
            raise QueryValidationError(
                f"Слишком много строк для экспорта в XLSX ({_format_count_ru(total_to_export)}). "
                f"Сузьте поисковую выдачу фильтрами (максимум {_format_count_ru(max_rows)} строк)."
            )

        columns = tuple(c for c in block.columns if c.export_xlsx)
        select_sql = ", ".join(quote_ident(c.key) for c in columns)

        dir_sql = "DESC" if sort_dir == "desc" else "ASC"
        pk_ident = quote_ident(block.pk_column)
        effective_sort_col_key = block.sort_column_overrides.get(sort_col_key, sort_col_key)
        sort_ident = quote_ident(effective_sort_col_key)
        if effective_sort_col_key == block.pk_column:
            order_sql = f"ORDER BY {pk_ident} {dir_sql}"
        else:
            order_sql = f"ORDER BY {sort_ident} {dir_sql} NULLS LAST, {pk_ident} ASC"

        limit_param_idx = len(params) + 1
        rows_sql = (
            f"SELECT {select_sql} FROM {block.qualified_table} {where_sql} {order_sql} "
            f"LIMIT ${limit_param_idx}"
        )

        fd, tmp_name = tempfile.mkstemp(prefix=f"oss_export_{block.id}_", suffix=".xlsx")
        os.close(fd)
        tmp_path = Path(tmp_name)

        workbook: xlsxwriter.Workbook | None = None
        try:
            workbook = xlsxwriter.Workbook(
                str(tmp_path),
                {
                    "constant_memory": True,
                    "strings_to_urls": False,
                    "strings_to_numbers": False,
                    "strings_to_formulas": False,
                },
            )
            ws = workbook.add_worksheet(_sanitize_sheet_name(block.title))

            border_props = {"border": 1, "border_color": "#CBD5E1"}
            font_props = {"font_name": "Calibri", "font_size": 10}

            header_formats = []
            cell_formats = []
            link_formats = []

            for col_idx, col in enumerate(columns):
                align = col.effective_align
                ws.set_column(col_idx, col_idx, _estimate_column_width(col))

                header_bg = (
                    XLSX_EDITABLE_HEADER_BG_COLOR
                    if col.import_xlsx_editable
                    else XLSX_HEADER_BG_COLOR
                )
                header_fg = (
                    XLSX_EDITABLE_HEADER_FONT_COLOR
                    if col.import_xlsx_editable
                    else XLSX_HEADER_FONT_COLOR
                )
                header_formats.append(
                    workbook.add_format(
                        {
                            **font_props,
                            **border_props,
                            "bold": True,
                            "font_color": header_fg,
                            "bg_color": header_bg,
                            "align": align,
                            "valign": "vcenter",
                        }
                    )
                )

                cell_spec: dict[str, Any] = {
                    **font_props,
                    **border_props,
                    "align": align,
                    "valign": "vcenter",
                }
                if col.format == "phone_local_7_bold":
                    cell_spec["bold"] = True
                    cell_spec["font_color"] = "#000000"
                elif col.format == "mono_bold":
                    cell_spec["bold"] = True
                    cell_spec["font_color"] = "#000000"
                    if col.type == "text":
                        cell_spec["num_format"] = "@"
                elif col.format == "thousands":
                    cell_spec["num_format"] = "#,##0"
                elif col.format == "decimal_2":
                    cell_spec["num_format"] = "#,##0.00"
                elif col.format == "mono" and col.type == "text":
                    cell_spec["num_format"] = "@"
                elif col.type == "integer":
                    cell_spec["num_format"] = "0"

                cell_formats.append(workbook.add_format(cell_spec))

                if col.link_template:
                    link_formats.append(
                        workbook.add_format(
                            {
                                **font_props,
                                **border_props,
                                "align": align,
                                "valign": "vcenter",
                                "font_color": "#1D4ED8",
                                "underline": 1,
                            }
                        )
                    )
                else:
                    link_formats.append(None)

            # Write styled bordered header row + freeze header
            ws.set_row(0, 20)
            for col_idx, col in enumerate(columns):
                ws.write_string(0, col_idx, col.label, header_formats[col_idx])
            ws.freeze_panes(1, 0)

            col_count = len(columns)
            hyperlink_count = 0
            written_rows = 0

            def write_batch(records: list[asyncpg.Record]) -> None:
                nonlocal written_rows, hyperlink_count
                for rec in records:
                    written_rows += 1
                    r_idx = written_rows
                    for c_idx in range(col_count):
                        col = columns[c_idx]
                        val = rec[c_idx]
                        fmt = cell_formats[c_idx]

                        if val is None:
                            ws.write_blank(r_idx, c_idx, None, fmt)
                            continue

                        if col.format in ("phone_local_7", "phone_local_7_bold"):
                            ws.write_string(r_idx, c_idx, _format_phone_local_7(val), fmt)
                            continue

                        if col.type == "boolean":
                            ws.write_string(r_idx, c_idx, "Да" if val else "Нет", fmt)
                            continue

                        if col.type in ("integer", "number"):
                            if isinstance(val, Decimal):
                                num_val: int | float = float(val)
                            elif isinstance(val, (int, float)):
                                num_val = val
                            else:
                                num_val = float(val)
                            if isinstance(num_val, float) and not math.isfinite(num_val):
                                ws.write_string(r_idx, c_idx, str(val), fmt)
                            else:
                                ws.write_number(r_idx, c_idx, num_val, fmt)
                            continue

                        if col.type == "datetime" and isinstance(val, datetime):
                            dt_display = (
                                val.astimezone(timezone.utc) if val.tzinfo is not None else val
                            )
                            ws.write_string(r_idx, c_idx, dt_display.strftime("%d.%m.%Y %H:%M:%S"), fmt)
                            continue

                        if col.type == "date" and isinstance(val, date):
                            ws.write_string(r_idx, c_idx, val.strftime("%d.%m.%Y"), fmt)
                            continue

                        text = str(val)
                        if not text:
                            ws.write_blank(r_idx, c_idx, None, fmt)
                            continue
                        if len(text) > EXCEL_MAX_CELL_CHARS:
                            text = text[:EXCEL_MAX_CELL_CHARS]

                        if col.link_template and hyperlink_count < EXCEL_MAX_HYPERLINKS:
                            url = _build_link_url(text, col.link_template)
                            lfmt = link_formats[c_idx]
                            if url and len(url) <= EXCEL_MAX_URL_LENGTH and lfmt is not None:
                                ws.write_url(r_idx, c_idx, url, lfmt, string=text)
                                hyperlink_count += 1
                                continue

                        ws.write_string(r_idx, c_idx, text, fmt)

            # Stream rows from PostgreSQL via server-side cursor in bounded batches
            async with pool.acquire() as conn:
                async with conn.transaction(readonly=True):
                    cursor = await conn.cursor(
                        rows_sql,
                        *params,
                        max_rows + 1,
                        timeout=export_timeout,
                    )
                    while True:
                        batch = await cursor.fetch(EXPORT_FETCH_BATCH_SIZE, timeout=export_timeout)
                        if not batch:
                            break
                        if written_rows + len(batch) > max_rows:
                            raise QueryValidationError(
                                f"Слишком много строк для экспорта в XLSX (более {_format_count_ru(max_rows)}). "
                                f"Сузьте поисковую выдачу фильтрами (максимум {_format_count_ru(max_rows)} строк)."
                            )
                        await asyncio.to_thread(write_batch, batch)

            ws.autofilter(0, 0, written_rows, col_count - 1)
            await asyncio.to_thread(workbook.close)
            workbook = None

            ascii_name, utf8_name = _build_export_filenames(block)
            return tmp_path, ascii_name, utf8_name, written_rows
        except BaseException:
            if workbook is not None:
                try:
                    workbook.close()
                except Exception:
                    pass
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
