from __future__ import annotations

import hashlib
import json
import logging
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

import asyncpg

from app.core.block_contract import CollectorContext
from app.core.settings_store import get_group_settings_raw
from blocks.smg_parking.config import (
    ALLOWED_SFTP_OPEN_MODE,
    PARKING_HEAD_FINGERPRINT_BYTES,
    PARKING_MAX_BYTES_PER_SYNC,
    PARKING_READ_CHUNK_BYTES,
    SMG_CDR_GROUP_ID,
    ParkingSshConfig,
    open_parking_sftp_readonly,
    parse_parking_ssh_settings,
)
from blocks.smg_parking.parser import (
    UNKNOWN_SMG_NODE_LABEL,
    SmgSourceMatch,
    decode_parking_text,
    extract_complete_parking_packets,
    normalize_ip_str,
    parse_parking_packet,
    resolve_smg_node_for_packet,
)

logger = logging.getLogger("oss.smg_parking.collector")

_COPY_COLUMNS: tuple[str, ...] = (
    "loaded_at",
    "line_no",
    "byte_offset",
    "source_file",
    "raw_line",
    "packet_time_utc",
    "smg_node_name",
    "smg_source_marker",
    "smg_timezone",
    "packet_type",
    "src_ip",
    "dst_ip",
    "src_port",
    "dst_port",
    "user_name",
    "calling_station_id",
    "called_station_id",
    "src_number_in",
    "dst_number_in",
    "src_number_out",
    "dst_number_out",
    "in_trunk",
    "out_trunk",
    "remote_id",
    "call_origin",
    "call_type",
    "request_type",
    "nas_ip_address",
    "nas_port",
    "nas_port_type",
    "framed_ip_address",
    "acct_session_id",
    "h323_conf_id",
    "h323_gw_id",
    "h323_gw_address",
    "eltex_avpair",
    "unix_timestamp",
    "attributes_json",
)


def decode_parking_line(raw: bytes) -> str:
    """Decode raw Parking log bytes verbatim (UTF-8 first, CP1251 fallback)."""
    return decode_parking_text(raw)


@dataclass(frozen=True, slots=True)
class ParkingReadResult:
    initialized_only: bool
    rotated: bool
    new_offset: int
    file_size: int
    mtime_utc: datetime | None
    head_sha256: str | None
    head_len: int
    packets: list[tuple[int, int, str]]  # (packet_no, byte_offset, raw_packet)
    next_packet_count: int


async def load_smg_sources_by_ip(conn: asyncpg.Connection) -> dict[str, SmgSourceMatch]:
    """Load configured SMG-1016M gateways keyed by normalized IP/address."""
    has_sources = await conn.fetchval("SELECT to_regclass('block_smg_cdr.sources') IS NOT NULL")
    if not has_sources:
        return {}
    rows = await conn.fetch(
        """
        SELECT source_marker, node_name, address, timezone
        FROM block_smg_cdr.sources
        ORDER BY sort_order ASC, source_marker ASC
        """
    )
    mapping: dict[str, SmgSourceMatch] = {}
    for row in rows:
        norm = normalize_ip_str(str(row["address"] or ""))
        if not norm or norm in mapping:
            continue
        mapping[norm] = SmgSourceMatch(
            node_name=str(row["node_name"]),
            source_marker=str(row["source_marker"]),
            timezone=str(row["timezone"] or "UTC"),
        )
    return mapping


