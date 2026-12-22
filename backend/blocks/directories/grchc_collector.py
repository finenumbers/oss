from __future__ import annotations

import asyncio
import csv
import io
import logging
import os
import re
import socket
import tempfile
import zipfile
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import quote

import asyncpg
import httpx

from app.core.block_contract import CollectorContext
from app.core.settings_store import get_group_settings_raw

logger = logging.getLogger("oss.directories.grchc_ip")

GEOIP_BASE_URL = "https://geoip.noc.gov.ru"
GEOIP_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
GEOIP_ARCHIVE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.zip$")
GRCHC_BULK_TIMEOUT_SECONDS = 1800.0
MAX_GEOIP_ARCHIVE_BYTES = 512 * 1024 * 1024  # 512 MiB hard safety cap per archive
_GRCHC_LOAD_LOCK_KEY = "block_directories.grchc_ip"
_DROP_STAGING_SQL = """
DROP TABLE IF EXISTS
    block_directories.grchc_ip_blocks_staging,
    block_directories.grchc_locations_staging,
    block_directories.grchc_asns_staging,
    block_directories.grchc_unfiltered_facets_staging
"""


def validate_geoip_archive_filename(raw_name: object) -> str:
    """Strictly validate remote GeoIP archive filename to prevent Path Traversal (C-3)."""
    if not isinstance(raw_name, str):
        raise ValueError(f"Некорректный тип имени архива ГРЧЦ: {type(raw_name).__name__}")
    fname = raw_name.strip()
    if (
        not fname
        or len(fname) > 200
        or fname.startswith(".")
        or ".." in fname
        or not GEOIP_ARCHIVE_FILENAME_RE.match(fname)
    ):
        raise ValueError(f"Недопустимое имя архива ГРЧЦ: {raw_name!r}")
    return fname


def safe_geoip_archive_dest(tmp_path: Path, raw_name: object) -> tuple[str, Path]:
    """Validate filename and ensure the resolved destination stays strictly inside tmp_path."""
    fname = validate_geoip_archive_filename(raw_name)
    resolved_root = tmp_path.resolve()
    dest = (resolved_root / fname).resolve()
    if dest.parent != resolved_root:
        raise ValueError(f"Обнаружен выход пути архива ГРЧЦ за пределы каталога: {raw_name!r}")
    return fname, dest

LocationRecord = tuple[int, str | None, str | None, str | None, str | None]


def _conn_is_open(conn: Any) -> bool:
    is_closed = getattr(conn, "is_closed", None)
    return not (callable(is_closed) and is_closed())


def _clean_opt(val: str | None) -> str | None:
    if val is None:
        return None
    s = val.strip()
    return s if s else None


def _escape_copy_text(val: str | None) -> str:
    if val is None:
        return r"\N"
    return (
        val.replace("\\", "\\\\")
        .replace("\t", "\\t")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )


def _cidr_to_range(cidr_str: str, af: int, bits: int) -> tuple[int, int]:
    slash = cidr_str.find("/")
    if slash == -1:
        ip_int = int.from_bytes(socket.inet_pton(af, cidr_str), "big")
        return ip_int, ip_int
    ip_part = cidr_str[:slash]
    prefix_len = int(cidr_str[slash + 1 :])
    if prefix_len < 0 or prefix_len > bits:
        raise ValueError(f"Invalid CIDR prefix length {prefix_len} for {bits}-bit address: {cidr_str!r}")
    raw_int = int.from_bytes(socket.inet_pton(af, ip_part), "big")
    host_bits = bits - prefix_len
    if host_bits <= 0:
        return raw_int, raw_int
    host_mask = (1 << host_bits) - 1
    start = raw_int & ~host_mask
    return start, start | host_mask


def _cidr_start_int(cidr_str: str, af: int) -> int:
    slash = cidr_str.find("/")
    ip_part = cidr_str if slash == -1 else cidr_str[:slash]
    return int.from_bytes(socket.inet_pton(af, ip_part), "big")


