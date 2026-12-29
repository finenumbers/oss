from __future__ import annotations

import asyncio
import csv
import io
import logging
import os
from pathlib import Path
from typing import Sequence

import asyncpg
import httpx

from app.core.block_contract import CollectorContext

logger = logging.getLogger("oss.directories.numbering")
NUMBERING_BULK_TIMEOUT_SECONDS = 300.0
_NUMBERING_LOCK_KEY = "block_directories.numbering_resource"
_MAX_INN_LENGTH = 20

NUMBERING_CSV_URLS: tuple[tuple[str, str], ...] = (
    ("ABC-3xx.csv", "https://opendata.digital.gov.ru/downloads/ABC-3xx.csv"),
    ("ABC-4xx.csv", "https://opendata.digital.gov.ru/downloads/ABC-4xx.csv"),
    ("ABC-8xx.csv", "https://opendata.digital.gov.ru/downloads/ABC-8xx.csv"),
    ("DEF-9xx.csv", "https://opendata.digital.gov.ru/downloads/DEF-9xx.csv"),
)

# Tuple matching COPY column order
NumberingRecord = tuple[str, str, str, int, str, str, str, int, int, str]

COPY_COLUMNS: tuple[str, ...] = (
    "code",
    "range_from",
    "range_to",
    "capacity",
    "operator",
    "gar_territory",
    "inn",
    "full_from",
    "full_to",
    "source_file",
)


def _decode_csv_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _clean_cell(value: str | None) -> str:
    return (value or "").strip()


def _detect_column_indices(header: list[str]) -> dict[str, int | None]:
    """Detect column indices dynamically for both 7-col and 8-col official Mintsifry CSV headers."""
    normalized = [h.strip().lower().replace("ё", "е") for h in header]
    idx: dict[str, int | None] = {
        "code": 0,
        "range_from": 1,
        "range_to": 2,
        "capacity": 3,
        "operator": 4,
        "region": None,
        "gar_territory": None,
        "inn": None,
    }

    for i, name in enumerate(normalized):
        if "авс" in name or "abc" in name or "def" in name or name == "код":
            idx["code"] = i
        elif name in ("от", "начало") or name.startswith("от "):
            idx["range_from"] = i
        elif name in ("до", "конец") or name.startswith("до "):
            idx["range_to"] = i
        elif "емкость" in name:
            idx["capacity"] = i
        elif "оператор" in name:
            idx["operator"] = i
        elif "гар" in name:
            idx["gar_territory"] = i
        elif "регион" in name:
            idx["region"] = i
        elif "инн" in name:
            idx["inn"] = i

    if idx["gar_territory"] is None:
        if len(header) >= 8:
            idx["region"] = 5
            idx["gar_territory"] = 6
            idx["inn"] = 7 if idx["inn"] is None else idx["inn"]
        elif len(header) == 7:
            idx["gar_territory"] = 5
            idx["inn"] = 6 if idx["inn"] is None else idx["inn"]
        elif len(header) >= 6:
            idx["gar_territory"] = 5

    return idx