async def refresh_smg_parking_nodes_in_tx(conn: asyncpg.Connection) -> int:
    """Re-match `smg_node_name`/`smg_source_marker`/`smg_timezone` after SMG gateway settings change."""
    has_entries = await conn.fetchval(
        "SELECT to_regclass('block_smg_parking.log_entries') IS NOT NULL"
    )
    if not has_entries:
        return 0
    has_node_col = await conn.fetchval(
        """
        SELECT EXISTS (
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = 'block_smg_parking'
              AND table_name = 'log_entries'
              AND column_name = 'smg_node_name'
        )
        """
    )
    if not has_node_col:
        return 0

    has_sources = await conn.fetchval("SELECT to_regclass('block_smg_cdr.sources') IS NOT NULL")
    if not has_sources:
        return 0

    status_tag: str = await conn.execute(
        """
        WITH dedup_sources AS (
            SELECT DISTINCT ON (lower(btrim(regexp_replace(address, '^::ffff:', ''))))
                lower(btrim(regexp_replace(address, '^::ffff:', ''))) AS norm_addr,
                source_marker,
                node_name,
                timezone
            FROM block_smg_cdr.sources
            WHERE btrim(address) <> ''
            ORDER BY lower(btrim(regexp_replace(address, '^::ffff:', ''))), sort_order ASC, source_marker ASC
        ),
        resolved AS (
            SELECT
                e.id,
                COALESCE(s.node_name, $1) AS next_node_name,
                s.source_marker AS next_source_marker,
                s.timezone AS next_timezone
            FROM block_smg_parking.log_entries e
            LEFT JOIN LATERAL (
                SELECT ds.node_name, ds.source_marker, ds.timezone
                FROM dedup_sources ds
                WHERE ds.norm_addr IN (
                    NULLIF(lower(btrim(regexp_replace(COALESCE(e.src_ip, ''), '^::ffff:', ''))), ''),
                    NULLIF(lower(btrim(regexp_replace(COALESCE(e.nas_ip_address, ''), '^::ffff:', ''))), ''),
                    NULLIF(lower(btrim(regexp_replace(COALESCE(e.h323_gw_address, ''), '^::ffff:', ''))), ''),
                    NULLIF(lower(btrim(regexp_replace(COALESCE(e.h323_gw_id, ''), '^::ffff:', ''))), '')
                )
                ORDER BY CASE ds.norm_addr
                    WHEN NULLIF(lower(btrim(regexp_replace(COALESCE(e.src_ip, ''), '^::ffff:', ''))), '') THEN 1
                    WHEN NULLIF(lower(btrim(regexp_replace(COALESCE(e.nas_ip_address, ''), '^::ffff:', ''))), '') THEN 2
                    WHEN NULLIF(lower(btrim(regexp_replace(COALESCE(e.h323_gw_address, ''), '^::ffff:', ''))), '') THEN 3
                    WHEN NULLIF(lower(btrim(regexp_replace(COALESCE(e.h323_gw_id, ''), '^::ffff:', ''))), '') THEN 4
                    ELSE 5
                END ASC
                LIMIT 1
            ) s ON TRUE
        )
        UPDATE block_smg_parking.log_entries e
        SET smg_node_name = r.next_node_name,
            smg_source_marker = r.next_source_marker,
            smg_timezone = r.next_timezone
        FROM resolved r
        WHERE e.id = r.id
          AND (
              e.smg_node_name IS DISTINCT FROM r.next_node_name
              OR e.smg_source_marker IS DISTINCT FROM r.next_source_marker
              OR e.smg_timezone IS DISTINCT FROM r.next_timezone
          )
        """,
        UNKNOWN_SMG_NODE_LABEL,
    )
    try:
        return int(status_tag.split()[-1])
    except (IndexError, ValueError):
        return 0