@dataclass(slots=True)
class DisjointIntervalIndex:
    """Strictly disjoint sorted IP range index supporting O(1) sequential + O(log M) random LPM lookup."""

    starts: list[int]
    ends: list[int]
    asns: list[int]
    _cursor: int = 0

    def lookup(self, ip_int: int) -> int | None:
        n = len(self.starts)
        if n == 0:
            return None

        idx = self._cursor
        if idx < n and self.starts[idx] <= ip_int:
            if ip_int <= self.ends[idx]:
                return self.asns[idx]
            nxt = idx + 1
            if nxt < n and self.starts[nxt] <= ip_int <= self.ends[nxt]:
                self._cursor = nxt
                return self.asns[nxt]

        pos = bisect_right(self.starts, ip_int) - 1
        if pos >= 0:
            self._cursor = pos
            if ip_int <= self.ends[pos]:
                return self.asns[pos]
        return None


def flatten_cidr_asn_intervals(intervals: list[tuple[int, int, int]]) -> DisjointIntervalIndex:
    """Flatten nested CIDR ASN intervals into strictly disjoint ranges with longest-prefix priority."""
    if not intervals:
        return DisjointIntervalIndex([], [], [])

    # Sort outer/wider intervals first: start ASC, end DESC
    intervals.sort(key=lambda x: (x[0], -x[1]))

    stack: list[tuple[int, int, int]] = []
    out_starts: list[int] = []
    out_ends: list[int] = []
    out_asns: list[int] = []
    cursor = -1

    def emit(s: int, e: int, asn: int) -> None:
        if s > e:
            return
        if out_asns and out_asns[-1] == asn and out_ends[-1] + 1 == s:
            out_ends[-1] = e
        else:
            out_starts.append(s)
            out_ends.append(e)
            out_asns.append(asn)

    for s, e, asn in intervals:
        while stack and stack[-1][1] < s:
            _ps, pe, pa = stack.pop()
            if cursor <= pe:
                emit(cursor, pe, pa)
                cursor = pe + 1

        if stack:
            if cursor < s:
                emit(cursor, s - 1, stack[-1][2])
            cursor = max(cursor, s)
        else:
            cursor = s

        if stack and stack[-1][0] == s and stack[-1][1] == e:
            stack[-1] = (s, e, asn)
        else:
            stack.append((s, e, asn))

    while stack:
        _ps, pe, pa = stack.pop()
        if cursor <= pe:
            emit(cursor, pe, pa)
            cursor = pe + 1

    return DisjointIntervalIndex(out_starts, out_ends, out_asns)


def _find_zip_member(zf: zipfile.ZipFile, suffix: str) -> str | None:
    suffix_lower = suffix.lower()
    for name in zf.namelist():
        if name.lower().endswith(suffix_lower) and not name.endswith("/"):
            return name
    return None


def parse_locations_from_zip(city_zip_path: Path) -> dict[int, LocationRecord]:
    """Parse RU-GeoIP-City-Locations-ru.csv (falling back to -en.csv if -ru missing)."""
    locations: dict[int, LocationRecord] = {}
    with zipfile.ZipFile(city_zip_path) as zf:
        member = _find_zip_member(zf, "locations-ru.csv") or _find_zip_member(zf, "locations-en.csv")
        if member is None:
            raise RuntimeError(f"No City-Locations CSV found in {city_zip_path.name}")
        with zf.open(member) as raw_f:
            reader = csv.DictReader(io.TextIOWrapper(raw_f, encoding="utf-8-sig"))
            for row in reader:
                gid_raw = (row.get("geoname_id") or "").strip()
                if not gid_raw.isdigit():
                    continue
                gid = int(gid_raw)
                locations[gid] = (
                    gid,
                    _clean_opt(row.get("country_iso_code")),
                    _clean_opt(row.get("country_name")),
                    _clean_opt(row.get("subdivision_1_name")),
                    _clean_opt(row.get("city_name")),
                )
    return locations


