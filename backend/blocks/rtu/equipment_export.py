from __future__ import annotations

import asyncio
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

import asyncpg
import xlsxwriter

from app.config import settings
from app.core.block_contract import BlockDefinition
from app.core.query_engine import QueryValidationError
from app.core.xlsx_export import TableExportRequest, export_block_to_xlsx, get_xlsx_export_semaphore


def _has_active_filters(req: TableExportRequest) -> bool:
    if req.global_search and req.global_search.strip():
        return True
    if any(flt.is_active() for flt in req.filters.values()):
        return True
    for v in req.custom_filters.values():
        if v is None or v is False:
            continue
        if isinstance(v, (list, tuple, set, dict)) and not v:
            continue
        if str(v).strip() != "":
            return True
    return False


# Sheet definitions matching the exact structure of the reference XLSX workbook:
# 1. Группы (ID, Название)
# 2. Оконечное оборудование (19 columns)
# 3. Шлюзы (14 columns)
_GROUPS_SHEET_COLS: tuple[tuple[str, str, str, float], ...] = (
    ("id", "ID", "integer", 10.0),
    ("name", "Название", "text", 34.0),
)

_TERMINALS_SHEET_COLS: tuple[tuple[str, str, str, float], ...] = (
    ("name", "Название", "text", 30.0),
    ("description", "Описание", "text", 28.0),
    ("endpoint_number", "Номер оконечного оборудования", "text", 18.0),
    ("src_enable", "Инициирующее устройство", "boolean", 14.0),
    ("dst_enable", "Терминирующее устройство", "boolean", 14.0),
    ("reg_enable", "Регистрация", "boolean", 14.0),
    ("reg_zone", "Зона", "text", 12.0),
    ("src_address_list", "ИНИЦ. список адресов", "text", 26.0),
    ("src_port", "ИНИЦ. порт", "integer", 12.0),
    ("src_zone", "ИНИЦ. зона", "text", 12.0),
    ("src_capacity", "ИНИЦ. емкость", "integer", 14.0),
    ("incoming_groups", "Входящие группы", "text", 28.0),
    ("dst_address_list", "ТЕРМ. список адресов", "text", 26.0),
    ("dst_port", "ТЕРМ. порт", "integer", 12.0),
    ("dst_zone", "ТЕРМ. зона", "text", 12.0),
    ("dst_capacity", "ТЕРМ. емкость", "integer", 14.0),
    ("reg_login", "Регистрационное имя", "text", 18.0),
    ("reg_password", "Регистрационный пароль", "text", 20.0),
    ("reg_address_list", "Список разрешенных адресов для регистрации", "text", 36.0),
)

_GATEWAYS_SHEET_COLS: tuple[tuple[str, str, str, float], ...] = (
    ("name", "Название", "text", 32.0),
    ("description", "Описание", "text", 36.0),
    ("src_enable", "Инициирующее устройство", "boolean", 14.0),
    ("dst_enable", "Терминирующее устройство", "boolean", 14.0),
    ("protocol", "Протокол сигнализации", "text", 16.0),
    ("src_address_list", "ИНИЦ. список адресов", "text", 26.0),
    ("src_port", "ИНИЦ. порт", "integer", 12.0),
    ("src_zone", "ИНИЦ. зона", "text", 12.0),
    ("src_capacity", "ИНИЦ. емкость", "integer", 14.0),
    ("incoming_groups", "Входящие группы", "text", 24.0),
    ("dst_address_list", "ТЕРМ. список адресов", "text", 26.0),
    ("dst_port", "ТЕРМ. порт", "integer", 12.0),
    ("dst_zone", "ТЕРМ. зона", "text", 12.0),
    ("dst_capacity", "ТЕРМ. емкость", "integer", 14.0),
)