async def read_parking_delta_from_sftp(
    sftp: Any,
    *,
    log_path: str,
    cursor: Mapping[str, Any] | None,
    max_bytes: int = PARKING_MAX_BYTES_PER_SYNC,
) -> ParkingReadResult:
    """Read strictly read-only incremental FreeRADIUS `detail` packets from Parking log via SFTP.

    First run (`cursor is None`): initializes the cursor at current EOF (current UTC time) without
    backfilling historical packets. Subsequent runs stream only complete blank-line-terminated
    FreeRADIUS `detail` blocks appended since `cursor['byte_offset']`, transparently handling
    `logrotate` / truncation.
    """
    attrs = await sftp.stat(log_path)
    perms = getattr(attrs, "permissions", None)
    if perms is not None and not stat.S_ISREG(perms):
        raise ValueError(f"Указанный путь {log_path!r} не является обычным файлом.")

    file_size = int(getattr(attrs, "size", 0) or 0)
    mtime_raw = getattr(attrs, "mtime", None)
    mtime_utc = (
        datetime.fromtimestamp(float(mtime_raw), tz=timezone.utc)
        if mtime_raw is not None
        else None
    )

    async with sftp.open(log_path, ALLOWED_SFTP_OPEN_MODE) as fh:
        # Read small prefix to detect file rotation / truncation accurately
        head_bytes = b""
        if file_size > 0:
            await fh.seek(0)
            chunk = await fh.read(min(PARKING_HEAD_FINGERPRINT_BYTES, file_size))
            if chunk:
                head_bytes = bytes(chunk)

        head_len = len(head_bytes)
        head_sha256 = hashlib.sha256(head_bytes).hexdigest() if head_bytes else None

        # First run for this target file: start strictly from current EOF (current UTC moment)
        if cursor is None:
            return ParkingReadResult(
                initialized_only=True,
                rotated=False,
                new_offset=file_size,
                file_size=file_size,
                mtime_utc=mtime_utc,
                head_sha256=head_sha256,
                head_len=head_len,
                packets=[],
                next_packet_count=0,
            )

        prev_offset = int(cursor["byte_offset"] or 0)
        prev_head_len = int(cursor["head_len"] or 0)
        prev_head_sha = cursor["head_sha256"]
        prev_packet_count = int(cursor["line_count"] or 0)

        rotated = False
        if file_size < prev_offset:
            rotated = True
        elif prev_head_len > 0 and prev_head_sha:
            if head_len < prev_head_len:
                rotated = True
            else:
                prefix_sha = hashlib.sha256(head_bytes[:prev_head_len]).hexdigest()
                if prefix_sha != prev_head_sha:
                    rotated = True

        read_start = 0 if rotated else prev_offset
        base_packet_no = 0 if rotated else prev_packet_count

        if read_start >= file_size:
            return ParkingReadResult(
                initialized_only=False,
                rotated=rotated,
                new_offset=read_start,
                file_size=file_size,
                mtime_utc=mtime_utc,
                head_sha256=head_sha256,
                head_len=head_len,
                packets=[],
                next_packet_count=base_packet_no,
            )

        to_read = min(file_size - read_start, max(1, int(max_bytes)))
        await fh.seek(read_start)
        buf = bytearray()
        remaining = to_read
        while remaining > 0:
            part = await fh.read(min(PARKING_READ_CHUNK_BYTES, remaining))
            if not part:
                break
            buf.extend(part)
            remaining -= len(part)

    raw_bytes = bytes(buf)
    if not raw_bytes:
        return ParkingReadResult(
            initialized_only=False,
            rotated=rotated,
            new_offset=read_start,
            file_size=file_size,
            mtime_utc=mtime_utc,
            head_sha256=head_sha256,
            head_len=head_len,
            packets=[],
            next_packet_count=base_packet_no,
        )

    extracted, new_offset = extract_complete_parking_packets(
        raw_bytes,
        start_offset=read_start,
        max_bytes=max_bytes,
    )

    packets_out: list[tuple[int, int, str]] = []
    packet_no = base_packet_no
    for pkt_offset, raw_pkt in extracted:
        packet_no += 1
        packets_out.append((packet_no, pkt_offset, raw_pkt))

    return ParkingReadResult(
        initialized_only=False,
        rotated=rotated,
        new_offset=new_offset,
        file_size=file_size,
        mtime_utc=mtime_utc,
        head_sha256=head_sha256,
        head_len=head_len,
        packets=packets_out,
        next_packet_count=packet_no,
    )


