from __future__ import annotations

import asyncio
import gzip
import io
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.auth import Actor, get_current_actor, verify_same_origin
from app.config import settings
from blocks.smg_syslog.archive import (
    extract_matching_lines_from_archive_sync,
    iter_archive_raw_chunks,
    resolve_archive_file_path,
    sanitize_node_dir_name,
)
from blocks.smg_syslog.config import (
    load_antifraud_servers_by_ip,
    normalize_radius_server_ip,
)
from blocks.smg_syslog.parser import (
    floor_ten_minute_slot,
    normalize_unique_tag,
    summarize_antifraud_exchange,
)

router = APIRouter(prefix="/api/smg-syslog", tags=["smg-syslog"])


def _archive_root() -> Path:
    return Path(settings.oss_syslog_archive_dir)


def _format_iso(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.isoformat()
    return str(val)


def _decode_json_list(val: Any) -> list[dict[str, Any]]:
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        try:
            parsed = json.loads(val)
            return parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []
    return []


def _build_download_headers(ascii_name: str, utf8_name: str) -> dict[str, str]:
    disposition = f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(utf8_name)}'
    return {"Content-Disposition": disposition}


@router.get("/archives/tree")
async def get_syslog_archives_tree(
    request: Request,
    node_key: str | None = Query(default=None),
    year: int | None = Query(default=None, ge=2000, le=2100),
    month: int | None = Query(default=None, ge=1, le=12),
    day: int | None = Query(default=None, ge=1, le=31),
    hour: int | None = Query(default=None, ge=0, le=23),
    _actor: Actor = Depends(get_current_actor),
) -> dict[str, Any]:
    """Return hierarchical SMG Syslog archive catalog: Node -> Year -> Month -> Day -> Hour -> 10-min Blocks."""
    verify_same_origin(request)
    pool = request.app.state.db.require_pool()

    async with pool.acquire() as conn:
        has_archives = await conn.fetchval(
            "SELECT to_regclass('block_smg_syslog.archive_blocks') IS NOT NULL"
        )
        has_sources = await conn.fetchval(
            "SELECT to_regclass('block_smg_cdr.sources') IS NOT NULL"
        )
        if not has_archives:
            return {
                "nodes": [],
                "selected": {
                    "node_key": None,
                    "year": None,
                    "month": None,
                    "day": None,
                    "hour": None,
                },
                "years": [],
                "months": [],
                "days": [],
                "hours": [],
                "blocks": [],
            }

        # Build node list strictly from configured SMG gateways in Settings (`block_smg_cdr.sources`)
        agg_rows = await conn.fetch(
            """
            SELECT
                node_key,
                COUNT(*)::bigint AS block_count,
                COALESCE(SUM(line_count), 0)::bigint AS total_lines,
                COALESCE(SUM(raw_bytes), 0)::bigint AS total_raw_bytes,
                COALESCE(SUM(COALESCE(compressed_bytes, raw_bytes)), 0)::bigint AS total_disk_bytes,
                BOOL_OR(is_active) AS has_active,
                MAX(last_received_at) AS last_received_at
            FROM block_smg_syslog.archive_blocks_view
            GROUP BY node_key
            """
        )
        agg_by_key = {str(r["node_key"]): r for r in agg_rows}

        nodes: list[dict[str, Any]] = []
        if has_sources:
            src_rows = await conn.fetch(
                """
                SELECT source_marker, node_name, address, timezone
                FROM block_smg_cdr.sources
                ORDER BY sort_order ASC, node_name ASC
                """
            )
            for s in src_rows:
                mk = str(s["source_marker"])
                agg = agg_by_key.get(mk)
                nodes.append(
                    {
                        "node_key": mk,
                        "source_marker": mk,
                        "node_name": str(s["node_name"]),
                        "address": str(s["address"]),
                        "timezone": str(s["timezone"]),
                        "is_configured": True,
                        "block_count": int(agg["block_count"]) if agg else 0,
                        "total_lines": int(agg["total_lines"]) if agg else 0,
                        "total_raw_bytes": int(agg["total_raw_bytes"]) if agg else 0,
                        "total_disk_bytes": int(agg["total_disk_bytes"]) if agg else 0,
                        "has_active": bool(agg["has_active"]) if agg else False,
                        "last_received_at": _format_iso(agg["last_received_at"]) if agg else None,
                    }
                )

        # Auto-select node_key if omitted
        selected_node = node_key.strip() if node_key and node_key.strip() else None
        valid_node_keys = {n["node_key"] for n in nodes}
        if selected_node not in valid_node_keys:
            with_data = next((n["node_key"] for n in nodes if n["block_count"] > 0), None)
            selected_node = with_data or (nodes[0]["node_key"] if nodes else None)

        if not selected_node:
            return {
                "nodes": nodes,
                "selected": {
                    "node_key": None,
                    "year": None,
                    "month": None,
                    "day": None,
                    "hour": None,
                },
                "years": [],
                "months": [],
                "days": [],
                "hours": [],
                "blocks": [],
            }

        year_rows = await conn.fetch(
            """
            SELECT
                slot_year AS value,
                COUNT(*)::bigint AS block_count,
                COALESCE(SUM(line_count), 0)::bigint AS line_count,
                COALESCE(SUM(COALESCE(compressed_bytes, raw_bytes)), 0)::bigint AS disk_bytes,
                BOOL_OR(is_active) AS has_active
            FROM block_smg_syslog.archive_blocks
            WHERE node_key = $1
            GROUP BY slot_year
            ORDER BY slot_year DESC
            """,
            selected_node,
        )
        years = [
            {
                "value": int(r["value"]),
                "block_count": int(r["block_count"]),
                "line_count": int(r["line_count"]),
                "disk_bytes": int(r["disk_bytes"]),
                "has_active": bool(r["has_active"]),
            }
            for r in year_rows
        ]
        selected_year = year if any(y["value"] == year for y in years) else (years[0]["value"] if years else None)

        months: list[dict[str, Any]] = []
        selected_month: int | None = None
        if selected_year is not None:
            month_rows = await conn.fetch(
                """
                SELECT
                    slot_month AS value,
                    COUNT(*)::bigint AS block_count,
                    COALESCE(SUM(line_count), 0)::bigint AS line_count,
                    COALESCE(SUM(COALESCE(compressed_bytes, raw_bytes)), 0)::bigint AS disk_bytes,
                    BOOL_OR(is_active) AS has_active
                FROM block_smg_syslog.archive_blocks
                WHERE node_key = $1 AND slot_year = $2
                GROUP BY slot_month
                ORDER BY slot_month DESC
                """,
                selected_node,
                selected_year,
            )
            months = [
                {
                    "value": int(r["value"]),
                    "block_count": int(r["block_count"]),
                    "line_count": int(r["line_count"]),
                    "disk_bytes": int(r["disk_bytes"]),
                    "has_active": bool(r["has_active"]),
                }
                for r in month_rows
            ]
            selected_month = (
                month if any(m["value"] == month for m in months) else (months[0]["value"] if months else None)
            )

        days: list[dict[str, Any]] = []
        selected_day: int | None = None
        if selected_year is not None and selected_month is not None:
            day_rows = await conn.fetch(
                """
                SELECT
                    slot_day AS value,
                    COUNT(*)::bigint AS block_count,
                    COALESCE(SUM(line_count), 0)::bigint AS line_count,
                    COALESCE(SUM(COALESCE(compressed_bytes, raw_bytes)), 0)::bigint AS disk_bytes,
                    BOOL_OR(is_active) AS has_active
                FROM block_smg_syslog.archive_blocks
                WHERE node_key = $1 AND slot_year = $2 AND slot_month = $3
                GROUP BY slot_day
                ORDER BY slot_day DESC
                """,
                selected_node,
                selected_year,
                selected_month,
            )
            days = [
                {
                    "value": int(r["value"]),
                    "block_count": int(r["block_count"]),
                    "line_count": int(r["line_count"]),
                    "disk_bytes": int(r["disk_bytes"]),
                    "has_active": bool(r["has_active"]),
                }
                for r in day_rows
            ]
            selected_day = (
                day if any(d["value"] == day for d in days) else (days[0]["value"] if days else None)
            )

        hours: list[dict[str, Any]] = []
        selected_hour: int | None = None
        if selected_year is not None and selected_month is not None and selected_day is not None:
            hour_rows = await conn.fetch(
                """
                SELECT
                    slot_hour AS value,
                    COUNT(*)::bigint AS block_count,
                    COALESCE(SUM(line_count), 0)::bigint AS line_count,
                    COALESCE(SUM(COALESCE(compressed_bytes, raw_bytes)), 0)::bigint AS disk_bytes,
                    BOOL_OR(is_active) AS has_active
                FROM block_smg_syslog.archive_blocks
                WHERE node_key = $1 AND slot_year = $2 AND slot_month = $3 AND slot_day = $4
                GROUP BY slot_hour
                ORDER BY slot_hour DESC
                """,
                selected_node,
                selected_year,
                selected_month,
                selected_day,
            )
            hours = [
                {
                    "value": int(r["value"]),
                    "block_count": int(r["block_count"]),
                    "line_count": int(r["line_count"]),
                    "disk_bytes": int(r["disk_bytes"]),
                    "has_active": bool(r["has_active"]),
                }
                for r in hour_rows
            ]
            selected_hour = (
                hour if any(h["value"] == hour for h in hours) else (hours[0]["value"] if hours else None)
            )

        blocks: list[dict[str, Any]] = []
        if (
            selected_year is not None
            and selected_month is not None
            and selected_day is not None
            and selected_hour is not None
        ):
            block_rows = await conn.fetch(
                """
                SELECT
                    id,
                    node_key,
                    source_marker,
                    node_name,
                    source_timezone,
                    remote_ip,
                    slot_local_start,
                    slot_year,
                    slot_month,
                    slot_day,
                    slot_hour,
                    slot_minute,
                    rel_path,
                    is_active,
                    is_compressed,
                    line_count,
                    raw_bytes,
                    compressed_bytes,
                    sha256,
                    first_received_at,
                    last_received_at,
                    closed_at
                FROM block_smg_syslog.archive_blocks_view
                WHERE node_key = $1
                  AND slot_year = $2
                  AND slot_month = $3
                  AND slot_day = $4
                  AND slot_hour = $5
                ORDER BY slot_minute ASC
                """,
                selected_node,
                selected_year,
                selected_month,
                selected_day,
                selected_hour,
            )
            for b in block_rows:
                slot_dt: datetime = b["slot_local_start"]
                end_dt = slot_dt + timedelta(minutes=10)
                blocks.append(
                    {
                        "id": int(b["id"]),
                        "node_key": str(b["node_key"]),
                        "source_marker": b["source_marker"],
                        "node_name": str(b["node_name"]),
                        "source_timezone": str(b["source_timezone"]),
                        "remote_ip": str(b["remote_ip"]),
                        "slot_local_start": slot_dt.isoformat(),
                        "interval_label": f"{slot_dt.strftime('%H:%M')}–{end_dt.strftime('%H:%M')}",
                        "slot_minute": int(b["slot_minute"]),
                        "rel_path": str(b["rel_path"]),
                        "is_active": bool(b["is_active"]),
                        "is_compressed": bool(b["is_compressed"]),
                        "line_count": int(b["line_count"]),
                        "raw_bytes": int(b["raw_bytes"]),
                        "compressed_bytes": int(b["compressed_bytes"]) if b["compressed_bytes"] is not None else None,
                        "sha256": b["sha256"],
                        "first_received_at": _format_iso(b["first_received_at"]),
                        "last_received_at": _format_iso(b["last_received_at"]),
                        "closed_at": _format_iso(b["closed_at"]),
                    }
                )

    return {
        "nodes": nodes,
        "selected": {
            "node_key": selected_node,
            "year": selected_year,
            "month": selected_month,
            "day": selected_day,
            "hour": selected_hour,
        },
        "years": years,
        "months": months,
        "days": days,
        "hours": hours,
        "blocks": blocks,
    }