def parse_asn_from_zip(
    asn_zip_path: Path,
) -> tuple[dict[int, str | None], DisjointIntervalIndex, DisjointIntervalIndex]:
    """Parse IPv4 and IPv6 ASN CSV files into org map and flattened LPM lookup indexes."""
    asn_orgs: dict[int, str | None] = {}
    v4_intervals: list[tuple[int, int, int]] = []
    v6_intervals: list[tuple[int, int, int]] = []

    with zipfile.ZipFile(asn_zip_path) as zf:
        for suffix, af, bits, target in (
            ("asn-blocks-ipv4.csv", socket.AF_INET, 32, v4_intervals),
            ("asn-blocks-ipv6.csv", socket.AF_INET6, 128, v6_intervals),
        ):
            member = _find_zip_member(zf, suffix)
            if member is None:
                continue
            with zf.open(member) as raw_f:
                reader = csv.reader(io.TextIOWrapper(raw_f, encoding="utf-8-sig"))
                next(reader, None)  # skip header
                for row in reader:
                    if len(row) < 2:
                        continue
                    cidr_str = row[0].strip()
                    asn_raw = row[1].strip()
                    if not cidr_str or not asn_raw.isdigit():
                        continue
                    asn_num = int(asn_raw)
                    org = _clean_opt(row[2]) if len(row) > 2 else None
                    if asn_num not in asn_orgs or (asn_orgs[asn_num] is None and org is not None):
                        asn_orgs[asn_num] = org
                    try:
                        s, e = _cidr_to_range(cidr_str, af, bits)
                    except (OSError, ValueError):
                        continue
                    target.append((s, e, asn_num))

    return (
        asn_orgs,
        flatten_cidr_asn_intervals(v4_intervals),
        flatten_cidr_asn_intervals(v6_intervals),
    )


def _compute_unfiltered_facets(
    ver_counts: Counter[str],
    gid_counts: Counter[int | None],
    asn_counts: Counter[int | None],
    locations: dict[int, LocationRecord],
    asn_orgs: dict[int, str | None],
) -> list[tuple[str, str | None, int]]:
    """Roll up exact unfiltered facet counts across all 26M rows in <0.2s from gid/asn counters."""
    rows: list[tuple[str, str | None, int]] = []

    for ver, cnt in ver_counts.items():
        rows.append(("ip_version", ver, cnt))

    iso_counts: Counter[str | None] = Counter()
    country_counts: Counter[str | None] = Counter()
    region_counts: Counter[str | None] = Counter()
    city_counts: Counter[str | None] = Counter()

    for gid, cnt in gid_counts.items():
        loc = locations.get(gid) if gid is not None else None
        if loc is None:
            iso_counts[None] += cnt
            country_counts[None] += cnt
            region_counts[None] += cnt
            city_counts[None] += cnt
        else:
            iso_counts[loc[1]] += cnt
            country_counts[loc[2]] += cnt
            region_counts[loc[3]] += cnt
            city_counts[loc[4]] += cnt

    for val, cnt in iso_counts.items():
        rows.append(("country_iso_code", val, cnt))
    for val, cnt in country_counts.items():
        rows.append(("country_name", val, cnt))
    for val, cnt in region_counts.items():
        rows.append(("region_name", val, cnt))
    for val, cnt in city_counts.items():
        rows.append(("city_name", val, cnt))

    org_counts: Counter[str | None] = Counter()
    for asn_val, cnt in asn_counts.items():
        rows.append(("asn", None if asn_val is None else str(asn_val), cnt))
        org = asn_orgs.get(asn_val) if asn_val is not None else None
        org_counts[org] += cnt

    for val, cnt in org_counts.items():
        rows.append(("as_org", val, cnt))

    return rows


