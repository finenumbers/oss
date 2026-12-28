from __future__ import annotations

import hashlib
import logging
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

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

logger = logging.getLogger("oss.smg_parking.collector")

_COPY_COLUMNS: tuple[str, ...] = (
    "loaded_at",
    "line_no",
    "byte_offset",
    "source_file",
    "raw_line",
)


def decode_parking_line(raw: bytes) -> str:
    """Decode one raw Parking log line verbatim (UTF-8 first, CP1251 fallback, strip trailing CRLF)."""
    cleaned = raw.rstrip(b"\r\n\x00")
    if not cleaned:
        return ""
    try:
        return cleaned.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return cleaned.decode("cp1251")
        except UnicodeDecodeError:
            return cleaned.decode("utf-8", errors="replace")


@dataclass(frozen=True, slots=True)
class ParkingReadResult:
    initialized_only: bool
    rotated: bool
    new_offset: int
    file_size: int
    mtime_utc: datetime | None
    head_sha256: str | None
    head_len: int
    lines: list[tuple[int, int, str]]  # (line_no, byte_offset, raw_line)
    next_line_count: int


async def read_parking_delta_from_sftp(
    sftp: Any,
    *,
    log_path: str,
    cursor: Mapping[str, Any] | None,
    max_bytes: int = PARKING_MAX_BYTES_PER_SYNC,
) -> ParkingReadResult:
    """Read strictly read-only incremental lines from a remote Parking log file via SFTP.

    First run (`cursor is None`): initializes the cursor at current EOF (current UTC time) without
    backfilling historical lines. Subsequent runs stream only complete newline-terminated lines
    appended since `cursor['byte_offset']`, transparently handling `logrotate` / truncation.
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
                lines=[],
                next_line_count=0,
            )

        prev_offset = int(cursor["byte_offset"] or 0)
        prev_head_len = int(cursor["head_len"] or 0)
        prev_head_sha = cursor["head_sha256"]
        prev_line_count = int(cursor["line_count"] or 0)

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
        base_line_no = 0 if rotated else prev_line_count

        if read_start >= file_size:
            return ParkingReadResult(
                initialized_only=False,
                rotated=rotated,
                new_offset=read_start,
                file_size=file_size,
                mtime_utc=mtime_utc,
                head_sha256=head_sha256,
                head_len=head_len,
                lines=[],
                next_line_count=base_line_no,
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
            lines=[],
            next_line_count=base_line_no,
        )

    last_nl = raw_bytes.rfind(b"\n")
    if last_nl == -1:
        # Leave partial line unread unless it already hits max_bytes (prevents cursor deadlock on huge single line)
        if len(raw_bytes) < max_bytes:
            return ParkingReadResult(
                initialized_only=False,
                rotated=rotated,
                new_offset=read_start,
                file_size=file_size,
                mtime_utc=mtime_utc,
                head_sha256=head_sha256,
                head_len=head_len,
                lines=[],
                next_line_count=base_line_no,
            )
        complete_slice = raw_bytes
        new_offset = read_start + len(raw_bytes)
    else:
        complete_slice = raw_bytes[: last_nl + 1]
        new_offset = read_start + last_nl + 1

    lines_out: list[tuple[int, int, str]] = []
    line_no = base_line_no
    pos = 0
    for raw_piece in complete_slice.splitlines(keepends=True):
        piece_offset = read_start + pos
        pos += len(raw_piece)
        decoded = decode_parking_line(raw_piece)
        if not decoded:
            continue
        line_no += 1
        lines_out.append((line_no, piece_offset, decoded))

    return ParkingReadResult(
        initialized_only=False,
        rotated=rotated,
        new_offset=new_offset,
        file_size=file_size,
        mtime_utc=mtime_utc,
        head_sha256=head_sha256,
        head_len=head_len,
        lines=lines_out,
        next_line_count=line_no,
    )


async def collect_smg_parking_logs(
    ctx: CollectorContext,
    *,
    sftp_opener: Callable[[ParkingSshConfig], Any] | None = None,
    max_bytes: int = PARKING_MAX_BYTES_PER_SYNC,
) -> int:
    """Strictly read-only incremental collector for AntiFraud Parking server logs via SSH/SFTP."""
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
        async with conn.transaction():
            if result.lines:
                records = [
                    (now_utc, line_no, byte_off, cfg.log_path, text)
                    for line_no, byte_off, text in result.lines
                ]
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
                result.next_line_count,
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
    elif result.lines:
        logger.info(
            "Loaded %d new SMG Parking log line(s) from %s:%d%s (offset=%d/%d, rotated=%s, total=%d)",
            len(result.lines),
            cfg.host,
            cfg.port,
            cfg.log_path,
            result.new_offset,
            result.file_size,
            result.rotated,
            total_rows,
        )

    ctx.data_changed = bool(result.lines)
    return total_rows
