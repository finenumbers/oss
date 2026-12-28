from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Path, Request

from app.auth import Actor, get_current_actor, verify_same_origin

router = APIRouter(prefix="/api/smg-parking", tags=["smg-parking"])


def _format_iso(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.isoformat()
    return str(val)


def _format_local_time(utc_dt: datetime | None, tz_name: str | None) -> str | None:
    if utc_dt is None or not tz_name:
        return None
    try:
        aware = utc_dt if utc_dt.tzinfo is not None else utc_dt.replace(tzinfo=timezone.utc)
        local_dt = aware.astimezone(ZoneInfo(tz_name))
        return local_dt.strftime("%Y-%m-%d %H:%M:%S")
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return None


def _decode_attributes_json(val: Any) -> list[dict[str, Any]]:
    if isinstance(val, list):
        return [item for item in val if isinstance(item, dict)]
    if isinstance(val, str):
        try:
            parsed = json.loads(val)
            if isinstance(parsed, list):
                return [item for item in parsed if isinstance(item, dict)]
        except json.JSONDecodeError:
            return []
    return []


@router.get("/packets/{packet_id}")
async def get_smg_parking_packet_detail(
    request: Request,
    packet_id: int = Path(..., ge=1),
    _actor: Actor = Depends(get_current_actor),
) -> dict[str, Any]:
    """Return full structured attributes and 100% verbatim raw FreeRADIUS detail block for one Parking packet."""
    verify_same_origin(request)
    pool = request.app.state.db.require_pool()

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT
                id,
                loaded_at,
                line_no,
                byte_offset,
                source_file,
                raw_line,
                packet_time_utc,
                smg_node_name,
                smg_source_marker,
                smg_timezone,
                packet_type,
                src_ip,
                dst_ip,
                src_port,
                dst_port,
                user_name,
                calling_station_id,
                called_station_id,
                src_number_in,
                dst_number_in,
                src_number_out,
                dst_number_out,
                in_trunk,
                out_trunk,
                remote_id,
                call_origin,
                call_type,
                request_type,
                nas_ip_address,
                nas_port,
                nas_port_type,
                framed_ip_address,
                acct_session_id,
                h323_conf_id,
                h323_gw_id,
                h323_gw_address,
                eltex_avpair,
                unix_timestamp,
                attributes_json
            FROM block_smg_parking.log_entries
            WHERE id = $1
            """,
            packet_id,
        )

    if row is None:
        raise HTTPException(status_code=404, detail="Пакет паркинга не найден.")

    packet_time_utc = row["packet_time_utc"]
    smg_timezone = row["smg_timezone"]

    return {
        "id": int(row["id"]),
        "loaded_at": _format_iso(row["loaded_at"]),
        "packet_no": int(row["line_no"]),
        "byte_offset": int(row["byte_offset"]),
        "source_file": str(row["source_file"]),
        "packet_time_utc": _format_iso(packet_time_utc),
        "packet_time_local": _format_local_time(packet_time_utc, smg_timezone),
        "smg_node_name": row["smg_node_name"],
        "smg_source_marker": row["smg_source_marker"],
        "smg_timezone": smg_timezone,
        "packet_type": row["packet_type"],
        "src_ip": row["src_ip"],
        "dst_ip": row["dst_ip"],
        "src_port": row["src_port"],
        "dst_port": row["dst_port"],
        "user_name": row["user_name"],
        "calling_station_id": row["calling_station_id"],
        "called_station_id": row["called_station_id"],
        "src_number_in": row["src_number_in"],
        "dst_number_in": row["dst_number_in"],
        "src_number_out": row["src_number_out"],
        "dst_number_out": row["dst_number_out"],
        "in_trunk": row["in_trunk"],
        "out_trunk": row["out_trunk"],
        "remote_id": row["remote_id"],
        "call_origin": row["call_origin"],
        "call_type": row["call_type"],
        "request_type": row["request_type"],
        "nas_ip_address": row["nas_ip_address"],
        "nas_port": row["nas_port"],
        "nas_port_type": row["nas_port_type"],
        "framed_ip_address": row["framed_ip_address"],
        "acct_session_id": row["acct_session_id"],
        "h323_conf_id": row["h323_conf_id"],
        "h323_gw_id": row["h323_gw_id"],
        "h323_gw_address": row["h323_gw_address"],
        "eltex_avpair": row["eltex_avpair"],
        "unix_timestamp": row["unix_timestamp"],
        "attributes": _decode_attributes_json(row["attributes_json"]),
        "raw_packet": str(row["raw_line"] or ""),
    }
