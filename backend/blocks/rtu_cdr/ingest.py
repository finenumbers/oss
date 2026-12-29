from __future__ import annotations

import asyncio
import csv
import gzip
import hashlib
import io
import json
import logging
import os
import re
import shutil
import time
import uuid
import zipfile
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import asyncpg

from app.config import settings
from app.core.block_contract import CollectorContext, quote_ident
from app.core.migrations import MIGRATION_ADVISORY_LOCK_NS
from app.core.settings_store import get_group_settings_raw
from blocks.rtu.calls_collector import fetch_equipment_description_by_number
from blocks.rtu_cdr.calltrace_service import enrich_missing_calltraces_safe
from blocks.rtu_cdr.details_service import (
    CDR_DETAILS_WRITE_LOCK_KEY,
    ensure_rtu_cdr_details_partitions,
    notify_rtu_cdr_details_updated,
    sync_cdr_details_for_file_in_tx,
)
from blocks.rtu_cdr.marking_enrichment import (
    MarkingEnrichmentContext,
    fetch_marking_enrichment_context,
)
from blocks.variables.tariffs_service import TariffPrefixIndex, fetch_tariff_lookup_index
from blocks.rtu_cdr.ftp_config import CsvParseOptions, RTU_CDR_GROUP_ID, parse_csv_options
from blocks.rtu_cdr.month_scope import (
    VIEW_KEY_FILES,
    VIEW_KEY_RAW,
    increment_monthly_stats,
)
from blocks.rtu_cdr.schema import (
    RTU_CDR_COPY_COLUMNS,
    RTU_CDR_FIELD_MAP,
    coerce_rtu_cdr_row,
)

logger = logging.getLogger("oss.rtu_cdr.ingest")

_COPY_BATCH_SIZE = 50_000
_PRUNE_INTERVAL_SECONDS = 3600.0
_ANALYZE_INTERVAL_SECONDS = 900.0
_last_prune_by_spool: dict[str, float] = {}
_last_analyze_at: float = 0.0
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_TEMP_FILE_SUFFIXES = (".tmp", ".part", ".uploading", ".filepart", ".partial")
_COPY_COLUMNS_SQL = ", ".join(quote_ident(col) for col in RTU_CDR_COPY_COLUMNS)
_INSERT_FROM_STAGE_SQL = f"""
WITH ins AS (
    INSERT INTO block_rtu_cdr.raw_cdrs ({_COPY_COLUMNS_SQL})
    SELECT {_COPY_COLUMNS_SQL}
    FROM _rtu_cdr_stage
    ON CONFLICT (cdr_date, cdr_id) DO NOTHING
    RETURNING cdr_date
)
SELECT to_char(date_trunc('month', cdr_date), 'YYYY-MM') AS month_key, COUNT(*)::bigint AS cnt
FROM ins
GROUP BY 1
"""


@dataclass(frozen=True, slots=True)
class ParsedCdrFile:
    headers: tuple[str, ...]
    rows: list[tuple[int, list[str | None]]]
    encoding: str
    delimiter: str
    is_empty: bool


def is_temporary_upload_name(filename: str) -> bool:
    low = filename.strip().lower()
    if not low or low.startswith("."):
        return True
    return any(low.endswith(sfx) for sfx in _TEMP_FILE_SUFFIXES)


def is_rtu_ftp_probe_file(raw_bytes: bytes, filename: str) -> bool:
    """Detect Satel RTU MTT 2.2 FTP connection test probe file (e.g. `<md5>.txt` containing `Test`)."""
    if not raw_bytes or len(raw_bytes) > 32:
        return False
    try:
        text = raw_bytes.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        return False
    return text.lower() == "test"


def sanitize_spool_filename(filename: str) -> str:
    base = Path(filename).name.strip() or "cdr.csv"
    safe = _SAFE_FILENAME_RE.sub("_", base).strip("._")
    return (safe or "cdr.csv")[:180]