def parse_numbering_csv(raw_bytes: bytes, source_file: str) -> list[NumberingRecord]:
    """Parse every valid row from an official opendata.digital.gov.ru ABC/DEF CSV."""
    text = _decode_csv_bytes(raw_bytes)
    reader = csv.reader(io.StringIO(text), delimiter=";")

    header: list[str] | None = None
    for row in reader:
        if any(cell.strip() for cell in row):
            header = row
            break
    if header is None:
        return []

    first_cell = header[0].strip()
    has_header = not first_cell.isdigit()
    col_idx = _detect_column_indices(header) if has_header else {
        "code": 0,
        "range_from": 1,
        "range_to": 2,
        "capacity": 3,
        "operator": 4,
        "region": 5 if len(header) >= 8 else None,
        "gar_territory": 6 if len(header) >= 8 else 5,
        "inn": 7 if len(header) >= 8 else (6 if len(header) == 7 else None),
    }

    expected_len = len(header)
    records: list[NumberingRecord] = []

    def process_row(raw_row: list[str]) -> None:
        if not raw_row or not any(c.strip() for c in raw_row):
            return
        if len(raw_row) < 6:
            return

        code_idx = col_idx["code"] if col_idx["code"] is not None else 0
        from_idx = col_idx["range_from"] if col_idx["range_from"] is not None else 1
        to_idx = col_idx["range_to"] if col_idx["range_to"] is not None else 2
        cap_idx = col_idx["capacity"] if col_idx["capacity"] is not None else 3
        op_idx = col_idx["operator"] if col_idx["operator"] is not None else 4

        code_raw = _clean_cell(raw_row[code_idx]) if code_idx < len(raw_row) else ""
        from_raw = _clean_cell(raw_row[from_idx]) if from_idx < len(raw_row) else ""
        to_raw = _clean_cell(raw_row[to_idx]) if to_idx < len(raw_row) else ""
        cap_raw = _clean_cell(raw_row[cap_idx]) if cap_idx < len(raw_row) else ""

        if not (code_raw.isdigit() and from_raw.isdigit() and to_raw.isdigit()):
            return
        if len(code_raw) > 3 or len(from_raw) > 7 or len(to_raw) > 7:
            return

        code = code_raw.zfill(3)
        range_from = from_raw.zfill(7)
        range_to = to_raw.zfill(7)
        from_int = int(range_from)
        to_int = int(range_to)
        if from_int > to_int:
            return
        try:
            capacity = int(cap_raw)
            if capacity <= 0:
                capacity = to_int - from_int + 1
        except ValueError:
            capacity = to_int - from_int + 1

        # Handle occasional rows with unescaped semicolons in territory/operator:
        # INN is always the rightmost column when present.
        row = raw_row
        if len(row) > expected_len and expected_len >= 7:
            inn_val = _clean_cell(row[-1])
            operator = _clean_cell(row[op_idx]) if op_idx < len(row) else ""
            middle_start = op_idx + 1
            if col_idx["region"] is not None and col_idx["gar_territory"] is not None:
                region_val = _clean_cell(row[middle_start]) if middle_start < len(row) else ""
                gar_val = "; ".join(c.strip() for c in row[middle_start + 1 : -1] if c.strip())
            else:
                region_val = ""
                gar_val = "; ".join(c.strip() for c in row[middle_start:-1] if c.strip())
        else:
            operator = _clean_cell(row[op_idx]) if op_idx < len(row) else ""
            reg_idx = col_idx["region"]
            gar_idx = col_idx["gar_territory"]
            inn_idx = col_idx["inn"]
            region_val = _clean_cell(row[reg_idx]) if (reg_idx is not None and reg_idx < len(row)) else ""
            gar_val = _clean_cell(row[gar_idx]) if (gar_idx is not None and gar_idx < len(row)) else ""
            inn_val = _clean_cell(row[inn_idx]) if (inn_idx is not None and inn_idx < len(row)) else ""

        if (not gar_val or gar_val == "-") and region_val and region_val != "-":
            gar_territory = region_val
        elif gar_val == "-":
            gar_territory = ""
        else:
            gar_territory = gar_val

        if inn_val == "-":
            inn_val = ""
        elif len(inn_val) > _MAX_INN_LENGTH:
            inn_val = inn_val[:_MAX_INN_LENGTH]

        full_from = int(f"{code}{range_from}")
        full_to = int(f"{code}{range_to}")

        records.append(
            (
                code,
                range_from,
                range_to,
                capacity,
                operator,
                gar_territory,
                inn_val,
                full_from,
                full_to,
                source_file,
            )
        )

    if not has_header:
        process_row(header)
    for row in reader:
        process_row(row)

    return records


def _resolve_ssl_verify() -> bool | str:
    ca_bundle = os.getenv("OSS_NUMBERING_CA_BUNDLE", "").strip()
    if ca_bundle:
        return ca_bundle
    # Russian Trusted Root CA is installed in the container trust store (SSL_CERT_FILE),
    # so TLS verification is enabled by default.
    return os.getenv("OSS_NUMBERING_SSL_VERIFY", "true").strip().lower() in ("1", "true", "yes")


async def fetch_all_numbering_csvs() -> list[NumberingRecord]:
    """Fetch and parse all 4 official Mintsifry CSVs (or read from OSS_NUMBERING_LOCAL_DIR if set)."""
    local_dir_env = os.getenv("OSS_NUMBERING_LOCAL_DIR", "").strip()
    if local_dir_env:
        local_dir = Path(local_dir_env)
        if local_dir.is_dir():
            all_records: list[NumberingRecord] = []
            for filename, _url in NUMBERING_CSV_URLS:
                path = local_dir / filename
                if not path.is_file():
                    raise FileNotFoundError(f"Expected local CSV file missing: {path}")
                raw_local = await asyncio.to_thread(path.read_bytes)
                parsed = await asyncio.to_thread(parse_numbering_csv, raw_local, filename)
                if not parsed:
                    raise RuntimeError(f"Local CSV {path} parsed 0 valid rows")
                logger.info("Parsed local %s: %d rows", filename, len(parsed))
                all_records.extend(parsed)
            if not all_records:
                raise RuntimeError(f"Local directory {local_dir} produced 0 valid numbering rows")
            return all_records

    timeout = float(os.getenv("OSS_NUMBERING_TIMEOUT_SECONDS", "120"))
    proxy = os.getenv("OSS_NUMBERING_PROXY_URL", "").strip() or None
    verify = _resolve_ssl_verify()

    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Finenumbers-OSS/0.1",
        "Accept": "text/csv,text/plain,*/*",
    }

    all_records = []
    async with httpx.AsyncClient(
        verify=verify,
        proxy=proxy,
        timeout=httpx.Timeout(timeout, connect=20.0),
        follow_redirects=True,
        headers=headers,
    ) as client:
        for filename, url in NUMBERING_CSV_URLS:
            logger.info("Downloading %s from %s", filename, url)
            resp: httpx.Response | None = None
            for attempt in range(3):
                try:
                    resp = await client.get(url)
                    if resp.status_code >= 500 and attempt < 2:
                        logger.warning(
                            "Transient HTTP %d downloading %s (attempt %d/3); retrying...",
                            resp.status_code,
                            filename,
                            attempt + 1,
                        )
                        await asyncio.sleep(1.0 * (attempt + 1))
                        continue
                    resp.raise_for_status()
                    break
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    if attempt < 2:
                        logger.warning(
                            "Transient network error downloading %s (attempt %d/3): %s; retrying...",
                            filename,
                            attempt + 1,
                            exc,
                        )
                        await asyncio.sleep(1.0 * (attempt + 1))
                        continue
                    raise
            assert resp is not None
            parsed = await asyncio.to_thread(parse_numbering_csv, resp.content, filename)
            if not parsed:
                raise RuntimeError(f"Downloaded {filename} from {url}, but parsed 0 valid rows")
            logger.info("Parsed %s: %d rows", filename, len(parsed))
            all_records.extend(parsed)

    return all_records