@router.get("/archives/blocks/{block_id}/download")
async def download_syslog_archive_block(
    block_id: int,
    request: Request,
    format: str = Query(default="auto", pattern="^(auto|gz|log)$"),
    _actor: Actor = Depends(get_current_actor),
) -> StreamingResponse:
    """Stream one 10-minute Syslog block (`.log` active or `.log.gz` / unpacked `.log`)."""
    verify_same_origin(request)
    pool = request.app.state.db.require_pool()

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT id, node_key, node_name, slot_local_start, rel_path, is_active, is_compressed
            FROM block_smg_syslog.archive_blocks_view
            WHERE id = $1
            """,
            block_id,
        )
    if row is None:
        raise HTTPException(status_code=404, detail="Архивный блок Syslog не найден.")

    root = _archive_root()
    rel_path = str(row["rel_path"])
    try:
        file_path = resolve_archive_file_path(root, rel_path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Handle race where file just rotated from .log -> .log.gz between DB read and open
    if not file_path.is_file() and not rel_path.endswith(".gz"):
        gz_alt = file_path.with_name(file_path.name + ".gz")
        if gz_alt.is_file():
            file_path = gz_alt

    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="Файл архивного блока Syslog отсутствует на диске.")

    is_gz_on_disk = file_path.name.endswith(".gz")
    slot_dt: datetime = row["slot_local_start"]
    base_slug = sanitize_node_dir_name(str(row["node_key"]))
    stamp = slot_dt.strftime("%Y-%m-%d_%H-%M")

    if format == "log" and is_gz_on_disk:
        out_name = f"syslog_{base_slug}_{stamp}.log"
        media_type = "text/plain; charset=utf-8"
        stream_iter = iter_archive_raw_chunks(file_path, decompress=True)
    elif format == "gz" and not is_gz_on_disk:
        out_name = f"syslog_{base_slug}_{stamp}.log.gz"
        media_type = "application/gzip"

        def _gzip_active_iter() -> Iterator[bytes]:
            buf = io.BytesIO()
            with gzip.GzipFile(filename=f"syslog_{base_slug}_{stamp}.log", mode="wb", fileobj=buf, compresslevel=6) as gz:
                with file_path.open("rb") as fh:
                    while True:
                        chunk = fh.read(65536)
                        if not chunk:
                            break
                        gz.write(chunk)
                        if buf.tell() >= 65536:
                            yield buf.getvalue()
                            buf.seek(0)
                            buf.truncate(0)
            leftover = buf.getvalue()
            if leftover:
                yield leftover

        stream_iter = _gzip_active_iter()
    elif is_gz_on_disk:
        out_name = f"syslog_{base_slug}_{stamp}.log.gz"
        media_type = "application/gzip"
        stream_iter = iter_archive_raw_chunks(file_path, decompress=False)
    else:
        out_name = f"syslog_{base_slug}_{stamp}.log"
        media_type = "text/plain; charset=utf-8"
        stream_iter = iter_archive_raw_chunks(file_path, decompress=False)

    return StreamingResponse(
        stream_iter,
        media_type=media_type,
        headers=_build_download_headers(out_name, out_name),
    )


@router.get("/archives/download-range")
async def download_syslog_archive_range(
    request: Request,
    node_key: str = Query(min_length=1, max_length=128),
    year: int = Query(ge=2000, le=2100),
    month: int = Query(ge=1, le=12),
    day: int = Query(ge=1, le=31),
    hour: int | None = Query(default=None, ge=0, le=23),
    format: str = Query(default="gz", pattern="^(gz|log)$"),
    _actor: Actor = Depends(get_current_actor),
) -> StreamingResponse:
    """Stream concatenated 10-minute Syslog archive blocks for an entire hour or day."""
    verify_same_origin(request)
    pool = request.app.state.db.require_pool()

    async with pool.acquire() as conn:
        if hour is not None:
            rows = await conn.fetch(
                """
                SELECT rel_path
                FROM block_smg_syslog.archive_blocks_view
                WHERE node_key = $1 AND slot_year = $2 AND slot_month = $3
                  AND slot_day = $4 AND slot_hour = $5
                ORDER BY slot_local_start ASC
                """,
                node_key.strip(),
                year,
                month,
                day,
                hour,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT rel_path
                FROM block_smg_syslog.archive_blocks_view
                WHERE node_key = $1 AND slot_year = $2 AND slot_month = $3 AND slot_day = $4
                ORDER BY slot_local_start ASC
                """,
                node_key.strip(),
                year,
                month,
                day,
            )

    if not rows:
        raise HTTPException(status_code=404, detail="Нет архивных блоков Syslog за выбранный период.")

    root = _archive_root()
    resolved_paths: list[Path] = []
    for r in rows:
        rel_path = str(r["rel_path"])
        try:
            p = resolve_archive_file_path(root, rel_path)
        except ValueError:
            continue
        if not p.is_file() and not rel_path.endswith(".gz"):
            gz_alt = p.with_name(p.name + ".gz")
            if gz_alt.is_file():
                p = gz_alt
        if p.is_file():
            resolved_paths.append(p)

    if not resolved_paths:
        raise HTTPException(status_code=404, detail="Файлы архивов Syslog за выбранный период отсутствуют на диске.")

    base_slug = sanitize_node_dir_name(node_key)
    period_tag = f"{year:04d}-{month:02d}-{day:02d}" + (f"_{hour:02d}h" if hour is not None else "")
    ext = ".log.gz" if format == "gz" else ".log"
    out_name = f"syslog_{base_slug}_{period_tag}{ext}"

    if format == "log":
        def _concat_plain() -> Iterator[bytes]:
            for p in resolved_paths:
                yield from iter_archive_raw_chunks(p, decompress=True)

        return StreamingResponse(
            _concat_plain(),
            media_type="text/plain; charset=utf-8",
            headers=_build_download_headers(out_name, out_name),
        )

    def _concat_gz() -> Iterator[bytes]:
        # RFC 1952 allows concatenating valid gzip members directly; compress active plain `.log` on the fly
        for p in resolved_paths:
            if p.name.endswith(".gz"):
                yield from iter_archive_raw_chunks(p, decompress=False)
            else:
                buf = io.BytesIO()
                with gzip.GzipFile(filename=p.name, mode="wb", fileobj=buf, compresslevel=6) as gz:
                    with p.open("rb") as fh:
                        while True:
                            chunk = fh.read(65536)
                            if not chunk:
                                break
                            gz.write(chunk)
                            if buf.tell() >= 65536:
                                yield buf.getvalue()
                                buf.seek(0)
                                buf.truncate(0)
                leftover = buf.getvalue()
                if leftover:
                    yield leftover

    return StreamingResponse(
        _concat_gz(),
        media_type="application/gzip",
        headers=_build_download_headers(out_name, out_name),
    )


