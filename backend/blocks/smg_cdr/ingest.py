from __future__ import annotations

import asyncio
import csv
import io
import ipaddress
import json
import logging
import os
import re
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import asyncpg

from app.config import settings
from app.core.block_contract import CollectorContext, quote_ident
from app.core.settings_store import get_group_settings_raw
from blocks.rtu.calls_collector import fetch_equipment_description_by_number
from blocks.rtu_cdr.ftp_config import CsvParseOptions, parse_csv_options
from blocks.rtu_cdr.ingest import (
    archive_incoming_file,
    compute_file_sha256,
    decode_cdr_text,
    decompress_cdr_payload,
    detect_csv_delimiter,
    is_temporary_upload_name,
    normalize_csv_headers,
)
from blocks.smg_cdr.config import (
    SMG_CDR_GROUP_ID,
    SmgSourceConfig,
    backfill_empty_files_by_ip_in_tx,
    parse_smg_sources,
    sync_smg_sources_table_in_tx,
)
from blocks.smg_cdr.details_service import (
    ensure_smg_cdr_details_partitions,
    notify_smg_cdr_details_updated,
    sync_smg_cdr_details_for_file_in_tx,
)
from blocks.smg_cdr.schema import (
    SMG_CDR_COPY_COLUMNS,
    coerce_smg_cdr_row,
    fallback_smg_timestamp,
    map_smg_csv_headers_to_schema,
    parse_unmodified_wall_clock,
)
from blocks.smg_cdr.scope import (
    VIEW_KEY_DETAILS,
    VIEW_KEY_FILES,
    VIEW_KEY_RAW,
    increment_monthly_node_stats,
    rebuild_monthly_node_stats,
)

logger = logging.getLogger("oss.smg_cdr.ingest")

_COPY_BATCH_SIZE = 50_000
_PRUNE_INTERVAL_SECONDS = 3600.0
_ANALYZE_INTERVAL_SECONDS = 900.0
_last_prune_by_spool: dict[str, float] = {}
_last_analyze_at: float = 0.0
_COPY_COLUMNS_SQL = ", ".join(quote_ident(c) for c in SMG_CDR_COPY_COLUMNS)
_INSERT_FROM_STAGE_SQL = f"""
WITH ins AS (
    INSERT INTO block_smg_cdr.raw_cdrs ({_COPY_COLUMNS_SQL})
    SELECT {_COPY_COLUMNS_SQL}
    FROM _smg_cdr_stage
    ON CONFLICT (call_time, source_marker, record_uid) DO NOTHING
    RETURNING call_time, source_marker
)
SELECT
    to_char(date_trunc('month', call_time), 'YYYY-MM') AS month_key,
    source_marker,
    COUNT(*)::bigint AS cnt
FROM ins
GROUP BY 1, 2
"""

# Matches Eltex SMG optional file-start banner, e.g. `SMG1016M. CDR. File started at '20261222101500'`
_SMG_BANNER_RE = re.compile(r"(?:^|\b)SMG[\w-]*.*File started at", re.IGNORECASE)

__all__ = [
    "ParsedSmgCdrFile",
    "collect_pending_smg_cdr_files",
    "ingest_smg_file_record",
    "parse_smg_cdr_csv",
    "parse_unmodified_wall_clock",
    "prune_old_smg_spool_files",
    "recover_stale_processing_smg_files",
    "register_received_file",
    "resolve_source_by_remote_ip",
    "scan_orphaned_incoming_files",
    "startup_sync_smg_cdr",
]


@dataclass(frozen=True, slots=True)
class ParsedSmgCdrFile:
    headers: tuple[str, ...]
    rows: list[tuple[int, list[str | None]]]
    encoding: str
    delimiter: str
    file_header_line: str | None
    is_empty: bool


def _is_smg_service_banner(first_line: str, second_line: str | None) -> bool:
    """Detect optional SMG file header line (`SMG1016M. CDR. File started at '...'`)."""
    stripped = first_line.strip()
    if not stripped:
        return False
    if _SMG_BANNER_RE.search(stripped):
        return True
    if second_line:
        s1_seps = stripped.count(";") + stripped.count(",") + stripped.count("\t")
        s2_seps = second_line.count(";") + second_line.count(",") + second_line.count("\t")
        if s1_seps == 0 and s2_seps >= 2:
            return True
    return False