def _write_sheet(
    workbook: xlsxwriter.Workbook,
    sheet_name: str,
    col_defs: Sequence[tuple[str, str, str, float]],
    records: Sequence[asyncpg.Record],
) -> int:
    ws = workbook.add_worksheet(sheet_name)
    border_props = {"border": 1, "border_color": "#CBD5E1"}
    font_props = {"font_name": "Calibri", "font_size": 10}

    header_formats = []
    cell_formats = []

    for col_idx, (_key, _label, col_type, width) in enumerate(col_defs):
        align = "right" if col_type == "integer" else ("center" if col_type == "boolean" else "left")
        ws.set_column(col_idx, col_idx, width)
        header_formats.append(
            workbook.add_format(
                {
                    **font_props,
                    **border_props,
                    "bold": True,
                    "font_color": "#0F172A",
                    "bg_color": "#F1F5F9",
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
        if col_type == "integer":
            cell_spec["num_format"] = "0"
        elif _key == "endpoint_number":
            cell_spec["bold"] = True
            cell_spec["font_color"] = "#000000"
            cell_spec["num_format"] = "@"
        cell_formats.append(workbook.add_format(cell_spec))

    ws.set_row(0, 20)
    for col_idx, (_key, label, _col_type, _width) in enumerate(col_defs):
        ws.write_string(0, col_idx, label, header_formats[col_idx])
    ws.freeze_panes(1, 0)

    written = 0
    for rec in records:
        written += 1
        for col_idx, (key, _label, col_type, _width) in enumerate(col_defs):
            val = rec[key]
            fmt = cell_formats[col_idx]
            if val is None:
                ws.write_blank(written, col_idx, None, fmt)
            elif col_type == "boolean":
                ws.write_string(written, col_idx, "Да" if val else "Нет", fmt)
            elif col_type == "integer":
                ws.write_number(written, col_idx, int(val), fmt)
            else:
                text = str(val)
                if text:
                    ws.write_string(written, col_idx, text, fmt)
                else:
                    ws.write_blank(written, col_idx, None, fmt)

    ws.autofilter(0, 0, written, len(col_defs) - 1)
    return written


async def export_rtu_equipment_xlsx(
    pool: asyncpg.Pool,
    block: BlockDefinition,
    req: TableExportRequest,
) -> tuple[Path, str, str, int]:
    """Export RTU equipment to XLSX.

    - Without active filters/search: generates the full 3-sheet workbook matching the reference
      XLSX structure (`Группы`, `Оконечное оборудование`, `Шлюзы`).
    - With active filters/search: exports the currently selected filtered view via standard exporter.
    """
    if not block.export_xlsx_enabled:
        raise QueryValidationError(f"Экспорт XLSX отключен для раздела «{block.title}»")

    if _has_active_filters(req):
        effective_block, _selected = await block.resolve_effective(pool, req.view)
        return await export_block_to_xlsx(pool, effective_block, req)

    export_timeout = max(float(settings.oss_xlsx_export_timeout_seconds), 30.0)
    async with get_xlsx_export_semaphore():
        async with pool.acquire() as conn:
            async with conn.transaction(readonly=True):
                group_rows = await conn.fetch(
                    "SELECT id, name FROM block_rtu.incoming_groups ORDER BY id ASC",
                    timeout=export_timeout,
                )
                terminal_rows = await conn.fetch(
                    """
                    SELECT
                        name, description, endpoint_number, src_enable, dst_enable, reg_enable,
                        reg_zone, src_address_list, src_port, src_zone, src_capacity,
                        incoming_groups, dst_address_list, dst_port, dst_zone, dst_capacity,
                        reg_login, reg_password, reg_address_list
                    FROM block_rtu.equipment
                    WHERE equipment_type_code = 6
                    ORDER BY name ASC, id ASC
                    """,
                    timeout=export_timeout,
                )
                gateway_rows = await conn.fetch(
                    """
                    SELECT
                        name, description, src_enable, dst_enable, protocol,
                        src_address_list, src_port, src_zone, src_capacity,
                        incoming_groups, dst_address_list, dst_port, dst_zone, dst_capacity
                    FROM block_rtu.equipment
                    WHERE equipment_type_code = 1
                    ORDER BY name ASC, id ASC
                    """,
                    timeout=export_timeout,
                )

        fd, tmp_name = tempfile.mkstemp(prefix="oss_export_rtu_equipment_", suffix=".xlsx")
        os.close(fd)
        tmp_path = Path(tmp_name)

        def _build_workbook() -> int:
            wb = xlsxwriter.Workbook(
                str(tmp_path),
                {
                    "constant_memory": True,
                    "strings_to_urls": False,
                    "strings_to_numbers": False,
                    "strings_to_formulas": False,
                },
            )
            try:
                n_groups = _write_sheet(wb, "Группы", _GROUPS_SHEET_COLS, group_rows)
                n_terms = _write_sheet(wb, "Оконечное оборудование", _TERMINALS_SHEET_COLS, terminal_rows)
                n_gws = _write_sheet(wb, "Шлюзы", _GATEWAYS_SHEET_COLS, gateway_rows)
                return n_groups + n_terms + n_gws
            finally:
                wb.close()

        try:
            total_rows = await asyncio.to_thread(_build_workbook)
        except BaseException:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M")
    return tmp_path, f"rtu_equipment_{ts}.xlsx", f"Оборудование_РТУ_{ts}.xlsx", total_rows
