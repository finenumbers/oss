from __future__ import annotations

import asyncio
import gzip
import hashlib
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, BinaryIO, Iterator, Mapping

logger = logging.getLogger("oss.smg_syslog.archive")

_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_ARCHIVE_SLOT_PATH_RE = re.compile(
    r"^(?P<node>[A-Za-z0-9._-]+)/"
    r"(?P<year>\d{4})/(?P<month>\d{2})/(?P<day>\d{2})/(?P<hour>\d{2})/"
    r"(?P<minute>00|10|20|30|40|50)\.log(?P<gz>\.gz)?$"
)

# Grace window past the end of a 10-minute slot before closing & compressing it
SLOT_CLOSE_GRACE_SECONDS = 5.0


def sanitize_node_dir_name(node_key: str) -> str:
    """Convert a configured SMG `node_key` (`source_marker`) into a safe single path segment."""
    cleaned = _SAFE_SEGMENT_RE.sub("_", node_key.strip()).strip("._")
    return (cleaned or "unknown")[:120]


def build_archive_rel_path(
    node_key: str,
    slot_local_start: datetime,
    *,
    compressed: bool = False,
) -> str:
    """Return canonical relative path `<node>/<YYYY>/<MM>/<DD>/<HH>/<MM10>.log[.gz]`."""
    node_seg = sanitize_node_dir_name(node_key)
    ext = ".log.gz" if compressed else ".log"
    return (
        f"{node_seg}/"
        f"{slot_local_start.year:04d}/"
        f"{slot_local_start.month:02d}/"
        f"{slot_local_start.day:02d}/"
        f"{slot_local_start.hour:02d}/"
        f"{slot_local_start.minute:02d}{ext}"
    )


def resolve_archive_file_path(archive_root: Path, rel_path: str) -> Path:
    """Safely resolve `rel_path` strictly inside `archive_root` (blocks path traversal)."""
    root = archive_root.resolve()
    candidate = (root / rel_path).resolve()
    if root not in candidate.parents:
        raise ValueError(f"Недопустимый путь к архиву Syslog: {rel_path!r}")
    return candidate