async def load_grchc_zips_into_db(
    pool: asyncpg.Pool,
    city_zip_path: Path,
    asn_zip_path: Path,
    *,
    city_filename: str = "",
    city_filedate: str = "",
    asn_filename: str = "",
    asn_filedate: str = "",
) -> int:
    """Stream-parse City + ASN ZIP archives into staging tables, build indexes, and atomically swap."""
    logger.info("Parsing locations and ASN indexes from %s and %s", city_zip_path.name, asn_zip_path.name)
    locations = await asyncio.to_thread(parse_locations_from_zip, city_zip_path)
    if not locations:
        raise RuntimeError(
            f"Архив {city_zip_path.name} не содержит ни одной валидной локации — обновление справочника ГРЧЦ отменено."
        )
    asn_orgs, v4_asn_idx, v6_asn_idx = await asyncio.to_thread(parse_asn_from_zip, asn_zip_path)
    if not asn_orgs and not v4_asn_idx.starts and not v6_asn_idx.starts:
        raise RuntimeError(
            f"Архив {asn_zip_path.name} не содержит ни одной валидной записи ASN — обновление справочника ГРЧЦ отменено."
        )
    logger.info(
        "Parsed %d locations, %d ASNs (v4_ranges=%d, v6_ranges=%d)",
        len(locations),
        len(asn_orgs),
        len(v4_asn_idx.starts),
        len(v6_asn_idx.starts),
    )

    ver_counts: Counter[str] = Counter()
    gid_counts: Counter[int | None] = Counter()
    asn_counts: Counter[int | None] = Counter()
    total_rows = 0

    async def ip_blocks_copy_stream() -> AsyncIterator[bytes]:
        nonlocal total_rows
        row_id = 0
        buf: list[str] = []
        batch_rows = 50_000

        with zipfile.ZipFile(city_zip_path) as zf:
            for suffix, ip_ver, af, asn_idx in (
                ("city-blocks-ipv4.csv", "IPv4", socket.AF_INET, v4_asn_idx),
                ("city-blocks-ipv6.csv", "IPv6", socket.AF_INET6, v6_asn_idx),
            ):
                member = _find_zip_member(zf, suffix)
                if member is None:
                    logger.warning("Missing %s in %s", suffix, city_zip_path.name)
                    continue
                logger.info("Streaming %s into staging COPY...", member)
                ver_start_rows = row_id
                with zf.open(member) as raw_f:
                    wrapper = io.TextIOWrapper(raw_f, encoding="utf-8-sig", newline="")
                    next(wrapper, None)  # skip header
                    for line in wrapper:
                        if not line or line[0] == "\n" or line[0] == "\r":
                            continue
                        parts = line.split(",", 4)
                        if len(parts) < 3:
                            continue
                        cidr_str = parts[0].strip()
                        if not cidr_str:
                            continue
                        gid_raw = parts[1].strip() or parts[2].strip() or (parts[3].strip() if len(parts) > 3 else "")
                        gid_int: int | None = int(gid_raw) if gid_raw.isdigit() else None
                        try:
                            start_int = _cidr_start_int(cidr_str, af)
                        except OSError:
                            continue

                        asn_val = asn_idx.lookup(start_int)
                        row_id += 1
                        ver_counts[ip_ver] += 1
                        gid_counts[gid_int] += 1
                        asn_counts[asn_val] += 1

                        gid_txt = r"\N" if gid_int is None else str(gid_int)
                        asn_txt = r"\N" if asn_val is None else str(asn_val)
                        buf.append(f"{row_id}\t{ip_ver}\t{cidr_str}\t{gid_txt}\t{asn_txt}\n")

                        if len(buf) >= batch_rows:
                            yield "".join(buf).encode("utf-8")
                            buf.clear()
                            await asyncio.sleep(0)

                logger.info("Streamed %s: %d rows", ip_ver, row_id - ver_start_rows)

        if buf:
            yield "".join(buf).encode("utf-8")
            buf.clear()
        total_rows = row_id

    async with pool.acquire() as conn:
        await conn.execute("SELECT pg_advisory_lock(hashtext($1))", _GRCHC_LOAD_LOCK_KEY)
        try:
            try:
                await conn.execute(_DROP_STAGING_SQL)

                await conn.execute(
                    """
                    CREATE TABLE block_directories.grchc_locations_staging (
                        geoname_id INTEGER PRIMARY KEY,
                        country_iso_code VARCHAR(8),
                        country_name TEXT,
                        region_name TEXT,
                        city_name TEXT
                    );
                    CREATE TABLE block_directories.grchc_asns_staging (
                        asn INTEGER PRIMARY KEY,
                        as_org TEXT
                    );
                    CREATE TABLE block_directories.grchc_ip_blocks_staging (
                        id BIGINT NOT NULL,
                        ip_version VARCHAR(4) NOT NULL,
                        network CIDR NOT NULL,
                        geoname_id INTEGER,
                        asn INTEGER
                    );
                    CREATE TABLE block_directories.grchc_unfiltered_facets_staging (
                        col_key VARCHAR(32) NOT NULL,
                        val TEXT,
                        cnt BIGINT NOT NULL
                    );
                    """
                )

                # 1. Load dictionary tables
                await conn.copy_records_to_table(
                    "grchc_locations_staging",
                    schema_name="block_directories",
                    records=list(locations.values()),
                    columns=("geoname_id", "country_iso_code", "country_name", "region_name", "city_name"),
                    timeout=GRCHC_BULK_TIMEOUT_SECONDS,
                )
                await conn.copy_records_to_table(
                    "grchc_asns_staging",
                    schema_name="block_directories",
                    records=list(asn_orgs.items()),
                    columns=("asn", "as_org"),
                    timeout=GRCHC_BULK_TIMEOUT_SECONDS,
                )

                # 2. Stream-COPY all IPv4 + IPv6 blocks
                await conn.copy_to_table(
                    "grchc_ip_blocks_staging",
                    schema_name="block_directories",
                    source=ip_blocks_copy_stream(),
                    columns=("id", "ip_version", "network", "geoname_id", "asn"),
                    format="text",
                    timeout=GRCHC_BULK_TIMEOUT_SECONDS,
                )
                if total_rows == 0:
                    raise RuntimeError(
                        f"Архив {city_zip_path.name} не содержит ни одной валидной IP-подсети (0 строк) — "
                        "замена рабочих таблиц ГРЧЦ отменена."
                    )
                logger.info(
                    "Finished COPY of %d rows into grchc_ip_blocks_staging; building facets and indexes...",
                    total_rows,
                )

                # 3. Compute and load pre-aggregated unfiltered facets in <0.5s
                facet_rows = await asyncio.to_thread(
                    _compute_unfiltered_facets,
                    ver_counts,
                    gid_counts,
                    asn_counts,
                    locations,
                    asn_orgs,
                )

                async def facets_copy_stream() -> AsyncIterator[bytes]:
                    buf: list[str] = []
                    for col_key, val, cnt in facet_rows:
                        buf.append(f"{col_key}\t{_escape_copy_text(val)}\t{cnt}\n")
                        if len(buf) >= 25_000:
                            yield "".join(buf).encode("utf-8")
                            buf.clear()
                    if buf:
                        yield "".join(buf).encode("utf-8")

                await conn.copy_to_table(
                    "grchc_unfiltered_facets_staging",
                    schema_name="block_directories",
                    source=facets_copy_stream(),
                    columns=("col_key", "val", "cnt"),
                    format="text",
                    timeout=GRCHC_BULK_TIMEOUT_SECONDS,
                )

                # Free Python memory before PostgreSQL index builds
                locations.clear()
                asn_orgs.clear()
                v4_asn_idx.starts.clear()
                v4_asn_idx.ends.clear()
                v4_asn_idx.asns.clear()
                v6_asn_idx.starts.clear()
                v6_asn_idx.ends.clear()
                v6_asn_idx.asns.clear()
                facet_rows.clear()

                # 4. Build indexes on staging tables while live tables remain online
                await conn.execute("SET maintenance_work_mem = '512MB'")
                try:
                    await conn.execute(
                        """
                        CREATE INDEX idx_grchc_loc_country_iso_stg ON block_directories.grchc_locations_staging (country_iso_code);
                        CREATE INDEX idx_grchc_loc_country_name_stg ON block_directories.grchc_locations_staging (country_name);
                        CREATE INDEX idx_grchc_loc_region_name_stg ON block_directories.grchc_locations_staging (region_name);
                        CREATE INDEX idx_grchc_loc_city_name_stg ON block_directories.grchc_locations_staging (city_name);
                        CREATE INDEX idx_grchc_loc_country_trgm_stg ON block_directories.grchc_locations_staging USING gin (country_name gin_trgm_ops);
                        CREATE INDEX idx_grchc_loc_region_trgm_stg ON block_directories.grchc_locations_staging USING gin (region_name gin_trgm_ops);
                        CREATE INDEX idx_grchc_loc_city_trgm_stg ON block_directories.grchc_locations_staging USING gin (city_name gin_trgm_ops);
                        CREATE INDEX idx_grchc_asns_org_trgm_stg ON block_directories.grchc_asns_staging USING gin (as_org gin_trgm_ops);
                        CREATE INDEX idx_grchc_facets_col_cnt_stg ON block_directories.grchc_unfiltered_facets_staging (col_key, cnt DESC, val ASC);
                        CREATE INDEX idx_grchc_facets_col_val_cnt_stg ON block_directories.grchc_unfiltered_facets_staging (col_key, val) INCLUDE (cnt);
                        CREATE INDEX idx_grchc_facets_val_trgm_stg ON block_directories.grchc_unfiltered_facets_staging USING gin (val gin_trgm_ops);
                        """,
                        timeout=GRCHC_BULK_TIMEOUT_SECONDS,
                    )

                    logger.info("Building PK and SP-GiST/B-tree indexes on grchc_ip_blocks_staging...")
                    await conn.execute(
                        "ALTER TABLE block_directories.grchc_ip_blocks_staging ADD PRIMARY KEY (id)",
                        timeout=GRCHC_BULK_TIMEOUT_SECONDS,
                    )
                    await conn.execute(
                        "CREATE INDEX idx_grchc_ip_network_spgist_stg "
                        "ON block_directories.grchc_ip_blocks_staging USING spgist (network inet_ops)",
                        timeout=GRCHC_BULK_TIMEOUT_SECONDS,
                    )
                    await conn.execute(
                        "CREATE INDEX idx_grchc_ip_geoname_stg ON block_directories.grchc_ip_blocks_staging (geoname_id)",
                        timeout=GRCHC_BULK_TIMEOUT_SECONDS,
                    )
                    await conn.execute(
                        "CREATE INDEX idx_grchc_ip_asn_stg ON block_directories.grchc_ip_blocks_staging (asn)",
                        timeout=GRCHC_BULK_TIMEOUT_SECONDS,
                    )
                    await conn.execute(
                        "CREATE INDEX idx_grchc_ip_version_stg ON block_directories.grchc_ip_blocks_staging (ip_version)",
                        timeout=GRCHC_BULK_TIMEOUT_SECONDS,
                    )
                finally:
                    if _conn_is_open(conn):
                        try:
                            await conn.execute("RESET maintenance_work_mem")
                        except Exception:  # noqa: BLE001
                            pass

                # 5. Atomic blue-green swap (< 20ms lock)
                async with conn.transaction():
                    await conn.execute(
                        """
                        ALTER TABLE block_directories.grchc_ip_blocks RENAME TO grchc_ip_blocks_old;
                        ALTER TABLE block_directories.grchc_locations RENAME TO grchc_locations_old;
                        ALTER TABLE block_directories.grchc_asns RENAME TO grchc_asns_old;
                        ALTER TABLE block_directories.grchc_unfiltered_facets RENAME TO grchc_unfiltered_facets_old;

                        ALTER TABLE block_directories.grchc_ip_blocks_staging RENAME TO grchc_ip_blocks;
                        ALTER TABLE block_directories.grchc_locations_staging RENAME TO grchc_locations;
                        ALTER TABLE block_directories.grchc_asns_staging RENAME TO grchc_asns;
                        ALTER TABLE block_directories.grchc_unfiltered_facets_staging RENAME TO grchc_unfiltered_facets;

                        CREATE OR REPLACE VIEW block_directories.grchc_ip_view AS
                        SELECT
                            b.id,
                            b.network,
                            b.ip_version,
                            l.country_iso_code,
                            l.country_name,
                            l.region_name,
                            l.city_name,
                            b.asn,
                            a.as_org
                        FROM block_directories.grchc_ip_blocks b
                        LEFT JOIN block_directories.grchc_locations l ON l.geoname_id = b.geoname_id
                        LEFT JOIN block_directories.grchc_asns a ON a.asn = b.asn;

                        DROP TABLE block_directories.grchc_ip_blocks_old;
                        DROP TABLE block_directories.grchc_locations_old;
                        DROP TABLE block_directories.grchc_asns_old;
                        DROP TABLE block_directories.grchc_unfiltered_facets_old;

                        ALTER INDEX block_directories.grchc_ip_blocks_staging_pkey RENAME TO grchc_ip_blocks_pkey;
                        ALTER INDEX block_directories.grchc_locations_staging_pkey RENAME TO grchc_locations_pkey;
                        ALTER INDEX block_directories.grchc_asns_staging_pkey RENAME TO grchc_asns_pkey;
                        ALTER INDEX block_directories.idx_grchc_loc_country_iso_stg RENAME TO idx_grchc_loc_country_iso;
                        ALTER INDEX block_directories.idx_grchc_loc_country_name_stg RENAME TO idx_grchc_loc_country_name;
                        ALTER INDEX block_directories.idx_grchc_loc_region_name_stg RENAME TO idx_grchc_loc_region_name;
                        ALTER INDEX block_directories.idx_grchc_loc_city_name_stg RENAME TO idx_grchc_loc_city_name;
                        ALTER INDEX block_directories.idx_grchc_loc_country_trgm_stg RENAME TO idx_grchc_loc_country_trgm;
                        ALTER INDEX block_directories.idx_grchc_loc_region_trgm_stg RENAME TO idx_grchc_loc_region_trgm;
                        ALTER INDEX block_directories.idx_grchc_loc_city_trgm_stg RENAME TO idx_grchc_loc_city_trgm;
                        ALTER INDEX block_directories.idx_grchc_asns_org_trgm_stg RENAME TO idx_grchc_asns_org_trgm;
                        ALTER INDEX block_directories.idx_grchc_facets_col_cnt_stg RENAME TO idx_grchc_facets_col_cnt;
                        ALTER INDEX block_directories.idx_grchc_facets_col_val_cnt_stg RENAME TO idx_grchc_facets_col_val_cnt;
                        ALTER INDEX block_directories.idx_grchc_facets_val_trgm_stg RENAME TO idx_grchc_facets_val_trgm;
                        ALTER INDEX block_directories.idx_grchc_ip_network_spgist_stg RENAME TO idx_grchc_ip_network_spgist;
                        ALTER INDEX block_directories.idx_grchc_ip_geoname_stg RENAME TO idx_grchc_ip_geoname;
                        ALTER INDEX block_directories.idx_grchc_ip_asn_stg RENAME TO idx_grchc_ip_asn;
                        ALTER INDEX block_directories.idx_grchc_ip_version_stg RENAME TO idx_grchc_ip_version;
                        """
                    )
                    await conn.execute(
                        """
                        INSERT INTO block_directories.grchc_sync_meta
                            (id, city_filename, city_filedate, asn_filename, asn_filedate, row_count, loaded_at)
                        VALUES (1, $1, $2, $3, $4, $5, NOW())
                        ON CONFLICT (id) DO UPDATE
                        SET city_filename = EXCLUDED.city_filename,
                            city_filedate = EXCLUDED.city_filedate,
                            asn_filename = EXCLUDED.asn_filename,
                            asn_filedate = EXCLUDED.asn_filedate,
                            row_count = EXCLUDED.row_count,
                            loaded_at = NOW()
                        """,
                        city_filename,
                        city_filedate,
                        asn_filename,
                        asn_filedate,
                        total_rows,
                    )
            except BaseException:
                if _conn_is_open(conn):
                    try:
                        await conn.execute(_DROP_STAGING_SQL)
                    except Exception:  # noqa: BLE001
                        pass
                raise

            await conn.execute(
                """
                ANALYZE block_directories.grchc_locations;
                ANALYZE block_directories.grchc_asns;
                ANALYZE block_directories.grchc_ip_blocks;
                ANALYZE block_directories.grchc_unfiltered_facets;
                """,
                timeout=GRCHC_BULK_TIMEOUT_SECONDS,
            )
        finally:
            if _conn_is_open(conn):
                try:
                    await conn.execute("SELECT pg_advisory_unlock(hashtext($1))", _GRCHC_LOAD_LOCK_KEY)
                except Exception:  # noqa: BLE001
                    pass

    logger.info("Atomically swapped %d rows into block_directories.grchc_ip_blocks", total_rows)
    return total_rows