async def _load_cdr_call_context(
    conn: Any,
    *,
    detail_id: int,
    call_time_str: str | None,
) -> dict[str, Any]:
    """Fetch `cdr_details` + corresponding `raw_cdrs` metadata for one SMG call."""
    detail_row = None
    if call_time_str:
        try:
            parsed_ct = datetime.fromisoformat(call_time_str).replace(tzinfo=None)
        except ValueError:
            parsed_ct = None
        if parsed_ct is not None:
            detail_row = await conn.fetchrow(
                """
                SELECT
                    d.id, d.source_marker, d.call_time, d.record_uid,
                    d.call_date, d.call_hms, d.category, d.call_status,
                    d.a_number, d.a_party, d.b_number, d.b_party,
                    d.redirect_number, d.duration_sec, d.wait_sec,
                    d.in_trunk, d.out_trunk, d.release_code, d.release_side,
                    d.radius_acct_session_id, d.rejecting_radius_server, d.antifraud_status,
                    COALESCE(s.node_name, d.source_marker) AS node_name,
                    COALESCE(s.timezone, 'UTC') AS source_timezone,
                    s.address AS source_address
                FROM block_smg_cdr.cdr_details d
                LEFT JOIN block_smg_cdr.sources s ON s.source_marker = d.source_marker
                WHERE d.id = $1 AND d.call_time = $2
                LIMIT 1
                """,
                detail_id,
                parsed_ct,
            )

    if detail_row is None:
        detail_row = await conn.fetchrow(
            """
            SELECT
                d.id, d.source_marker, d.call_time, d.record_uid,
                d.call_date, d.call_hms, d.category, d.call_status,
                d.a_number, d.a_party, d.b_number, d.b_party,
                d.redirect_number, d.duration_sec, d.wait_sec,
                d.in_trunk, d.out_trunk, d.release_code, d.release_side,
                d.radius_acct_session_id, d.rejecting_radius_server, d.antifraud_status,
                COALESCE(s.node_name, d.source_marker) AS node_name,
                COALESCE(s.timezone, 'UTC') AS source_timezone,
                s.address AS source_address
            FROM block_smg_cdr.cdr_details d
            LEFT JOIN block_smg_cdr.sources s ON s.source_marker = d.source_marker
            WHERE d.id = $1
            ORDER BY d.call_time DESC
            LIMIT 1
            """,
            detail_id,
        )

    if detail_row is None:
        raise HTTPException(status_code=404, detail="Звонок в детализации SMG не найден.")

    raw_row = await conn.fetchrow(
        """
        SELECT
            setup_time, connect_time, disconnect_time,
            incoming_cgpn, outgoing_cgpn, incoming_cdpn, outgoing_cdpn,
            incoming_sip_call_id, outgoing_sip_call_id,
            radius_acct_session_id, global_callref, rejecting_radius_server
        FROM block_smg_cdr.raw_cdrs
        WHERE call_time = $1 AND source_marker = $2 AND record_uid = $3
        LIMIT 1
        """,
        detail_row["call_time"],
        detail_row["source_marker"],
        detail_row["record_uid"],
    )

    radius_sid = (
        (raw_row["radius_acct_session_id"] if raw_row else None)
        or detail_row["radius_acct_session_id"]
    )
    rejecting_srv = (
        (raw_row["rejecting_radius_server"] if raw_row else None)
        or detail_row["rejecting_radius_server"]
    )
    return {
        "detail": detail_row,
        "raw": raw_row,
        "radius_acct_session_id": str(radius_sid).strip() if radius_sid else None,
        "rejecting_radius_server": str(rejecting_srv).strip() if rejecting_srv else None,
    }