def compress_log_file_sync(src_log_path: Path) -> tuple[Path, int, int, str]:
    """Atomically gzip-compress `src_log_path` -> `<name>.gz`, compute SHA-256, and remove original.

    Returns `(gz_path, raw_bytes, compressed_bytes, sha256_of_gz)`.
    """
    if not src_log_path.is_file():
        raise FileNotFoundError(f"Исходный файл Syslog не найден: {src_log_path}")

    gz_path = src_log_path.with_name(src_log_path.name + ".gz")
    tmp_path = src_log_path.with_name(src_log_path.name + ".gz.tmp")

    raw_bytes = 0
    try:
        with tmp_path.open("wb") as raw_out:
            # Preserve any existing compressed member if a late packet re-opened a past slot (RFC 1952 multi-member gzip)
            if gz_path.is_file():
                with gz_path.open("rb") as prev_gz:
                    while True:
                        prev_chunk = prev_gz.read(256 * 1024)
                        if not prev_chunk:
                            break
                        raw_out.write(prev_chunk)
            with src_log_path.open("rb") as src_fh:
                with gzip.GzipFile(filename=src_log_path.name, mode="wb", fileobj=raw_out, compresslevel=6) as gz_fh:
                    while True:
                        chunk = src_fh.read(256 * 1024)
                        if not chunk:
                            break
                        raw_bytes += len(chunk)
                        gz_fh.write(chunk)
            raw_out.flush()
            os.fsync(raw_out.fileno())

        digest = hashlib.sha256()
        compressed_bytes = 0
        with tmp_path.open("rb") as gz_in:
            while True:
                chunk = gz_in.read(256 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                compressed_bytes += len(chunk)

        os.replace(tmp_path, gz_path)
        src_log_path.unlink(missing_ok=True)
        return gz_path, raw_bytes, compressed_bytes, digest.hexdigest()
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def count_file_lines_and_bytes_sync(path: Path) -> tuple[int, int]:
    """Count newline-delimited lines and raw bytes of an uncompressed `.log` file."""
    lines = 0
    size = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(256 * 1024)
            if not chunk:
                break
            size += len(chunk)
            lines += chunk.count(b"\n")
    return lines, size


def iter_archive_raw_chunks(path: Path, *, decompress: bool, chunk_size: int = 65536) -> Iterator[bytes]:
    """Stream raw bytes from a `.log` or `.log.gz` archive file."""
    is_gz = path.name.endswith(".gz")
    if is_gz and decompress:
        with gzip.open(path, "rb") as fh:
            while True:
                chunk = fh.read(chunk_size)
                if not chunk:
                    break
                yield chunk
    else:
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(chunk_size)
                if not chunk:
                    break
                yield chunk


def extract_matching_lines_from_archive_sync(
    path: Path,
    *,
    needles: tuple[str, ...],
    max_lines: int = 2000,
) -> list[str]:
    """Scan one `.log` or `.log.gz` archive file for lines containing any needle (case-insensitive)."""
    clean_needles = tuple(n.strip().lower() for n in needles if n and n.strip())
    if not clean_needles or not path.is_file():
        return []

    is_gz = path.name.endswith(".gz")
    matched: list[str] = []
    opener = gzip.open if is_gz else open
    with opener(path, "rb") as fh:
        for raw in fh:
            try:
                line = raw.decode("utf-8")
            except UnicodeDecodeError:
                line = raw.decode("cp1251", errors="replace")
            low = line.lower()
            if any(n in low for n in clean_needles):
                matched.append(line.rstrip("\r\n"))
                if len(matched) >= max_lines:
                    break
    return matched


@dataclass(slots=True)
class ActiveSlotHandle:
    node_key: str
    source_marker: str | None
    source_node_name: str | None
    source_address: str | None
    source_timezone: str
    remote_ip: str
    slot_local_start: datetime
    slot_utc_start: datetime
    rel_path: str
    abs_path: Path
    fh: BinaryIO
    line_count: int
    raw_bytes: int
    first_received_at: datetime
    last_received_at: datetime
    dirty: bool = True


@dataclass(frozen=True, slots=True)
class ClosedSlotRecord:
    node_key: str
    source_marker: str | None
    source_node_name: str | None
    source_address: str | None
    source_timezone: str
    remote_ip: str
    slot_local_start: datetime
    slot_utc_start: datetime
    rel_path: str
    line_count: int
    raw_bytes: int
    compressed_bytes: int
    sha256: str
    first_received_at: datetime
    last_received_at: datetime
    closed_at: datetime


class TenMinuteArchiveManager:
    """Manages active uncompressed 10-minute `.log` files and rolls closed slots to `.log.gz`."""

    def __init__(
        self,
        archive_root: Path,
        *,
        grace_seconds: float = SLOT_CLOSE_GRACE_SECONDS,
    ) -> None:
        self._root = Path(archive_root)
        self._root.mkdir(parents=True, exist_ok=True)
        self._grace_seconds = max(0.0, float(grace_seconds))
        self._active: dict[tuple[str, datetime], ActiveSlotHandle] = {}
        self._seeded_stats: dict[tuple[str, datetime], tuple[int, int, datetime]] = {}

    def seed_existing_slot_stats(
        self,
        stats: Mapping[tuple[str, datetime], tuple[int, int, datetime]],
    ) -> None:
        """Pre-load `(line_count, raw_bytes, first_received_at)` for open active slots from DB on startup."""
        self._seeded_stats.update(stats)

    @property
    def root(self) -> Path:
        return self._root

    @property
    def active_count(self) -> int:
        return len(self._active)

    def write_line(
        self,
        *,
        node_key: str,
        source_marker: str | None,
        source_node_name: str | None,
        source_address: str | None,
        source_timezone: str,
        remote_ip: str,
        slot_local_start: datetime,
        slot_utc_start: datetime,
        received_at: datetime,
        raw_line: str,
    ) -> ActiveSlotHandle:
        """Append one verbatim syslog line to the active 10-minute `.log` block."""
        key = (node_key, slot_local_start)
        handle = self._active.get(key)
        if handle is None:
            rel_path = build_archive_rel_path(node_key, slot_local_start, compressed=False)
            abs_path = resolve_archive_file_path(self._root, rel_path)
            abs_path.parent.mkdir(parents=True, exist_ok=True)
            existing_lines = 0
            existing_bytes = 0
            first_recv = received_at
            if abs_path.is_file():
                seeded = self._seeded_stats.pop(key, None)
                disk_size = abs_path.stat().st_size
                if seeded is not None:
                    existing_lines = seeded[0]
                    existing_bytes = max(seeded[1], disk_size)
                    first_recv = min(seeded[2], received_at)
                else:
                    existing_bytes = disk_size
                    if disk_size <= 262_144:
                        existing_lines, existing_bytes = count_file_lines_and_bytes_sync(abs_path)
            fh = abs_path.open("ab", buffering=65536)
            handle = ActiveSlotHandle(
                node_key=node_key,
                source_marker=source_marker,
                source_node_name=source_node_name,
                source_address=source_address,
                source_timezone=source_timezone,
                remote_ip=remote_ip,
                slot_local_start=slot_local_start,
                slot_utc_start=slot_utc_start,
                rel_path=rel_path,
                abs_path=abs_path,
                fh=fh,
                line_count=existing_lines,
                raw_bytes=existing_bytes,
                first_received_at=first_recv,
                last_received_at=received_at,
                dirty=True,
            )
            self._active[key] = handle
        else:
            if source_marker and not handle.source_marker:
                handle.source_marker = source_marker
            if source_node_name:
                handle.source_node_name = source_node_name
            if source_address:
                handle.source_address = source_address

        encoded = (raw_line.rstrip("\r\n") + "\n").encode("utf-8", errors="replace")
        handle.fh.write(encoded)
        handle.line_count += 1
        handle.raw_bytes += len(encoded)
        handle.last_received_at = received_at
        handle.dirty = True
        return handle

    def flush_all(self) -> list[ActiveSlotHandle]:
        """Flush buffered writes on all open active `.log` files and return handles needing DB sync."""
        dirty_handles: list[ActiveSlotHandle] = []
        for handle in self._active.values():
            try:
                handle.fh.flush()
            except OSError:
                logger.exception("Failed to flush active Syslog file %s", handle.abs_path)
            if handle.dirty:
                dirty_handles.append(handle)
        return dirty_handles

    def mark_synced(self, handles: list[ActiveSlotHandle]) -> None:
        for h in handles:
            h.dirty = False

    def pop_expired_slots(self, now_utc: datetime) -> list[ActiveSlotHandle]:
        """Close file handles for any 10-minute slots whose window + grace has elapsed."""
        now_aware = (
            now_utc.astimezone(timezone.utc)
            if now_utc.tzinfo is not None
            else now_utc.replace(tzinfo=timezone.utc)
        )
        expired_keys: list[tuple[str, datetime]] = []
        for key, handle in self._active.items():
            slot_end_utc = handle.slot_utc_start + timedelta(minutes=10, seconds=self._grace_seconds)
            if now_aware >= slot_end_utc:
                expired_keys.append(key)

        popped: list[ActiveSlotHandle] = []
        for key in expired_keys:
            handle = self._active.pop(key)
            try:
                handle.fh.flush()
                handle.fh.close()
            except OSError:
                logger.exception("Error closing expired Syslog slot %s", handle.abs_path)
            popped.append(handle)
        return popped

    async def compress_slot(self, handle: ActiveSlotHandle) -> ClosedSlotRecord:
        """Compress a closed `.log` handle in a worker thread and return final archive metadata."""
        gz_path, raw_bytes, compressed_bytes, sha256 = await asyncio.to_thread(
            compress_log_file_sync,
            handle.abs_path,
        )
        rel_gz = str(gz_path.relative_to(self._root.resolve()))
        return ClosedSlotRecord(
            node_key=handle.node_key,
            source_marker=handle.source_marker,
            source_node_name=handle.source_node_name,
            source_address=handle.source_address,
            source_timezone=handle.source_timezone,
            remote_ip=handle.remote_ip,
            slot_local_start=handle.slot_local_start,
            slot_utc_start=handle.slot_utc_start,
            rel_path=rel_gz,
            line_count=handle.line_count,
            raw_bytes=raw_bytes,
            compressed_bytes=compressed_bytes,
            sha256=sha256,
            first_received_at=handle.first_received_at,
            last_received_at=handle.last_received_at,
            closed_at=datetime.now(timezone.utc),
        )

    def close_all_for_shutdown(self) -> None:
        """Flush and close all open `.log` handles cleanly on shutdown (leaving current slot uncompressed)."""
        for handle in list(self._active.values()):
            try:
                handle.fh.flush()
                handle.fh.close()
            except OSError:
                logger.exception("Error closing Syslog file on shutdown: %s", handle.abs_path)
        self._active.clear()