def parse_smg_cdr_csv(
    raw_bytes: bytes,
    *,
    filename: str,
    options: CsvParseOptions | None = None,
) -> ParsedSmgCdrFile:
    """Parse an Eltex SMG-1016M CDR CSV file with column headers and optional service banner."""
    opts = options or CsvParseOptions()
    unpacked = decompress_cdr_payload(raw_bytes, filename)
    text, detected_encoding = decode_cdr_text(unpacked, opts.encoding)

    if not text.strip():
        return ParsedSmgCdrFile(
            headers=(),
            rows=[],
            encoding=detected_encoding,
            delimiter=";" if opts.delimiter == "auto" else opts.delimiter,
            file_header_line=None,
            is_empty=True,
        )

    lines = text.splitlines()
    non_empty_indices = [i for i, ln in enumerate(lines) if ln.strip()]
    if not non_empty_indices:
        return ParsedSmgCdrFile(
            headers=(),
            rows=[],
            encoding=detected_encoding,
            delimiter=";" if opts.delimiter == "auto" else opts.delimiter,
            file_header_line=None,
            is_empty=True,
        )

    first_idx = non_empty_indices[0]
    second_line = lines[non_empty_indices[1]] if len(non_empty_indices) > 1 else None
    file_header_line: str | None = None
    body_start_idx = first_idx
    if _is_smg_service_banner(lines[first_idx], second_line):
        file_header_line = lines[first_idx].strip()
        if len(non_empty_indices) < 2:
            return ParsedSmgCdrFile(
                headers=(),
                rows=[],
                encoding=detected_encoding,
                delimiter=";" if opts.delimiter == "auto" else opts.delimiter,
                file_header_line=file_header_line,
                is_empty=True,
            )
        body_start_idx = non_empty_indices[1]

    header_sample_line = lines[body_start_idx]
    qchar: str | None = None if opts.quotechar == "none" else opts.quotechar
    delimiter = detect_csv_delimiter(header_sample_line, opts.delimiter, qchar)

    csv_body = "\n".join(lines[body_start_idx:])
    reader_kwargs: dict[str, Any] = {"delimiter": delimiter}
    if qchar is None:
        reader_kwargs["quoting"] = csv.QUOTE_NONE
    else:
        reader_kwargs["quotechar"] = qchar
        reader_kwargs["quoting"] = csv.QUOTE_MINIMAL

    reader = csv.reader(io.StringIO(csv_body, newline=""), **reader_kwargs)
    header_row: list[str] | None = None
    data_rows: list[tuple[int, list[str | None]]] = []
    max_width = 0

    for rel_line_no, raw_row in enumerate(reader, start=1):
        abs_line_no = body_start_idx + rel_line_no
        if not raw_row or all(cell.strip() == "" for cell in raw_row):
            continue
        if header_row is None:
            header_row = raw_row
            max_width = len(header_row)
            continue
        cleaned_cells: list[str | None] = [
            cell.strip() if cell.strip() != "" else None for cell in raw_row
        ]
        if len(cleaned_cells) > max_width:
            max_width = len(cleaned_cells)
        data_rows.append((abs_line_no, cleaned_cells))

    if header_row is None:
        return ParsedSmgCdrFile(
            headers=(),
            rows=[],
            encoding=detected_encoding,
            delimiter=delimiter,
            file_header_line=file_header_line,
            is_empty=True,
        )

    if max_width > len(header_row):
        header_row = list(header_row) + [""] * (max_width - len(header_row))

    # Eltex SMG-1016M appends a trailing delimiter (';') to every CSV line (headers & rows).
    # Trim trailing columns that have both an empty header and no non-empty values in any row.
    while len(header_row) > 1 and header_row[-1].strip() == "":
        last_idx = len(header_row) - 1
        if any(len(cells) > last_idx and cells[last_idx] is not None for _ln, cells in data_rows):
            break
        header_row.pop()

    headers = tuple(normalize_csv_headers(header_row))
    width = len(headers)

    padded_rows: list[tuple[int, list[str | None]]] = []
    for line_no, cells in data_rows:
        if len(cells) < width:
            cells = cells + [None] * (width - len(cells))
        padded_rows.append((line_no, cells[:width]))

    return ParsedSmgCdrFile(
        headers=headers,
        rows=padded_rows,
        encoding=detected_encoding,
        delimiter=delimiter,
        file_header_line=file_header_line,
        is_empty=len(padded_rows) == 0,
    )


def _normalize_ip_for_match(raw: str | None) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    try:
        addr = ipaddress.ip_address(s)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        return str(addr)
    except ValueError:
        return s.lower()