async def replace_numbering_table(
    pool: asyncpg.Pool,
    records: Sequence[NumberingRecord],
) -> int:
    """Atomically replace block_directories.numbering_resource via advisory-locked DELETE + COPY (MVCC-safe)."""
    if not records:
        raise ValueError(
            "Список записей реестра нумерации пуст (0 строк) — замена рабочей таблицы отменена."
        )
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1))",
                _NUMBERING_LOCK_KEY,
            )
            await conn.execute(
                "DELETE FROM block_directories.numbering_resource",
                timeout=NUMBERING_BULK_TIMEOUT_SECONDS,
            )
            await conn.execute(
                "SELECT setval(pg_get_serial_sequence('block_directories.numbering_resource', 'id'), 1, false)"
            )
            batch_size = 50_000
            for start in range(0, len(records), batch_size):
                batch = records[start : start + batch_size]
                await conn.copy_records_to_table(
                    "numbering_resource",
                    schema_name="block_directories",
                    records=batch,
                    columns=COPY_COLUMNS,
                    timeout=NUMBERING_BULK_TIMEOUT_SECONDS,
                )
        await conn.execute(
            "ANALYZE block_directories.numbering_resource",
            timeout=NUMBERING_BULK_TIMEOUT_SECONDS,
        )

    try:
        from blocks.management.rtu_numbers_service import rebuild_rtu_numbers_and_notify

        await rebuild_rtu_numbers_and_notify(pool)
    except Exception:  # noqa: BLE001
        logger.warning(
            "Post-sync of block_management.rtu_numbers after numbering load failed",
            exc_info=True,
        )

    try:
        from blocks.variables.marking_service import sync_marking_and_notify

        await sync_marking_and_notify(pool)
    except Exception:  # noqa: BLE001
        logger.warning(
            "Post-sync of block_variables.marking after numbering load failed",
            exc_info=True,
        )

    try:
        from blocks.numbering.sync_service import enqueue_numbering_reenrich_if_nonempty

        await enqueue_numbering_reenrich_if_nonempty(pool)
    except Exception:  # noqa: BLE001
        logger.warning(
            "Post-sync enqueue for block_numbering after Mintsifry numbering load failed",
            exc_info=True,
        )

    try:
        from blocks.numbering.sync_service import enqueue_finenumbers_sync_if_configured

        await enqueue_finenumbers_sync_if_configured(pool)
    except Exception:  # noqa: BLE001
        logger.warning(
            "Post-sync enqueue for Finenumbers numbering after Mintsifry numbering load failed",
            exc_info=True,
        )

    try:
        from blocks.rtu_cdr.details_service import enqueue_rtu_cdr_marking_current_month_recalc

        await enqueue_rtu_cdr_marking_current_month_recalc(pool, reason="Mintsifry numbering load")
    except Exception:  # noqa: BLE001
        logger.warning(
            "Post-sync enqueue for block_rtu_cdr marking after Mintsifry numbering load failed",
            exc_info=True,
        )

    return len(records)


async def collect_numbering_resource(ctx: CollectorContext) -> int:
    """Collector entrypoint for worker: downloads all 4 Mintsifry CSVs and atomically loads them."""
    records = await fetch_all_numbering_csvs()
    total = await replace_numbering_table(ctx.pool, records)
    logger.info("Loaded %d total rows into block_directories.numbering_resource", total)
    return total