@router.get("/antifraud/by-cdr/{detail_id}")
async def get_smg_cdr_antifraud_data(
    detail_id: int,
    request: Request,
    call_time: str | None = Query(default=None),
    _actor: Actor = Depends(get_current_actor),
) -> dict[str, Any]:
    """Return full AntiFraud RADIUS data extracted from SMG Syslog for one `cdr_details` call."""
    verify_same_origin(request)
    pool = request.app.state.db.require_pool()

    async with pool.acquire() as conn:
        ctx = await _load_cdr_call_context(conn, detail_id=detail_id, call_time_str=call_time)
        det = ctx["detail"]
        raw = ctx["raw"]
        radius_sid = ctx["radius_acct_session_id"]
        rejecting_srv = ctx["rejecting_radius_server"]
        source_marker = str(det["source_marker"])
        call_dt: datetime = det["call_time"]
        duration_sec = int(det["duration_sec"] or 0)

        tx_rows: list[Any] = []
        match_method = "none"
        servers_by_ip: dict[str, Any] = {}

        has_af = await conn.fetchval(
            "SELECT to_regclass('block_smg_syslog.antifraud_transactions') IS NOT NULL"
        )
        if has_af:
            servers_by_ip = await load_antifraud_servers_by_ip(conn)

            # 1. Exact 1:1 correlation by `h323_conf_id`, `acct_session_id`, OR normalized `unique_tag`
            if radius_sid:
                norm_tag = normalize_unique_tag(radius_sid)
                if norm_tag:
                    tx_rows = await conn.fetch(
                        """
                        SELECT *
                        FROM block_smg_syslog.antifraud_transactions
                        WHERE h323_conf_id = $1
                           OR acct_session_id = $1
                           OR unique_tag = $2
                        ORDER BY event_time ASC, id ASC
                        """,
                        radius_sid,
                        norm_tag,
                    )
                else:
                    tx_rows = await conn.fetch(
                        """
                        SELECT *
                        FROM block_smg_syslog.antifraud_transactions
                        WHERE h323_conf_id = $1
                           OR acct_session_id = $1
                        ORDER BY event_time ASC, id ASC
                        """,
                        radius_sid,
                    )
                if tx_rows:
                    match_method = "session_id"

            # 2. Fallback correlation by node + narrow time window + CgPN/CdPN
            if not tx_rows:
                win_start = call_dt - timedelta(seconds=10)
                win_end = call_dt + timedelta(seconds=max(30, duration_sec + 15))
                a_nums = [
                    n for n in {
                        det["a_number"],
                        raw["incoming_cgpn"] if raw else None,
                        raw["outgoing_cgpn"] if raw else None,
                    } if n
                ]
                b_nums = [
                    n for n in {
                        det["b_number"],
                        raw["incoming_cdpn"] if raw else None,
                        raw["outgoing_cdpn"] if raw else None,
                    } if n
                ]
                if a_nums and b_nums:
                    tx_rows = await conn.fetch(
                        """
                        SELECT *
                        FROM block_smg_syslog.antifraud_transactions
                        WHERE (source_marker = $1 OR node_key = $1)
                          AND event_time >= $2
                          AND event_time <= $3
                          AND calling_station_id = ANY($4::text[])
                          AND called_station_id = ANY($5::text[])
                        ORDER BY event_time ASC, id ASC
                        LIMIT 20
                        """,
                        source_marker,
                        win_start,
                        win_end,
                        a_nums,
                        b_nums,
                    )
                    if tx_rows:
                        match_method = "time_numbers"

            # 3. Belt-and-suspenders sibling expansion for legacy multi-server rows sharing `(node_key, call_ctx)`
            #    within ±60s (only including rows without a conflicting unique_tag/session_id).
            if tx_rows:
                call_ctxs = sorted({str(r["call_ctx"]) for r in tx_rows if r["call_ctx"]})
                node_keys = sorted({str(r["node_key"]) for r in tx_rows if r["node_key"]})
                if call_ctxs and node_keys:
                    min_ev = min(r["event_time"] for r in tx_rows) - timedelta(seconds=60)
                    max_ev = max(r["event_time"] for r in tx_rows) + timedelta(seconds=60)
                    siblings = await conn.fetch(
                        """
                        SELECT *
                        FROM block_smg_syslog.antifraud_transactions
                        WHERE node_key = ANY($1::text[])
                          AND call_ctx = ANY($2::text[])
                          AND event_time >= $3
                          AND event_time <= $4
                        ORDER BY event_time ASC, id ASC
                        LIMIT 40
                        """,
                        node_keys,
                        call_ctxs,
                        min_ev,
                        max_ev,
                    )
                    base_tag = normalize_unique_tag(radius_sid)
                    seen_ids = {int(r["id"]) for r in tx_rows}
                    merged = list(tx_rows)
                    for sib in siblings:
                        sid_int = int(sib["id"])
                        if sid_int in seen_ids:
                            continue
                        sib_tag = sib.get("unique_tag") or normalize_unique_tag(sib["h323_conf_id"])
                        if base_tag and sib_tag and sib_tag != base_tag:
                            continue
                        seen_ids.add(sid_int)
                        merged.append(sib)
                    merged.sort(key=lambda r: (r["event_time"], int(r["id"])))
                    tx_rows = merged

        # Find corresponding permanent 10-minute archive block(s) covering this call
        slot_start = floor_ten_minute_slot(call_dt)
        slot_candidates = {
            slot_start,
            floor_ten_minute_slot(call_dt - timedelta(minutes=2)),
            floor_ten_minute_slot(call_dt + timedelta(seconds=duration_sec + 120)),
        }
        for tr in tx_rows:
            if tr["slot_local_start"] is not None:
                slot_candidates.add(tr["slot_local_start"])

        archive_blocks: list[dict[str, Any]] = []
        has_archives = await conn.fetchval(
            "SELECT to_regclass('block_smg_syslog.archive_blocks') IS NOT NULL"
        )
        if has_archives:
            arch_rows = await conn.fetch(
                """
                SELECT
                    id, node_key, node_name, source_timezone,
                    slot_local_start, rel_path, is_active, is_compressed,
                    line_count, raw_bytes, compressed_bytes
                FROM block_smg_syslog.archive_blocks_view
                WHERE (source_marker = $1 OR node_key = $1)
                  AND slot_local_start = ANY($2::timestamp[])
                ORDER BY slot_local_start ASC
                """,
                source_marker,
                sorted(slot_candidates),
            )
            for a in arch_rows:
                s_dt: datetime = a["slot_local_start"]
                e_dt = s_dt + timedelta(minutes=10)
                archive_blocks.append(
                    {
                        "id": int(a["id"]),
                        "node_key": str(a["node_key"]),
                        "node_name": str(a["node_name"]),
                        "source_timezone": str(a["source_timezone"]),
                        "slot_local_start": s_dt.isoformat(),
                        "interval_label": f"{s_dt.strftime('%d.%m.%Y %H:%M')}–{e_dt.strftime('%H:%M')}",
                        "is_active": bool(a["is_active"]),
                        "is_compressed": bool(a["is_compressed"]),
                        "line_count": int(a["line_count"]),
                        "raw_bytes": int(a["raw_bytes"]),
                        "compressed_bytes": int(a["compressed_bytes"]) if a["compressed_bytes"] is not None else None,
                    }
                )

    # On failover legs (`Dev -> Prod -> Parking`), Eltex SMG reuses the initial RADIUS packet
    # without re-printing `-- RADIUS. Accs-Request --`. Inherit the primary leg's request attributes
    # transparently for display so failover cards show the exact packet sent without duplicating DB JSONB.
    primary_req_attrs: list[dict[str, Any]] = []
    primary_req_id: str | None = None
    primary_req_type: str | None = None
    primary_in_trunk: str | None = None
    primary_out_trunk: str | None = None
    for tr in tx_rows:
        attrs = _decode_json_list(tr["request_attrs"])
        if attrs and not primary_req_attrs:
            primary_req_attrs = attrs
            primary_req_id = str(tr["request_id"]).strip() if tr["request_id"] else None
        if tr["request_type"] and not primary_req_type:
            primary_req_type = str(tr["request_type"])
        if tr["in_trunk"] and not primary_in_trunk:
            primary_in_trunk = str(tr["in_trunk"])
        if tr["out_trunk"] and not primary_out_trunk:
            primary_out_trunk = str(tr["out_trunk"])

    transactions: list[dict[str, Any]] = []
    for tr in tx_rows:
        srv_ip = normalize_radius_server_ip(tr["radius_server"])
        srv_cfg = servers_by_ip.get(srv_ip) if srv_ip else None
        own_req_attrs = _decode_json_list(tr["request_attrs"])
        inherited_attrs = bool(not own_req_attrs and primary_req_attrs)
        effective_req_attrs = primary_req_attrs if inherited_attrs else own_req_attrs
        transactions.append(
            {
                "id": int(tr["id"]),
                "event_time": _format_iso(tr["event_time"]),
                "received_at": _format_iso(tr["received_at"]),
                "slot_local_start": _format_iso(tr["slot_local_start"]),
                "call_ctx": tr["call_ctx"],
                "request_id": tr["request_id"],
                "packet_kind": str(tr["packet_kind"]),
                "port_name": tr["port_name"],
                "radius_server": tr["radius_server"],
                "radius_server_name": srv_cfg.name if srv_cfg else None,
                "radius_server_role": srv_cfg.role if srv_cfg else None,
                "radius_group": tr["radius_group"],
                "radius_server_idx": tr["radius_server_idx"],
                "request_type": tr["request_type"] or primary_req_type,
                "acct_session_id": tr["acct_session_id"],
                "h323_conf_id": tr["h323_conf_id"],
                "calling_station_id": tr["calling_station_id"],
                "called_station_id": tr["called_station_id"],
                "in_trunk": tr["in_trunk"] or primary_in_trunk,
                "out_trunk": tr["out_trunk"] or primary_out_trunk,
                "reply_status": str(tr["reply_status"]),
                "reply_time_ms": tr["reply_time_ms"],
                "reply_message": tr["reply_message"],
                "release_cause": tr["release_cause"],
                "send_count": int(tr.get("send_count") or 1),
                "attempts": _decode_json_list(tr.get("attempts")),
                "retries_exhausted": bool(tr.get("retries_exhausted")),
                "call_released": bool(tr.get("call_released")),
                "request_attrs": effective_req_attrs,
                "request_attrs_inherited": inherited_attrs,
                "request_attrs_source_request_id": primary_req_id if inherited_attrs else None,
                "reply_attrs": _decode_json_list(tr["reply_attrs"]),
                "raw_lines": str(tr["raw_lines"] or ""),
            }
        )

    summary = summarize_antifraud_exchange(
        tx_rows,
        servers_by_ip,
        rejecting_radius_server=rejecting_srv,
    )
    rej_ip = normalize_radius_server_ip(rejecting_srv)
    rej_cfg = servers_by_ip.get(rej_ip) if rej_ip else None

    return {
        "call": {
            "detail_id": int(det["id"]),
            "source_marker": source_marker,
            "node_name": str(det["node_name"]),
            "source_timezone": str(det["source_timezone"]),
            "call_time": call_dt.isoformat(),
            "call_date": det["call_date"].isoformat() if det["call_date"] else None,
            "call_hms": det["call_hms"],
            "category": det["category"],
            "call_status": det["call_status"],
            "a_number": det["a_number"],
            "a_party": det["a_party"],
            "b_number": det["b_number"],
            "b_party": det["b_party"],
            "redirect_number": det["redirect_number"],
            "duration_sec": duration_sec,
            "wait_sec": det["wait_sec"],
            "in_trunk": det["in_trunk"],
            "out_trunk": det["out_trunk"],
            "release_code": det["release_code"],
            "release_side": det["release_side"],
            "radius_acct_session_id": radius_sid,
            "rejecting_radius_server": rejecting_srv,
            "rejecting_radius_server_name": rej_cfg.name if rej_cfg else None,
            "global_callref": raw["global_callref"] if raw else None,
            "antifraud_status": det["antifraud_status"],
        },
        "match_method": match_method,
        "summary": summary,
        "transactions": transactions,
        "archive_blocks": archive_blocks,
    }