def resolve_source_by_remote_ip(
    remote_ip: str | None,
    sources_by_marker: Mapping[str, SmgSourceConfig],
) -> SmgSourceConfig | None:
    """Resolve an SMG source by FTP client IP strictly when the `address` match is unique."""
    norm_ip = _normalize_ip_for_match(remote_ip)
    if not norm_ip:
        return None
    matches = [
        src
        for src in sources_by_marker.values()
        if _normalize_ip_for_match(src.address) == norm_ip
    ]
    return matches[0] if len(matches) == 1 else None


async def register_received_file(
    pool: asyncpg.Pool,
    *,
    filename: str,
    spool_path: str,
    remote_ip: str | None,
    size_bytes: int,
    sha256: str,
) -> int:
    """Insert a newly received SMG FTP file into `block_smg_cdr.ingested_files`."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                INSERT INTO block_smg_cdr.ingested_files (
                    filename, spool_path, remote_ip, size_bytes, sha256, status
                )
                VALUES ($1, $2, $3, $4, $5, 'received')
                RETURNING id, received_at
                """,
                filename,
                spool_path,
                remote_ip,
                size_bytes,
                sha256,
            )
            file_id = int(row["id"])
            rec_utc = row["received_at"].astimezone(timezone.utc)
            rec_month_key = f"{rec_utc.year:04d}-{rec_utc.month:02d}"
            await increment_monthly_node_stats(
                conn,
                view_key=VIEW_KEY_FILES,
                deltas={(rec_month_key, ""): 1},
            )
    return file_id


def _read_and_parse_smg_file(
    spool_path: Path,
    filename: str,
    options: CsvParseOptions,
) -> ParsedSmgCdrFile:
    if not spool_path.is_file():
        raise FileNotFoundError(f"Файл не найден в хранилище spool: {spool_path}")
    raw_bytes = spool_path.read_bytes()
    return parse_smg_cdr_csv(raw_bytes, filename=filename, options=options)


def _hash_and_archive_sync(entry: Path, spool_dir: Path) -> tuple[str, int, Path]:
    sha256, size_bytes = compute_file_sha256(entry)
    archived = archive_incoming_file(entry, spool_dir, entry.name)
    return sha256, size_bytes, archived


async def recover_stale_processing_smg_files(pool: asyncpg.Pool) -> int:
    """Reset orphaned SMG files stuck in `'processing'` back to `'received'` after a crash."""
    async with pool.acquire() as conn:
        has_table = await conn.fetchval(
            "SELECT to_regclass('block_smg_cdr.ingested_files') IS NOT NULL"
        )
        if not has_table:
            return 0
        tag = await conn.execute(
            """
            UPDATE block_smg_cdr.ingested_files
            SET status = 'received',
                error_message = NULL
            WHERE status = 'processing'
            """
        )
    try:
        recovered = int(tag.split()[-1])
    except (ValueError, IndexError):
        recovered = 0
    if recovered:
        logger.warning("Recovered %d orphaned SMG CDR file(s) from 'processing' state", recovered)
    return recovered


async def scan_orphaned_incoming_files(
    pool: asyncpg.Pool,
    spool_dir: Path,
) -> int:
    """Recover any completed SMG files left in `<spool_dir>/incoming/`."""
    incoming_dir = spool_dir / "incoming"
    if not incoming_dir.is_dir():
        return 0
    entries = await asyncio.to_thread(
        lambda: [
            e
            for e in sorted(incoming_dir.iterdir())
            if e.is_file() and not is_temporary_upload_name(e.name)
        ]
    )
    recovered = 0
    for entry in entries:
        try:
            sha256, size_bytes, archived = await asyncio.to_thread(
                _hash_and_archive_sync,
                entry,
                spool_dir,
            )
            await register_received_file(
                pool,
                filename=entry.name,
                spool_path=str(archived),
                remote_ip=None,
                size_bytes=size_bytes,
                sha256=sha256,
            )
            recovered += 1
        except Exception:
            logger.exception("Failed to recover orphaned incoming SMG CDR file %s", entry)
    return recovered