def _find_local_zip(local_dir: Path, prefix: str) -> Path:
    matches = sorted(local_dir.glob(f"{prefix}*.zip"))
    if not matches:
        raise FileNotFoundError(f"Expected local ZIP matching {prefix}*.zip in {local_dir}")
    return matches[-1]


async def collect_grchc_ips(ctx: CollectorContext) -> int:
    """Collector entrypoint for worker: authenticates to geoip.noc.gov.ru, checks freshness, streams CSVs."""
    local_dir_env = os.getenv("OSS_GEOIP_LOCAL_DIR", "").strip()
    if local_dir_env:
        local_dir = Path(local_dir_env)
        if local_dir.is_dir():
            city_zip = _find_local_zip(local_dir, "RU-GeoIP-City-CSV")
            asn_zip = _find_local_zip(local_dir, "RU-GeoIP-ASN-CSV")
            return await load_grchc_zips_into_db(
                ctx.pool,
                city_zip,
                asn_zip,
                city_filename=city_zip.name,
                asn_filename=asn_zip.name,
            )

    cfg = await get_group_settings_raw(ctx.pool, "directories")
    login = (cfg.get("geoip_noc_login") or "").strip()
    password = cfg.get("geoip_noc_password") or ""
    if not login or not password:
        raise RuntimeError(
            "Не заданы логин и пароль от geoip.noc.gov.ru. "
            "Укажите их в настройках блока «Справочники» (шестерёнка в левой панели)."
        )

    proxy = os.getenv("OSS_GEOIP_PROXY_URL", "").strip() or None
    headers = {
        "User-Agent": GEOIP_USER_AGENT,
        "Accept": "application/json, */*",
    }
    timeout = httpx.Timeout(connect=20.0, read=120.0, write=30.0, pool=30.0)

    async with httpx.AsyncClient(
        proxy=proxy,
        headers=headers,
        timeout=timeout,
        follow_redirects=True,
    ) as client:
        login_resp = await client.post(
            f"{GEOIP_BASE_URL}/api/auth/login",
            json={"login": login, "password": password},
            follow_redirects=False,
        )
        if login_resp.status_code != 200:
            raise RuntimeError(
                f"Ошибка авторизации на geoip.noc.gov.ru (HTTP {login_resp.status_code}). "
                "Проверьте логин и пароль в настройках блока «Справочники»."
            )

        try:
            files_resp = await client.get(f"{GEOIP_BASE_URL}/api/files")
            files_resp.raise_for_status()
            files_meta = files_resp.json()
            if (
                not isinstance(files_meta, dict)
                or not isinstance(files_meta.get("city"), dict)
                or not isinstance(files_meta.get("asn"), dict)
                or not isinstance(files_meta["city"].get("csv"), dict)
                or not isinstance(files_meta["asn"].get("csv"), dict)
            ):
                raise RuntimeError(
                    "Некорректный формат ответа /api/files от geoip.noc.gov.ru (отсутствуют разделы city.csv / asn.csv)."
                )

            city_info = files_meta["city"]["csv"]
            asn_info = files_meta["asn"]["csv"]
            city_filename = validate_geoip_archive_filename(city_info.get("filename"))
            city_filedate = str(city_info.get("filedate") or "")
            asn_filename = validate_geoip_archive_filename(asn_info.get("filename"))
            asn_filedate = str(asn_info.get("filedate") or "")

            # Skip redundant ~113MB download if exact same release is already loaded
            async with ctx.pool.acquire() as conn:
                meta_row = await conn.fetchrow(
                    """
                    SELECT city_filename, asn_filename, row_count
                    FROM block_directories.grchc_sync_meta
                    WHERE id = 1
                    """
                )
            if (
                meta_row is not None
                and meta_row["city_filename"] == city_filename
                and meta_row["asn_filename"] == asn_filename
                and int(meta_row["row_count"]) > 0
            ):
                logger.info(
                    "GeoIP release unchanged (%s, %s; %d rows); skipping download",
                    city_filename,
                    asn_filename,
                    meta_row["row_count"],
                )
                return int(meta_row["row_count"])

            with tempfile.TemporaryDirectory(prefix="oss_geoip_") as tmp_dir:
                tmp_path = Path(tmp_dir)
                asn_filename, asn_zip = safe_geoip_archive_dest(tmp_path, asn_filename)
                city_filename, city_zip = safe_geoip_archive_dest(tmp_path, city_filename)

                for fname, dest in ((asn_filename, asn_zip), (city_filename, city_zip)):
                    logger.info("Downloading %s from %s...", fname, GEOIP_BASE_URL)
                    encoded_fname = quote(fname, safe="")
                    async with client.stream("GET", f"{GEOIP_BASE_URL}/api/files/{encoded_fname}") as resp:
                        resp.raise_for_status()
                        downloaded_bytes = 0
                        with dest.open("wb") as out_f:
                            async for chunk in resp.aiter_bytes(1024 * 1024):
                                downloaded_bytes += len(chunk)
                                if downloaded_bytes > MAX_GEOIP_ARCHIVE_BYTES:
                                    raise RuntimeError(
                                        f"Размер архива ГРЧЦ {fname} превышает допустимый лимит "
                                        f"({MAX_GEOIP_ARCHIVE_BYTES // (1024 * 1024)} МБ)."
                                    )
                                out_f.write(chunk)
                    logger.info("Downloaded %s (%d bytes)", fname, dest.stat().st_size)

                return await load_grchc_zips_into_db(
                    ctx.pool,
                    city_zip,
                    asn_zip,
                    city_filename=city_filename,
                    city_filedate=city_filedate,
                    asn_filename=asn_filename,
                    asn_filedate=asn_filedate,
                )
        finally:
            try:
                await client.post(f"{GEOIP_BASE_URL}/api/auth/logout")
            except Exception:
                pass