def compute_file_sha256(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


MAX_CDR_UNCOMPRESSED_BYTES = 512 * 1024 * 1024  # 512 MiB hard cap against zip/gzip bombs
_DECOMPRESS_CHUNK_BYTES = 1024 * 1024  # 1 MiB


def _read_stream_bounded(stream: Any, *, max_bytes: int, label: str) -> bytes:
    """Read a binary stream in chunks and abort immediately if decompressed size exceeds `max_bytes`."""
    buf = bytearray()
    while True:
        chunk = stream.read(_DECOMPRESS_CHUNK_BYTES)
        if not chunk:
            break
        if len(buf) + len(chunk) > max_bytes:
            raise ValueError(
                f"Распакованный размер {label} превышает допустимый лимит ({max_bytes // (1024 * 1024)} МБ)."
            )
        buf.extend(chunk)
    return bytes(buf)


def decompress_cdr_payload(
    raw_bytes: bytes,
    filename: str,
    *,
    max_bytes: int = MAX_CDR_UNCOMPRESSED_BYTES,
) -> bytes:
    """Transparently decompress .gz or .zip payloads with a strict decompressed size cap."""
    if not raw_bytes:
        return b""
    low = filename.lower()
    if low.endswith(".gz") or raw_bytes[:2] == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes), mode="rb") as gz:
            return _read_stream_bounded(gz, max_bytes=max_bytes, label=f"GZIP-архива {filename!r}")
    if low.endswith(".zip") or raw_bytes[:4] == b"PK\x03\x04":
        with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
            members = [m for m in zf.infolist() if not m.is_dir()]
            if not members:
                return b""
            chosen = next(
                (m for m in members if m.filename.lower().endswith((".csv", ".txt", ".cdr"))),
                members[0],
            )
            if chosen.file_size > max_bytes:
                raise ValueError(
                    f"Распакованный размер ZIP-архива {filename!r} превышает допустимый лимит "
                    f"({max_bytes // (1024 * 1024)} МБ)."
                )
            with zf.open(chosen, "r") as member_stream:
                return _read_stream_bounded(
                    member_stream,
                    max_bytes=max_bytes,
                    label=f"ZIP-архива {filename!r}",
                )
    if len(raw_bytes) > max_bytes:
        raise ValueError(
            f"Размер файла CDR {filename!r} превышает допустимый лимит ({max_bytes // (1024 * 1024)} МБ)."
        )
    return raw_bytes


def decode_cdr_text(raw_bytes: bytes, encoding_pref: str = "auto") -> tuple[str, str]:
    """Decode raw CDR bytes into text, removing UTF-8 BOM if present."""
    if not raw_bytes:
        return "", "utf-8"

    pref = (encoding_pref or "auto").strip().lower()
    if pref == "utf-8":
        return raw_bytes.decode("utf-8-sig", errors="replace"), "utf-8"
    if pref == "cp1251":
        text = raw_bytes.decode("cp1251", errors="replace")
        return text.lstrip("\ufeff"), "cp1251"

    try:
        return raw_bytes.decode("utf-8-sig"), "utf-8"
    except UnicodeDecodeError:
        text = raw_bytes.decode("cp1251", errors="replace")
        return text.lstrip("\ufeff"), "cp1251"


def _count_unquoted(line: str, delim: str, quotechar: str | None) -> int:
    in_quotes = False
    count = 0
    for ch in line:
        if quotechar and ch == quotechar:
            in_quotes = not in_quotes
        elif ch == delim and not in_quotes:
            count += 1
    return count


def detect_csv_delimiter(
    sample_line: str,
    delimiter_pref: str = ";",
    quotechar: str | None = '"',
) -> str:
    if delimiter_pref in (";", ",", "\t"):
        return delimiter_pref
    candidates = (";", ",", "\t")
    best_delim = ";"
    best_count = -1
    for cand in candidates:
        cnt = _count_unquoted(sample_line, cand, quotechar)
        if cnt > best_count:
            best_count = cnt
            best_delim = cand
    return best_delim


def normalize_csv_headers(raw_headers: Sequence[str]) -> list[str]:
    """Normalize CSV column headers, naming blanks and disambiguating duplicates deterministically."""
    normalized: list[str] = []
    seen_counts: dict[str, int] = {}
    for idx, raw in enumerate(raw_headers, start=1):
        clean = str(raw).lstrip("\ufeff").strip()
        if not clean:
            clean = f"Колонка {idx}"
        count = seen_counts.get(clean, 0) + 1
        seen_counts[clean] = count
        if count == 1:
            normalized.append(clean)
        else:
            candidate = f"{clean} ({count})"
            while candidate in seen_counts:
                count += 1
                candidate = f"{clean} ({count})"
            seen_counts[candidate] = 1
            normalized.append(candidate)
    return normalized