async def ingest_smg_file_record(
    pool: asyncpg.Pool,
    file_id: int,
    options: CsvParseOptions,
    sources_by_marker: Mapping[str, SmgSourceConfig],
    *,
    allow_retry_unknown: bool = True,
    description_by_number: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Parse and load one `received` (or retried `unknown_source`) SMG CDR file into partitioned `raw_cdrs`."""
    allowed_statuses = ("received", "unknown_source") if allow_retry_unknown else ("received",)
    async with pool.acquire() as conn:
        file_row = await conn.fetchrow(
            """
            UPDATE block_smg_cdr.ingested_files
            SET status = 'processing', error_message = NULL
            WHERE id = $1 AND status = ANY($2::text[])
            RETURNING id, filename, spool_path, remote_ip, sha256, size_bytes, received_at, source_marker
            """,
            file_id,
            list(allowed_statuses),
        )
    if file_row is None:
        return {"status": "skipped", "file_id": file_id}

    filename = str(file_row["filename"])
    spool_path = Path(str(file_row["spool_path"]))
    remote_ip = str(file_row["remote_ip"]) if file_row["remote_ip"] is not None else None
    sha256 = str(file_row["sha256"])
    file_rec_utc = file_row["received_at"].astimezone(timezone.utc)
    file_month_key = f"{file_rec_utc.year:04d}-{file_rec_utc.month:02d}"
    prev_file_marker = str(file_row["source_marker"] or "")
    received_naive = file_rec_utc.replace(tzinfo=None)

    async def _apply_file_marker_transition(conn: asyncpg.Connection, new_marker: str | None) -> None:
        next_marker = str(new_marker or "")
        if next_marker == prev_file_marker:
            return
        await increment_monthly_node_stats(
            conn,
            view_key=VIEW_KEY_FILES,
            deltas={
                (file_month_key, prev_file_marker): -1,
                (file_month_key, next_marker): 1,
            },
        )

    try:
        # Early SHA-256 deduplication BEFORE reading/decompressing/parsing the file
        async with pool.acquire() as conn:
            dup_row = await conn.fetchrow(
                """
                SELECT
                    id,
                    source_marker,
                    source_node_name,
                    source_address,
                    source_timezone,
                    file_header_line,
                    detected_encoding,
                    detected_delimiter,
                    headers_count,
                    headers_preview,
                    headers_json,
                    rows_total
                FROM block_smg_cdr.ingested_files
                WHERE sha256 = $1
                  AND status = 'loaded'
                  AND rows_total > 0
                  AND id <> $2
                LIMIT 1
                """,
                sha256,
                file_id,
            )
            if dup_row is not None:
                async with conn.transaction():
                    await conn.execute(
                        """
                        UPDATE block_smg_cdr.ingested_files
                        SET status = 'duplicate',
                            source_marker = $2,
                            source_node_name = $3,
                            source_address = $4,
                            source_timezone = $5,
                            file_header_line = $6,
                            detected_encoding = $7,
                            detected_delimiter = $8,
                            headers_count = $9,
                            headers_preview = $10,
                            headers_json = $11,
                            rows_total = $12,
                            rows_inserted = 0,
                            error_message = $13,
                            processed_at = NOW()
                        WHERE id = $1
                        """,
                        file_id,
                        dup_row["source_marker"],
                        dup_row["source_node_name"],
                        dup_row["source_address"],
                        dup_row["source_timezone"],
                        dup_row["file_header_line"],
                        dup_row["detected_encoding"],
                        dup_row["detected_delimiter"],
                        dup_row["headers_count"],
                        dup_row["headers_preview"],
                        dup_row["headers_json"],
                        dup_row["rows_total"],
                        f"Дубликат ранее загруженного файла #{dup_row['id']}",
                    )
                    await _apply_file_marker_transition(conn, dup_row["source_marker"])
                return {
                    "status": "duplicate",
                    "file_id": file_id,
                    "filename": filename,
                    "rows_inserted": 0,
                }

        parsed = await asyncio.to_thread(_read_and_parse_smg_file, spool_path, filename, options)
        headers_preview = ", ".join(parsed.headers) if parsed.headers else None
        headers_json = json.dumps(list(parsed.headers), ensure_ascii=False)

        if parsed.is_empty:
            ip_source = resolve_source_by_remote_ip(remote_ip, sources_by_marker)
            async with pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute(
                        """
                        UPDATE block_smg_cdr.ingested_files
                        SET status = 'empty',
                            source_marker = $2,
                            source_node_name = $3,
                            source_address = $4,
                            source_timezone = $5,
                            file_header_line = $6,
                            detected_encoding = $7,
                            detected_delimiter = $8,
                            headers_count = $9,
                            headers_preview = $10,
                            headers_json = $11::jsonb,
                            rows_total = 0,
                            rows_inserted = 0,
                            error_message = NULL,
                            processed_at = NOW()
                        WHERE id = $1
                        """,
                        file_id,
                        ip_source.marker if ip_source is not None else None,
                        ip_source.node_name if ip_source is not None else None,
                        ip_source.address if ip_source is not None else None,
                        ip_source.timezone if ip_source is not None else None,
                        parsed.file_header_line,
                        parsed.encoding,
                        parsed.delimiter,
                        len(parsed.headers),
                        headers_preview,
                        headers_json,
                    )
                    await _apply_file_marker_transition(
                        conn,
                        ip_source.marker if ip_source is not None else None,
                    )
            return {
                "status": "empty",
                "file_id": file_id,
                "filename": filename,
                "node_name": ip_source.node_name if ip_source is not None else None,
                "rows_inserted": 0,
            }

        header_to_canonical, extra_indices = map_smg_csv_headers_to_schema(parsed.headers)
        if not header_to_canonical:
            raise ValueError(
                "В заголовках CSV не найдено ни одного известного столбца CDR Eltex SMG-1016M "
                f"(обнаружено: {headers_preview or 'нет заголовков'})"
            )

        # Resolve gateway marker column strictly via mapped `device_sign` header (fallback to col 0)
        device_sign_idx = next(
            (idx for idx, canonical in header_to_canonical.items() if canonical == "device_sign"),
            0,
        )

        unknown_markers: list[str] = []
        known_markers_in_file: list[str] = []
        has_blank_marker = False
        for _ln, cells in parsed.rows:
            raw_marker = cells[device_sign_idx] if device_sign_idx < len(cells) else None
            marker = (raw_marker or "").strip()
            if not marker:
                has_blank_marker = True
                continue
            if marker not in sources_by_marker:
                if marker not in unknown_markers:
                    unknown_markers.append(marker)
            else:
                if marker not in known_markers_in_file:
                    known_markers_in_file.append(marker)

        if has_blank_marker or unknown_markers:
            if unknown_markers:
                markers_text = ", ".join(f"«{m}»" for m in unknown_markers[:5])
                if len(unknown_markers) > 5:
                    markers_text += f" и ещё {len(unknown_markers) - 5}"
                err_msg = (
                    f"Не найден источник SMG с отличительным признаком {markers_text}. "
                    "Добавьте его в настройках блока «Трафик SMG» и нажмите «Обработать очередь»."
                )
                marker_summary = (
                    unknown_markers[0]
                    if len(unknown_markers) == 1
                    else ", ".join(unknown_markers[:50])
                )
            else:
                err_msg = (
                    "В столбце CDR «Device Sign» («Отличительный признак») обнаружены пустые значения — "
                    "невозможно определить источник SMG-1016M."
                )
                marker_summary = None

            async with pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute(
                        """
                        UPDATE block_smg_cdr.ingested_files
                        SET status = 'unknown_source',
                            source_marker = $2,
                            source_node_name = NULL,
                            source_address = NULL,
                            source_timezone = NULL,
                            file_header_line = $3,
                            detected_encoding = $4,
                            detected_delimiter = $5,
                            headers_count = $6,
                            headers_preview = $7,
                            headers_json = $8::jsonb,
                            rows_total = $9,
                            rows_inserted = 0,
                            error_message = $10,
                            processed_at = NOW()
                        WHERE id = $1
                        """,
                        file_id,
                        marker_summary,
                        parsed.file_header_line,
                        parsed.encoding,
                        parsed.delimiter,
                        len(parsed.headers),
                        headers_preview,
                        headers_json,
                        len(parsed.rows),
                        err_msg,
                    )
                    await _apply_file_marker_transition(conn, marker_summary)
            logger.warning(
                "Deferred SMG CDR file #%d (%s) as unknown_source: %s",
                file_id,
                filename,
                err_msg,
            )
            return {
                "status": "unknown_source",
                "file_id": file_id,
                "filename": filename,
                "unknown_markers": unknown_markers,
                "rows_inserted": 0,
            }

        primary_marker = known_markers_in_file[0]
        primary_source = sources_by_marker[primary_marker]
        fallback_dt = fallback_smg_timestamp(
            file_header_line=parsed.file_header_line,
            filename=filename,
            received_naive=received_naive,
        )

        months: set[tuple[int, int]] = set()
        typed_records: list[tuple[Any, ...]] = []
        min_call_time: datetime | None = None
        max_call_time: datetime | None = None
        for line_no, cells in parsed.rows:
            raw_marker = cells[device_sign_idx] if device_sign_idx < len(cells) else None
            marker = (raw_marker or "").strip()
            src = sources_by_marker[marker]
            call_dt, record = coerce_smg_cdr_row(
                file_id=file_id,
                source_marker=src.marker,
                source_node_name=src.node_name,
                source_address=src.address,
                source_timezone=src.timezone,
                filename=filename,
                line_no=line_no,
                cells=cells,
                header_to_canonical=header_to_canonical,
                extra_indices=extra_indices,
                fallback_dt=fallback_dt,
            )
            months.add((call_dt.year, call_dt.month))
            if min_call_time is None or call_dt < min_call_time:
                min_call_time = call_dt
            if max_call_time is None or call_dt > max_call_time:
                max_call_time = call_dt
            typed_records.append(record)

        eq_desc_map = (
            description_by_number
            if description_by_number is not None
            else await fetch_equipment_description_by_number(pool)
        )

        async with pool.acquire() as conn:
            # Ensure monthly partitions in separate short autocommit statements BEFORE bulk COPY tx
            # so ACCESS EXCLUSIVE DDL lock is never held across COPY/details generation.
            for year, month in sorted(months):
                await conn.execute(
                    "SELECT block_smg_cdr.ensure_raw_cdrs_partition($1::timestamp)",
                    datetime(year, month, 1, 0, 0, 0),
                )
            has_details = bool(
                await conn.fetchval(
                    "SELECT to_regclass('block_smg_cdr.cdr_details') IS NOT NULL"
                )
            )
            if has_details:
                await ensure_smg_cdr_details_partitions(conn, months)

            async with conn.transaction():
                dup_id = await conn.fetchval(
                    """
                    SELECT id
                    FROM block_smg_cdr.ingested_files
                    WHERE sha256 = $1
                      AND status = 'loaded'
                      AND rows_total > 0
                      AND id <> $2
                    LIMIT 1
                    """,
                    sha256,
                    file_id,
                )
                if dup_id is not None:
                    await conn.execute(
                        """
                        UPDATE block_smg_cdr.ingested_files
                        SET status = 'duplicate',
                            source_marker = $2,
                            source_node_name = $3,
                            source_address = $4,
                            source_timezone = $5,
                            file_header_line = $6,
                            detected_encoding = $7,
                            detected_delimiter = $8,
                            headers_count = $9,
                            headers_preview = $10,
                            headers_json = $11::jsonb,
                            rows_total = $12,
                            rows_inserted = 0,
                            error_message = $13,
                            processed_at = NOW()
                        WHERE id = $1
                        """,
                        file_id,
                        primary_source.marker,
                        primary_source.node_name,
                        primary_source.address,
                        primary_source.timezone,
                        parsed.file_header_line,
                        parsed.encoding,
                        parsed.delimiter,
                        len(parsed.headers),
                        headers_preview,
                        headers_json,
                        len(parsed.rows),
                        f"Дубликат ранее загруженного файла #{dup_id}",
                    )
                    await _apply_file_marker_transition(conn, primary_source.marker)
                    return {
                        "status": "duplicate",
                        "file_id": file_id,
                        "filename": filename,
                        "rows_inserted": 0,
                    }

                # COPY into transaction-local staging table, then INSERT with row-level deduplication
                await conn.execute(
                    f"""
                    CREATE TEMP TABLE _smg_cdr_stage ON COMMIT DROP AS
                    SELECT {_COPY_COLUMNS_SQL}
                    FROM block_smg_cdr.raw_cdrs
                    WHERE FALSE
                    """
                )

                for start in range(0, len(typed_records), _COPY_BATCH_SIZE):
                    batch = typed_records[start : start + _COPY_BATCH_SIZE]
                    await conn.copy_records_to_table(
                        "_smg_cdr_stage",
                        records=batch,
                        columns=SMG_CDR_COPY_COLUMNS,
                    )

                ins_rows = await conn.fetch(_INSERT_FROM_STAGE_SQL)
                raw_deltas = {
                    (str(r["month_key"]), str(r["source_marker"] or "")): int(r["cnt"])
                    for r in ins_rows
                    if int(r["cnt"] or 0) > 0
                }
                loaded_count = sum(raw_deltas.values())
                note = None
                if loaded_count == 0 and len(parsed.rows) > 0:
                    note = "Все строки уже присутствуют в БД (дедупликация по Sequence number / UniqueTag)"
                elif loaded_count < len(parsed.rows):
                    skipped = len(parsed.rows) - loaded_count
                    note = f"Пропущено дубликатов: {skipped}"

                await conn.execute(
                    """
                    UPDATE block_smg_cdr.ingested_files
                    SET status = 'loaded',
                        source_marker = $2,
                        source_node_name = $3,
                        source_address = $4,
                        source_timezone = $5,
                        file_header_line = $6,
                        detected_encoding = $7,
                        detected_delimiter = $8,
                        headers_count = $9,
                        headers_preview = $10,
                        headers_json = $11::jsonb,
                        rows_total = $12,
                        rows_inserted = $13,
                        error_message = $14,
                        processed_at = NOW()
                    WHERE id = $1
                    """,
                    file_id,
                    primary_source.marker,
                    primary_source.node_name,
                    primary_source.address,
                    primary_source.timezone,
                    parsed.file_header_line,
                    parsed.encoding,
                    parsed.delimiter,
                    len(parsed.headers),
                    headers_preview,
                    headers_json,
                    len(parsed.rows),
                    loaded_count,
                    note,
                )
                if loaded_count > 0:
                    await increment_monthly_node_stats(
                        conn,
                        view_key=VIEW_KEY_RAW,
                        deltas=raw_deltas,
                    )
                    if has_details:
                        await sync_smg_cdr_details_for_file_in_tx(
                            conn,
                            file_id=file_id,
                            description_by_number=eq_desc_map,
                            min_call_time=min_call_time,
                            max_call_time=max_call_time,
                            ensure_partitions=False,
                        )
                await _apply_file_marker_transition(conn, primary_source.marker)

        logger.info(
            "Ingested SMG CDR file #%d (%s, node=%r, marker=%r): rows=%d/%d, columns=%d, encoding=%s, delim=%r",
            file_id,
            filename,
            primary_source.node_name,
            primary_source.marker,
            loaded_count,
            len(parsed.rows),
            len(parsed.headers),
            parsed.encoding,
            parsed.delimiter,
        )
        return {
            "status": "loaded",
            "file_id": file_id,
            "filename": filename,
            "node_name": primary_source.node_name,
            "rows_inserted": loaded_count,
            "columns": len(parsed.headers),
        }
    except asyncio.CancelledError:
        logger.warning("SMG CDR file #%d (%s) ingest cancelled; resetting to 'received'", file_id, filename)
        with suppress(BaseException):
            async with pool.acquire() as conn:
                await asyncio.wait_for(
                    conn.execute(
                        """
                        UPDATE block_smg_cdr.ingested_files
                        SET status = 'received', error_message = NULL
                        WHERE id = $1 AND status = 'processing'
                        """,
                        file_id,
                    ),
                    timeout=3.0,
                )
        raise
    except Exception as exc:
        logger.exception("Failed to ingest SMG CDR file #%d (%s)", file_id, filename)
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    UPDATE block_smg_cdr.ingested_files
                    SET status = 'error',
                        error_message = $2,
                        processed_at = NOW()
                    WHERE id = $1
                    """,
                    file_id,
                    str(exc)[:1000],
                )
        return {
            "status": "error",
            "file_id": file_id,
            "filename": filename,
            "error": str(exc),
        }