async def collect_smg_parking_logs(
    ctx: CollectorContext,
    *,
    sftp_opener: Callable[[ParkingSshConfig], Any] | None = None,
    max_bytes: int = PARKING_MAX_BYTES_PER_SYNC,
) -> int:
    """Strictly read-only incremental collector for AntiFraud Parking FreeRADIUS detail logs via SSH/SFTP."""
    raw_settings = await get_group_settings_raw(ctx.pool, SMG_CDR_GROUP_ID)
    cfg = parse_parking_ssh_settings(raw_settings, strict=False)

    if not cfg.enabled or not (cfg.host and cfg.username and cfg.private_key and cfg.log_path):
        async with ctx.pool.acquire() as conn:
            total_rows = int(
                await conn.fetchval("SELECT COUNT(*) FROM block_smg_parking.log_entries") or 0
            )
        ctx.data_changed = False
        return total_rows

    async with ctx.pool.acquire() as conn:
        cursor_row = await conn.fetchrow(
            """
            SELECT ssh_host, ssh_port, log_path, byte_offset, last_size, last_mtime,
                   head_sha256, head_len, line_count, initialized_at
            FROM block_smg_parking.sync_cursor
            WHERE id = 1
            """
        )

    effective_cursor: Mapping[str, Any] | None = None
    if (
        cursor_row is not None
        and str(cursor_row["ssh_host"]) == cfg.host
        and int(cursor_row["ssh_port"]) == cfg.port
        and str(cursor_row["log_path"]) == cfg.log_path
    ):
        effective_cursor = cursor_row

    opener = sftp_opener or open_parking_sftp_readonly
    async with opener(cfg) as sftp:
        result = await read_parking_delta_from_sftp(
            sftp,
            log_path=cfg.log_path,
            cursor=effective_cursor,
            max_bytes=max_bytes,
        )

    now_utc = datetime.now(timezone.utc)
    initialized_at = (
        cursor_row["initialized_at"]
        if (effective_cursor is not None and cursor_row is not None and cursor_row["initialized_at"])
        else now_utc
    )

    async with ctx.pool.acquire() as conn:
        sources_by_ip = await load_smg_sources_by_ip(conn) if result.packets else {}
        async with conn.transaction():
            if result.packets:
                records: list[tuple[Any, ...]] = []
                for packet_no, byte_off, raw_pkt in result.packets:
                    parsed = parse_parking_packet(raw_pkt, fallback_time_utc=now_utc)
                    node_name, source_marker, smg_tz = resolve_smg_node_for_packet(
                        parsed, sources_by_ip
                    )
                    records.append(
                        (
                            now_utc,
                            packet_no,
                            byte_off,
                            cfg.log_path,
                            parsed.raw_packet,
                            parsed.packet_time_utc,
                            node_name,
                            source_marker,
                            smg_tz,
                            parsed.packet_type,
                            parsed.src_ip,
                            parsed.dst_ip,
                            parsed.src_port,
                            parsed.dst_port,
                            parsed.user_name,
                            parsed.calling_station_id,
                            parsed.called_station_id,
                            parsed.src_number_in,
                            parsed.dst_number_in,
                            parsed.src_number_out,
                            parsed.dst_number_out,
                            parsed.in_trunk,
                            parsed.out_trunk,
                            parsed.remote_id,
                            parsed.call_origin,
                            parsed.call_type,
                            parsed.request_type,
                            parsed.nas_ip_address,
                            parsed.nas_port,
                            parsed.nas_port_type,
                            parsed.framed_ip_address,
                            parsed.acct_session_id,
                            parsed.h323_conf_id,
                            parsed.h323_gw_id,
                            parsed.h323_gw_address,
                            parsed.eltex_avpair,
                            parsed.unix_timestamp,
                            json.dumps(list(parsed.attributes), ensure_ascii=False),
                        )
                    )
                await conn.copy_records_to_table(
                    "log_entries",
                    schema_name="block_smg_parking",
                    records=records,
                    columns=_COPY_COLUMNS,
                )

            await conn.execute(
                """
                INSERT INTO block_smg_parking.sync_cursor (
                    id, ssh_host, ssh_port, log_path, byte_offset, last_size,
                    last_mtime, head_sha256, head_len, line_count, initialized_at, updated_at
                )
                VALUES (1, $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                ON CONFLICT (id) DO UPDATE SET
                    ssh_host = EXCLUDED.ssh_host,
                    ssh_port = EXCLUDED.ssh_port,
                    log_path = EXCLUDED.log_path,
                    byte_offset = EXCLUDED.byte_offset,
                    last_size = EXCLUDED.last_size,
                    last_mtime = EXCLUDED.last_mtime,
                    head_sha256 = EXCLUDED.head_sha256,
                    head_len = EXCLUDED.head_len,
                    line_count = EXCLUDED.line_count,
                    initialized_at = EXCLUDED.initialized_at,
                    updated_at = EXCLUDED.updated_at
                """,
                cfg.host,
                cfg.port,
                cfg.log_path,
                result.new_offset,
                result.file_size,
                result.mtime_utc,
                result.head_sha256,
                result.head_len,
                result.next_packet_count,
                initialized_at,
                now_utc,
            )

        total_rows = int(
            await conn.fetchval("SELECT COUNT(*) FROM block_smg_parking.log_entries") or 0
        )

    if result.initialized_only:
        logger.info(
            "Initialized SMG Parking SSH log cursor at EOF (host=%s:%d, path=%s, offset=%d bytes, started_at=%s UTC)",
            cfg.host,
            cfg.port,
            cfg.log_path,
            result.new_offset,
            now_utc.isoformat(),
        )
    elif result.packets:
        logger.info(
            "Loaded %d new SMG Parking RADIUS packet(s) from %s:%d%s (offset=%d/%d, rotated=%s, total=%d)",
            len(result.packets),
            cfg.host,
            cfg.port,
            cfg.log_path,
            result.new_offset,
            result.file_size,
            result.rotated,
            total_rows,
        )

    ctx.data_changed = bool(result.packets)
    return total_rows