def parse_cdr_csv(
    raw_bytes: bytes,
    *,
    filename: str,
    options: CsvParseOptions | None = None,
) -> ParsedCdrFile:
    """Parse an RTU 2.2 CDR CSV file with a header row into normalized headers and rows."""
    opts = options or CsvParseOptions()
    unpacked = decompress_cdr_payload(raw_bytes, filename)
    text, detected_encoding = decode_cdr_text(unpacked, opts.encoding)

    if not text.strip():
        return ParsedCdrFile(
            headers=(),
            rows=[],
            encoding=detected_encoding,
            delimiter=";" if opts.delimiter == "auto" else opts.delimiter,
            is_empty=True,
        )

    first_non_empty = ""
    for line in text.splitlines():
        if line.strip():
            first_non_empty = line
            break

    qchar: str | None = None if opts.quotechar == "none" else opts.quotechar
    delimiter = detect_csv_delimiter(first_non_empty, opts.delimiter, qchar)

    reader_kwargs: dict[str, Any] = {"delimiter": delimiter}
    if qchar is None:
        reader_kwargs["quoting"] = csv.QUOTE_NONE
    else:
        reader_kwargs["quotechar"] = qchar
        reader_kwargs["quoting"] = csv.QUOTE_MINIMAL

    reader = csv.reader(io.StringIO(text, newline=""), **reader_kwargs)

    header_row: list[str] | None = None
    data_rows: list[tuple[int, list[str | None]]] = []
    max_width = 0

    for line_no, raw_row in enumerate(reader, start=1):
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
        data_rows.append((line_no, cleaned_cells))

    if header_row is None:
        return ParsedCdrFile(
            headers=(),
            rows=[],
            encoding=detected_encoding,
            delimiter=delimiter,
            is_empty=True,
        )

    if max_width > len(header_row):
        header_row = list(header_row) + [""] * (max_width - len(header_row))

    headers = tuple(normalize_csv_headers(header_row))
    width = len(headers)

    padded_rows: list[tuple[int, list[str | None]]] = []
    for line_no, cells in data_rows:
        if len(cells) < width:
            cells = cells + [None] * (width - len(cells))
        padded_rows.append((line_no, cells[:width]))

    return ParsedCdrFile(
        headers=headers,
        rows=padded_rows,
        encoding=detected_encoding,
        delimiter=delimiter,
        is_empty=len(padded_rows) == 0,
    )


def map_csv_headers_to_schema(
    headers: Sequence[str],
) -> tuple[dict[int, str], list[tuple[int, str]]]:
    """Partition CSV headers into canonical RTU 2.2 column indices and extra overflow headers."""
    header_to_canonical: dict[int, str] = {}
    extra_indices: list[tuple[int, str]] = []
    seen_canonical: set[str] = set()
    for idx, hdr in enumerate(headers):
        key = hdr.strip().lower()
        if key in RTU_CDR_FIELD_MAP and key not in seen_canonical:
            header_to_canonical[idx] = key
            seen_canonical.add(key)
        else:
            extra_indices.append((idx, hdr))
    return header_to_canonical, extra_indices


def archive_incoming_file(src_path: Path, spool_dir: Path, original_filename: str) -> Path:
    """Atomically move a received file into `<spool_dir>/archive/YYYY-MM/`."""
    now = datetime.now(timezone.utc)
    month_dir = spool_dir / "archive" / now.strftime("%Y-%m")
    month_dir.mkdir(parents=True, exist_ok=True)
    safe_name = sanitize_spool_filename(original_filename)
    unique_name = f"{now.strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:8]}_{safe_name}"
    dest = month_dir / unique_name
    shutil.move(str(src_path), str(dest))
    return dest