def prune_old_smg_spool_files(
    spool_dir: Path,
    retention_days: int,
    *,
    protected_paths: set[str] | None = None,
) -> int:
    """Remove archived SMG CDR files older than `retention_days`, preserving pending/unknown_source files."""
    archive_dir = spool_dir / "archive"
    if not archive_dir.is_dir():
        return 0
    protected = protected_paths or set()
    cutoff = time.time() - max(1, retention_days) * 86400.0
    removed = 0
    for root, _dirs, files in os.walk(archive_dir):
        for name in files:
            fpath = Path(root) / name
            if str(fpath) in protected:
                continue
            try:
                if fpath.stat().st_mtime < cutoff:
                    fpath.unlink()
                    removed += 1
            except OSError:
                pass
    for month_dir in sorted(archive_dir.iterdir()):
        if month_dir.is_dir():
            try:
                month_dir.rmdir()
            except OSError:
                pass
    if removed:
        logger.info("Pruned %d expired SMG CDR archive file(s) (> %d days)", removed, retention_days)
    return removed


async def startup_sync_smg_cdr(pool: asyncpg.Pool) -> int | None:
    """Recover stale 'processing' files and ensure `sources`, empty-file IP attribution, and stats are consistent."""
    async with pool.acquire() as conn:
        has_sources = await conn.fetchval(
            "SELECT to_regclass('block_smg_cdr.sources') IS NOT NULL"
        )
        if not has_sources:
            return None

    await recover_stale_processing_smg_files(pool)

    raw_settings = await get_group_settings_raw(pool, SMG_CDR_GROUP_ID)
    sources = parse_smg_sources(raw_settings)

    async with pool.acquire() as conn:
        async with conn.transaction():
            await sync_smg_sources_table_in_tx(conn, sources)
            await backfill_empty_files_by_ip_in_tx(conn)
            await rebuild_monthly_node_stats(conn, view_key=VIEW_KEY_RAW)
            await rebuild_monthly_node_stats(conn, view_key=VIEW_KEY_FILES)
            has_details = await conn.fetchval(
                "SELECT to_regclass('block_smg_cdr.cdr_details') IS NOT NULL"
            )
            if has_details:
                await rebuild_monthly_node_stats(conn, view_key=VIEW_KEY_DETAILS)
        return int(
            await conn.fetchval(
                """
                SELECT COALESCE(SUM(row_count), 0)::bigint
                FROM block_smg_cdr.monthly_node_stats
                WHERE view_key = $1
                """,
                VIEW_KEY_RAW,
            )
            or 0
        )