@router.get("/antifraud/by-cdr/{detail_id}/archive-context")
async def get_smg_cdr_archive_context(
    detail_id: int,
    request: Request,
    call_time: str | None = Query(default=None),
    call_ctx: str | None = Query(default=None, max_length=24),
    _actor: Actor = Depends(get_current_actor),
) -> dict[str, Any]:
    """Scan the permanent 10-minute archive block(s) for raw Syslog lines matching this call."""
    verify_same_origin(request)
    pool = request.app.state.db.require_pool()

    async with pool.acquire() as conn:
        ctx = await _load_cdr_call_context(conn, detail_id=detail_id, call_time_str=call_time)
        det = ctx["detail"]
        radius_sid = ctx["radius_acct_session_id"]
        source_marker = str(det["source_marker"])
        call_dt: datetime = det["call_time"]
        duration_sec = int(det["duration_sec"] or 0)

        needles: list[str] = []
        if call_ctx and call_ctx.strip():
            c = call_ctx.strip().lstrip("[").rstrip("]")
            needles.append(f"[{c}]")
        if radius_sid:
            needles.append(radius_sid)
        if not needles:
            if det["a_number"]:
                needles.append(str(det["a_number"]))
            if det["b_number"]:
                needles.append(str(det["b_number"]))

        slot_candidates = sorted(
            {
                floor_ten_minute_slot(call_dt),
                floor_ten_minute_slot(call_dt - timedelta(minutes=2)),
                floor_ten_minute_slot(call_dt + timedelta(seconds=duration_sec + 120)),
            }
        )
        arch_rows = await conn.fetch(
            """
            SELECT rel_path
            FROM block_smg_syslog.archive_blocks_view
            WHERE (source_marker = $1 OR node_key = $1)
              AND slot_local_start = ANY($2::timestamp[])
            ORDER BY slot_local_start ASC
            """,
            source_marker,
            slot_candidates,
        )

    root = _archive_root()
    lines: list[str] = []
    scanned_files = 0
    for r in arch_rows:
        rel_path = str(r["rel_path"])
        try:
            p = resolve_archive_file_path(root, rel_path)
        except ValueError:
            continue
        if not p.is_file() and not rel_path.endswith(".gz"):
            gz_alt = p.with_name(p.name + ".gz")
            if gz_alt.is_file():
                p = gz_alt
        if not p.is_file():
            continue
        scanned_files += 1
        found = await asyncio.to_thread(
            extract_matching_lines_from_archive_sync,
            p,
            needles=tuple(needles),
            max_lines=max(1, 2000 - len(lines)),
        )
        for ln in found:
            lines.append(ln)
        if len(lines) >= 2000:
            break

    return {
        "scanned_files": scanned_files,
        "needles": needles,
        "line_count": len(lines),
        "lines": lines,
    }