async def register_received_file(
    pool: asyncpg.Pool,
    *,
    filename: str,
    spool_path: str,
    remote_ip: str | None,
    size_bytes: int,
    sha256: str,
) -> int:
    """Insert a newly received FTP file into `block_rtu_cdr.ingested_files`."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                INSERT INTO block_rtu_cdr.ingested_files (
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
            await increment_monthly_stats(
                conn,
                view_key=VIEW_KEY_FILES,
                deltas={(rec_utc.year, rec_utc.month): 1},
            )
    return file_id


def _read_and_check_rtu_file(
    spool_path: Path,
    filename: str,
    options: CsvParseOptions,
) -> tuple[bool, ParsedCdrFile | None]:
    if not spool_path.is_file():
        raise FileNotFoundError(f"Файл не найден в хранилище spool: {spool_path}")
    raw_bytes = spool_path.read_bytes()
    if is_rtu_ftp_probe_file(raw_bytes, filename):
        return True, None
    return False, parse_cdr_csv(raw_bytes, filename=filename, options=options)


def _hash_and_archive_sync(entry: Path, spool_dir: Path) -> tuple[str, int, Path]:
    sha256, size_bytes = compute_file_sha256(entry)
    archived = archive_incoming_file(entry, spool_dir, entry.name)
    return sha256, size_bytes, archived


async def recover_stale_processing_rtu_files(pool: asyncpg.Pool) -> int:
    """Reset orphaned RTU files stuck in `'processing'` back to `'received'` after a crash."""
    async with pool.acquire() as conn:
        has_table = await conn.fetchval(
            "SELECT to_regclass('block_rtu_cdr.ingested_files') IS NOT NULL"
        )
        if not has_table:
            return 0
        tag = await conn.execute(
            """
            UPDATE block_rtu_cdr.ingested_files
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
        logger.warning("Recovered %d orphaned RTU CDR file(s) from 'processing' state", recovered)
    return recovered


async def startup_sync_rtu_cdr(pool: asyncpg.Pool) -> int | None:
    """Recover stale `'processing'` files on worker startup and return current raw CDR row count."""
    await recover_stale_processing_rtu_files(pool)
    async with pool.acquire() as conn:
        has_stats = await conn.fetchval(
            "SELECT to_regclass('block_rtu_cdr.monthly_stats') IS NOT NULL"
        )
        if not has_stats:
            return None
        return int(
            await conn.fetchval(
                """
                SELECT COALESCE(SUM(row_count), 0)::bigint
                FROM block_rtu_cdr.monthly_stats
                WHERE view_key = $1
                """,
                VIEW_KEY_RAW,
            )
            or 0
        )


async def scan_orphaned_incoming_files(
    pool: asyncpg.Pool,
    spool_dir: Path,
) -> int:
    """Recover any completed files left in `<spool_dir>/incoming/` (e.g. if DB was briefly down)."""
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
            logger.exception("Failed to recover orphaned incoming CDR file %s", entry)
    return recovered