async def collect_pending_smg_cdr_files(
    ctx: CollectorContext,
    *,
    spool_dir: Path | None = None,
    force_prune: bool = False,
) -> int:
    """Process all queued (`received` and newly-matched `unknown_source`) SMG CDR files."""
    global _last_analyze_at
    resolved_spool = spool_dir or (Path(settings.oss_ftp_spool_dir) / "smg_cdr")
    raw_settings = await get_group_settings_raw(ctx.pool, SMG_CDR_GROUP_ID)
    options = parse_csv_options(raw_settings)
    sources = parse_smg_sources(raw_settings)
    sources_by_marker = {s.marker: s for s in sources}

    async with ctx.pool.acquire() as conn:
        async with conn.transaction():
            await sync_smg_sources_table_in_tx(conn, sources)

    await scan_orphaned_incoming_files(ctx.pool, resolved_spool)

    async with ctx.pool.acquire() as conn:
        pending_rows = await conn.fetch(
            """
            SELECT id, status, source_marker
            FROM block_smg_cdr.ingested_files
            WHERE status IN ('received', 'unknown_source')
            ORDER BY id ASC
            """
        )

    pending_ids: list[int] = []
    for row in pending_rows:
        st = str(row["status"])
        if st == "received":
            pending_ids.append(int(row["id"]))
        elif st == "unknown_source" and sources_by_marker:
            # Retry unknown_source files ONLY when all recorded missing markers are now configured
            # (blank-marker files with NULL source_marker cannot be resolved by adding sources).
            marker_str = str(row["source_marker"] or "").strip()
            parts = [part.strip() for part in marker_str.split(",") if part.strip()]
            if parts and all(part in sources_by_marker for part in parts):
                pending_ids.append(int(row["id"]))

    eq_desc_map = await fetch_equipment_description_by_number(ctx.pool) if pending_ids else {}
    inserted_any = False
    for fid in pending_ids:
        res = await ingest_smg_file_record(
            ctx.pool,
            fid,
            options,
            sources_by_marker,
            allow_retry_unknown=True,
            description_by_number=eq_desc_map,
        )
        if res.get("rows_inserted", 0) > 0:
            inserted_any = True

    now_mono = time.monotonic()
    spool_key = str(resolved_spool)
    if force_prune or (now_mono - _last_prune_by_spool.get(spool_key, 0.0)) >= _PRUNE_INTERVAL_SECONDS:
        async with ctx.pool.acquire() as conn:
            protected_rows = await conn.fetch(
                """
                SELECT spool_path
                FROM block_smg_cdr.ingested_files
                WHERE status IN ('received', 'processing', 'unknown_source')
                """
            )
            protected_paths = {str(r["spool_path"]) for r in protected_rows}

        await asyncio.to_thread(
            prune_old_smg_spool_files,
            resolved_spool,
            options.retention_days,
            protected_paths=protected_paths,
        )
        _last_prune_by_spool[spool_key] = now_mono

    async with ctx.pool.acquire() as conn:
        if inserted_any and (now_mono - _last_analyze_at) >= _ANALYZE_INTERVAL_SECONDS:
            await conn.execute("ANALYZE block_smg_cdr.raw_cdrs;")
            has_details = await conn.fetchval(
                "SELECT to_regclass('block_smg_cdr.cdr_details') IS NOT NULL"
            )
            if has_details:
                await conn.execute("ANALYZE block_smg_cdr.cdr_details;")
            _last_analyze_at = now_mono
        total_rows: int = int(
            await conn.fetchval(
                """
                SELECT COALESCE(SUM(row_count), 0)::bigint
                FROM block_smg_cdr.monthly_node_stats
                WHERE view_key = $1
                """,
                VIEW_KEY_RAW,
            )
            or 0
        )

    ctx.data_changed = inserted_any
    if inserted_any:
        await notify_smg_cdr_details_updated(ctx.pool)

    return total_rows
