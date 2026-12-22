from __future__ import annotations

import asyncio
import os
from typing import Any
from urllib.parse import quote

import asyncpg
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from app.auth import Actor, get_current_actor, verify_same_origin
from app.core.query_engine import (
    FacetQueryRequest,
    QueryValidationError,
    TableQueryRequest,
    query_engine,
)
from app.core.xlsx_export import TableExportRequest, export_block_to_xlsx
from app.core.xlsx_import import MAX_XLSX_IMPORT_BYTES, XlsxImportError

router = APIRouter(prefix="/api/blocks", tags=["query"])


XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
QUERY_TIMEOUT_DETAIL = "Запрос выполнялся слишком долго. Попробуйте уточнить фильтры или повторить позже."
EXPORT_TIMEOUT_DETAIL = "Формирование XLSX заняло слишком много времени. Уточните фильтры и повторите."


def _cleanup_temp_file(path_str: str) -> None:
    try:
        os.unlink(path_str)
    except OSError:
        pass


@router.post("/{block_id}/rows")
async def query_block_rows(
    block_id: str,
    body: TableQueryRequest,
    request: Request,
    _actor: Actor = Depends(get_current_actor),
) -> dict[str, Any]:
    verify_same_origin(request)
    reg = request.app.state.registry
    block = reg.get(block_id)
    if block is None:
        raise HTTPException(status_code=404, detail=f"Block '{block_id}' not found")

    pool = request.app.state.db.require_pool()
    try:
        effective_block, _view = await block.resolve_effective(pool, body.view)
        return await query_engine.query_rows(pool, effective_block, body)
    except (QueryValidationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (asyncio.TimeoutError, TimeoutError, asyncpg.QueryCanceledError) as exc:
        raise HTTPException(status_code=504, detail=QUERY_TIMEOUT_DETAIL) from exc


@router.post("/{block_id}/export/xlsx")
async def export_block_xlsx(
    block_id: str,
    body: TableExportRequest,
    request: Request,
    _actor: Actor = Depends(get_current_actor),
) -> FileResponse:
    verify_same_origin(request)
    reg = request.app.state.registry
    block = reg.get(block_id)
    if block is None:
        raise HTTPException(status_code=404, detail=f"Block '{block_id}' not found")

    pool = request.app.state.db.require_pool()
    try:
        effective_block, _view = await block.resolve_effective(pool, body.view)
        if block.custom_xlsx_exporter is not None:
            tmp_path, ascii_name, utf8_name, row_count = await block.custom_xlsx_exporter(
                pool, block, body
            )
        else:
            tmp_path, ascii_name, utf8_name, row_count = await export_block_to_xlsx(
                pool, effective_block, body
            )
    except (QueryValidationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (asyncio.TimeoutError, TimeoutError, asyncpg.QueryCanceledError) as exc:
        raise HTTPException(status_code=504, detail=EXPORT_TIMEOUT_DETAIL) from exc

    disposition = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(utf8_name)}"
    return FileResponse(
        path=str(tmp_path),
        media_type=XLSX_MEDIA_TYPE,
        headers={
            "Content-Disposition": disposition,
            "X-Export-Row-Count": str(row_count),
        },
        background=BackgroundTask(_cleanup_temp_file, str(tmp_path)),
    )


@router.post("/{block_id}/import/xlsx")
async def import_block_xlsx(
    block_id: str,
    request: Request,
    file: UploadFile = File(...),
    mode: str = Form(default=""),
    _actor: Actor = Depends(get_current_actor),
) -> dict[str, Any]:
    verify_same_origin(request)
    reg = request.app.state.registry
    block = reg.get(block_id)
    if block is None:
        raise HTTPException(status_code=404, detail=f"Block '{block_id}' not found")

    if not block.import_xlsx_enabled or block.import_xlsx_handler is None:
        raise HTTPException(
            status_code=400,
            detail=f"Импорт XLSX не поддерживается для раздела «{block.title}».",
        )

    filename = (file.filename or "").strip()
    if filename and not filename.lower().endswith(".xlsx"):
        raise HTTPException(
            status_code=400,
            detail="Поддерживаются только файлы Excel в формате .xlsx.",
        )

    allowed_modes = [m_id for m_id, _lbl in block.import_xlsx_modes]
    resolved_mode = mode.strip()
    if not resolved_mode:
        resolved_mode = allowed_modes[0] if allowed_modes else "replace"
    elif allowed_modes and resolved_mode not in allowed_modes:
        raise HTTPException(
            status_code=400,
            detail=f"Недопустимый режим импорта: {resolved_mode!r}.",
        )

    chunks: list[bytes] = []
    total_size = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total_size += len(chunk)
        if total_size > MAX_XLSX_IMPORT_BYTES:
            raise HTTPException(
                status_code=413,
                detail="Файл слишком большой (максимум 25 МБ).",
            )
        chunks.append(chunk)
    raw_bytes = b"".join(chunks)

    db = request.app.state.db
    pool = db.require_pool()
    try:
        result = await block.import_xlsx_handler(pool, block, raw_bytes, resolved_mode)
    except (XlsxImportError, QueryValidationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (asyncio.TimeoutError, TimeoutError, asyncpg.QueryCanceledError) as exc:
        raise HTTPException(status_code=504, detail=QUERY_TIMEOUT_DETAIL) from exc

    row_count = result.get("row_count")
    await db.bump_block_version(
        block.id,
        sync_status="ok",
        row_count_estimate=int(row_count) if isinstance(row_count, int) else None,
        last_error=None,
    )
    return {"status": "ok", "mode": resolved_mode, **result}


@router.post("/{block_id}/facets/{column_key}")
async def query_column_facets(
    block_id: str,
    column_key: str,
    body: FacetQueryRequest,
    request: Request,
    _actor: Actor = Depends(get_current_actor),
) -> dict[str, Any]:
    verify_same_origin(request)
    reg = request.app.state.registry
    block = reg.get(block_id)
    if block is None:
        raise HTTPException(status_code=404, detail=f"Block '{block_id}' not found")

    pool = request.app.state.db.require_pool()
    try:
        effective_block, _view = await block.resolve_effective(pool, body.view)
        return await query_engine.query_facets(pool, effective_block, column_key, body)
    except (QueryValidationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (asyncio.TimeoutError, TimeoutError, asyncpg.QueryCanceledError) as exc:
        raise HTTPException(status_code=504, detail=QUERY_TIMEOUT_DETAIL) from exc