async def ingest_file_record(
    pool: asyncpg.Pool,
    file_id: int,
    options: CsvParseOptions,
    *,
    description_by_number: Mapping[str, str] | None = None,
    tariff_index: TariffPrefixIndex | None = None,
    marking_ctx: MarkingEnrichmentContext | None = None,
) -> dict[str, Any]:
    """Parse and load one `received` row from `block_rtu_cdr.ingested_files` into partitioned `raw_cdrs`."""
    async with pool.acquire() as conn:
        file_row = await conn.fetchrow(
            """
            UPDATE block_rtu_cdr.ingested_files
            SET status = 'processing', error_message = NULL
            WHERE id = $1 AND status = 'received'
            RETURNING id, filename, spool_path, sha256, size_bytes, received_at
            """,
            file_id,
        )
    if file_row is None:
        return {"status": "skipped", "file_id": file_id}

    filename = str(file_row["filename"])
    spool_path = Path(str(file_row["spool_path"]))
    sha256 = str(file_row["sha256"])
    file_rec_utc = file_row["received_at"].astimezone(timezone.utc)
    file_month = (file_rec_utc.year, file_rec_utc.month)

    try:
        # Early SHA-256 deduplication BEFORE reading/decompressing/parsing the file
        async with pool.acquire() as conn:
            dup_row = await conn.fetchrow(
                """
                SELECT
                    id,
                    detected_encoding,
                    detected_delimiter,
                    headers_count,
                    headers_preview,
                    headers_json,
                    rows_total
                FROM block_rtu_cdr.ingested_files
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
                        UPDATE block_rtu_cdr.ingested_files
                        SET status = 'duplicate',
                            detected_encoding = $2,
                            detected_delimiter = $3,
                            headers_count = $4,
                            headers_preview = $5,
                            headers_json = $6,
                            rows_total = $7,
                            rows_inserted = 0,
                            error_message = $8,
                            processed_at = NOW()
                        WHERE id = $1
                        """,
                        file_id,
                        dup_row["detected_encoding"],
                        dup_row["detected_delimiter"],
                        dup_row["headers_count"],
                        dup_row["headers_preview"],
                        dup_row["headers_json"],
                        dup_row["rows_total"],
                        f"Дубликат ранее загруженного файла #{dup_row['id']}",
                    )
                return {
                    "status": "duplicate",
                    "file_id": file_id,
                    "filename": filename,
                    "rows_inserted": 0,
                }

        is_probe, parsed = await asyncio.to_thread(
            _read_and_check_rtu_file,
            spool_path,
            filename,
            options,
        )

        # Detect RTU 2.2 FTP connection test probe file ("Test") before CSV parsing
        if is_probe:
            async with pool.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE block_rtu_cdr.ingested_files
                    SET status = 'probe',
                        detected_encoding = 'utf-8',
                        detected_delimiter = NULL,
                        headers_count = 0,
                        headers_preview = NULL,
                        headers_json = '[]'::jsonb,
                        rows_total = 0,
                        rows_inserted = 0,
                        error_message = 'Тестовый файл проверки подключения FTP от РТУ',
                        processed_at = NOW()
                    WHERE id = $1
                    """,
                    file_id,
                )
            logger.info("Recorded RTU FTP probe file #%d (%s)", file_id, filename)
            return {
                "status": "probe",
                "file_id": file_id,
                "filename": filename,
                "rows_inserted": 0,
            }

        assert parsed is not None
        headers_preview = ", ".join(parsed.headers) if parsed.headers else None
        headers_json = json.dumps(list(parsed.headers), ensure_ascii=False)

        if parsed.is_empty:
            async with pool.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE block_rtu_cdr.ingested_files
                    SET status = 'empty',
                        detected_encoding = $2,
                        detected_delimiter = $3,
                        headers_count = $4,
                        headers_preview = $5,
                        headers_json = $6::jsonb,
                        rows_total = 0,
                        rows_inserted = 0,
                        error_message = NULL,
                        processed_at = NOW()
                    WHERE id = $1
                    """,
                    file_id,
                    parsed.encoding,
                    parsed.delimiter,
                    len(parsed.headers),
                    headers_preview,
                    headers_json,
                )
            return {
                "status": "empty",
                "file_id": file_id,
                "filename": filename,
                "rows_inserted": 0,
            }

        header_to_canonical, extra_indices = map_csv_headers_to_schema(parsed.headers)
        if not header_to_canonical:
            raise ValueError(
                "В заголовках CSV не найдено ни одного известного столбца CDR РТУ 2.2 "
                f"(обнаружено: {headers_preview or 'нет заголовков'})"
            )

        months: set[tuple[int, int]] = set()
        typed_records: list[tuple[Any, ...]] = []
        min_cdr_date: datetime | None = None
        max_cdr_date: datetime | None = None
        for line_no, cells in parsed.rows:
            cdr_date, record = coerce_rtu_cdr_row(
                file_id=file_id,
                filename=filename,
                line_no=line_no,
                headers=parsed.headers,
                cells=cells,
                header_to_canonical=header_to_canonical,
                extra_indices=extra_indices,
            )
            months.add((cdr_date.year, cdr_date.month))
            if min_cdr_date is None or cdr_date < min_cdr_date:
                min_cdr_date = cdr_date
            if max_cdr_date is None or cdr_date > max_cdr_date:
                max_cdr_date = cdr_date
            typed_records.append(record)

        eq_desc_map = (
            description_by_number
            if description_by_number is not None
            else await fetch_equipment_description_by_number(pool)
        )
        eff_tariff_index = (
            tariff_index
            if tariff_index is not None
            else await fetch_tariff_lookup_index(pool)
        )

        async with pool.acquire() as conn:
            # Ensure monthly partitions in separate short autocommit statements BEFORE bulk COPY tx
            # so ACCESS EXCLUSIVE DDL lock is never held across COPY/details generation.
            for year, month in sorted(months):
                await conn.execute(
                    "SELECT block_rtu_cdr.ensure_raw_cdrs_partition($1::timestamp)",
                    datetime(year, month, 1, 0, 0, 0),
                )
            await ensure_rtu_cdr_details_partitions(conn, months)

            async with conn.transaction():
                # Serialize against concurrent recalculate_cdr_details / recalculate_cdr_marking
                await conn.execute(
                    "SELECT pg_advisory_xact_lock($1, hashtext($2))",
                    MIGRATION_ADVISORY_LOCK_NS,
                    CDR_DETAILS_WRITE_LOCK_KEY,
                )
                # Re-check file-level deduplication by SHA-256 inside transaction
                dup_id = await conn.fetchval(
                    """
                    SELECT id
                    FROM block_rtu_cdr.ingested_files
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
                        UPDATE block_rtu_cdr.ingested_files
                        SET status = 'duplicate',
                            detected_encoding = $2,
                            detected_delimiter = $3,
                            headers_count = $4,
                            headers_preview = $5,
                            headers_json = $6::jsonb,
                            rows_total = $7,
                            rows_inserted = 0,
                            error_message = $8,
                            processed_at = NOW()
                        WHERE id = $1
                        """,
                        file_id,
                        parsed.encoding,
                        parsed.delimiter,
                        len(parsed.headers),
                        headers_preview,
                        headers_json,
                        len(parsed.rows),
                        f"Дубликат ранее загруженного файла #{dup_id}",
                    )
                    return {
                        "status": "duplicate",
                        "file_id": file_id,
                        "filename": filename,
                        "rows_inserted": 0,
                    }

                # COPY into a transaction-local staging table, then INSERT with row-level dedup
                await conn.execute(
                    f"""
                    CREATE TEMP TABLE _rtu_cdr_stage ON COMMIT DROP AS
                    SELECT {_COPY_COLUMNS_SQL}
                    FROM block_rtu_cdr.raw_cdrs
                    WHERE FALSE
                    """
                )

                for start in range(0, len(typed_records), _COPY_BATCH_SIZE):
                    batch = typed_records[start : start + _COPY_BATCH_SIZE]
                    await conn.copy_records_to_table(
                        "_rtu_cdr_stage",
                        records=batch,
                        columns=RTU_CDR_COPY_COLUMNS,
                    )

                ins_rows = await conn.fetch(_INSERT_FROM_STAGE_SQL)
                raw_deltas = {
                    str(r["month_key"]): int(r["cnt"])
                    for r in ins_rows
                    if int(r["cnt"] or 0) > 0
                }
                loaded_count = sum(raw_deltas.values())
                if loaded_count > 0:
                    await increment_monthly_stats(
                        conn,
                        view_key=VIEW_KEY_RAW,
                        deltas=raw_deltas,
                    )
                    await sync_cdr_details_for_file_in_tx(
                        conn,
                        file_id=file_id,
                        description_by_number=eq_desc_map,
                        tariff_index=eff_tariff_index,
                        marking_ctx=marking_ctx,
                        min_cdr_date=min_cdr_date,
                        max_cdr_date=max_cdr_date,
                        ensure_partitions=False,
                    )
                note = None
                if loaded_count == 0 and len(parsed.rows) > 0:
                    note = "Все строки уже присутствуют в БД (дедупликация по cdr_id)"
                elif loaded_count < len(parsed.rows):
                    skipped = len(parsed.rows) - loaded_count
                    note = f"Пропущено дубликатов по cdr_id: {skipped}"

                await conn.execute(
                    """
                    UPDATE block_rtu_cdr.ingested_files
                    SET status = 'loaded',
                        detected_encoding = $2,
                        detected_delimiter = $3,
                        headers_count = $4,
                        headers_preview = $5,
                        headers_json = $6::jsonb,
                        rows_total = $7,
                        rows_inserted = $8,
                        error_message = $9,
                        processed_at = NOW()
                    WHERE id = $1
                    """,
                    file_id,
                    parsed.encoding,
                    parsed.delimiter,
                    len(parsed.headers),
                    headers_preview,
                    headers_json,
                    len(parsed.rows),
                    loaded_count,
                    note,
                )

        logger.info(
            "Ingested RTU CDR file #%d (%s): rows=%d/%d, columns=%d, extra=%d, encoding=%s, delim=%r",
            file_id,
            filename,
            loaded_count,
            len(parsed.rows),
            len(header_to_canonical),
            len(extra_indices),
            parsed.encoding,
            parsed.delimiter,
        )
        return {
            "status": "loaded",
            "file_id": file_id,
            "filename": filename,
            "rows_inserted": loaded_count,
            "columns": len(parsed.headers),
        }
    except asyncio.CancelledError:
        logger.warning("RTU CDR file #%d (%s) ingest cancelled; resetting to 'received'", file_id, filename)
        with suppress(BaseException):
            async with pool.acquire() as conn:
                await asyncio.wait_for(
                    conn.execute(
                        """
                        UPDATE block_rtu_cdr.ingested_files
                        SET status = 'received', error_message = NULL
                        WHERE id = $1 AND status = 'processing'
                        """,
                        file_id,
                    ),
                    timeout=3.0,
                )
        raise
    except Exception as exc:
        logger.exception("Failed to ingest RTU CDR file #%d (%s)", file_id, filename)
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE block_rtu_cdr.ingested_files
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


def prune_old_spool_files(
    spool_dir: Path,
    retention_days: int,
    *,
    protected_paths: set[str] | None = None,
) -> int:
    """Remove archived raw CDR files older than `retention_days` (preserving pending/processing files)."""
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
        logger.info("Pruned %d expired RTU CDR archive file(s) (> %d days)", removed, retention_days)
    return removed


async def collect_pending_rtu_cdr_files(
    ctx: CollectorContext,
    *,
    spool_dir: Path | None = None,
    force_prune: bool = False,
) -> int:
    """Process all queued FTP CDR files into `block_rtu_cdr.raw_cdrs` and prune expired spool files."""
    global _last_analyze_at
    resolved_spool = spool_dir or Path(settings.oss_ftp_spool_dir)
    raw_settings = await get_group_settings_raw(ctx.pool, RTU_CDR_GROUP_ID)
    options = parse_csv_options(raw_settings)

    await scan_orphaned_incoming_files(ctx.pool, resolved_spool)

    async with ctx.pool.acquire() as conn:
        pending_ids = [
            int(r["id"])
            for r in await conn.fetch(
                """
                SELECT id
                FROM block_rtu_cdr.ingested_files
                WHERE status = 'received'
                ORDER BY id ASC
                """
            )
        ]

    eq_desc_map = await fetch_equipment_description_by_number(ctx.pool) if pending_ids else {}
    tariff_index = await fetch_tariff_lookup_index(ctx.pool) if pending_ids else ()
    marking_ctx = await fetch_marking_enrichment_context(ctx.pool) if pending_ids else None
    inserted_any = False
    for fid in pending_ids:
        res = await ingest_file_record(
            ctx.pool,
            fid,
            options,
            description_by_number=eq_desc_map,
            tariff_index=tariff_index,
            marking_ctx=marking_ctx,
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
                FROM block_rtu_cdr.ingested_files
                WHERE status IN ('received', 'processing')
                """
            )
            protected_paths = {str(r["spool_path"]) for r in protected_rows}

        await asyncio.to_thread(
            prune_old_spool_files,
            resolved_spool,
            options.retention_days,
            protected_paths=protected_paths,
        )
        _last_prune_by_spool[spool_key] = now_mono

    async with ctx.pool.acquire() as conn:
        if inserted_any and (now_mono - _last_analyze_at) >= _ANALYZE_INTERVAL_SECONDS:
            await conn.execute("ANALYZE block_rtu_cdr.raw_cdrs; ANALYZE block_rtu_cdr.cdr_details;")
            _last_analyze_at = now_mono
        total_rows: int = int(
            await conn.fetchval(
                """
                SELECT COALESCE(SUM(row_count), 0)::bigint
                FROM block_rtu_cdr.monthly_stats
                WHERE view_key = $1
                """,
                VIEW_KEY_RAW,
            )
            or 0
        )

    ctx.data_changed = inserted_any
    if inserted_any:
        await notify_rtu_cdr_details_updated(ctx.pool, preserve_running=True)
        await enrich_missing_calltraces_safe(ctx.pool, notify=True)

    return total_rows
