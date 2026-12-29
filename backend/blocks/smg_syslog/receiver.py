from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import signal
import socket
import time
from collections import deque
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

import asyncpg

from app.config import settings
from app.core.ftp_receiver import ip_matches_networks
from app.core.settings_store import get_group_settings_raw
from app.db import BLOCK_UPDATED_CHANNEL, Database
from blocks.smg_cdr.config import SMG_CDR_GROUP_ID, SmgSourceConfig, parse_smg_sources
from blocks.smg_cdr.details_service import notify_smg_cdr_details_updated
from blocks.smg_syslog.archive import (
    ActiveSlotHandle,
    ClosedSlotRecord,
    TenMinuteArchiveManager,
    compress_log_file_sync,
    count_file_lines_and_bytes_sync,
    resolve_archive_file_path,
)
from blocks.smg_syslog.config import (
    SMG_SYSLOG_BLOCK_ID,
    SyslogRuntimeConfig,
    load_antifraud_servers_by_ip,
    parse_syslog_runtime_settings,
)
from blocks.smg_syslog.parser import (
    AntiFraudAggregator,
    AntiFraudTransaction,
    decode_syslog_datagram,
    format_unique_tag_spaced,
    normalize_unique_tag,
    parse_syslog_line,
    split_syslog_datagram_lines,
    summarize_antifraud_exchange,
)

logger = logging.getLogger("oss.smg_syslog.receiver")

_FLUSH_INTERVAL_SECONDS = 1.5
_ROTATE_INTERVAL_SECONDS = 5.0
_CONFIG_POLL_INTERVAL_SECONDS = 20.0
_HOUSEKEEPING_INTERVAL_SECONDS = 3600.0
_NOTIFY_THROTTLE_SECONDS = 30.0
_MAX_EVENT_QUEUE = 100_000
_EVENTS_BATCH_SIZE = 5_000
_MAX_EVENT_BATCHES_PER_FLUSH = 10

_EVENT_COPY_COLUMNS: tuple[str, ...] = (
    "received_at",
    "event_time",
    "slot_local_start",
    "node_key",
    "source_marker",
    "source_node_name",
    "source_timezone",
    "remote_ip",
    "stream_type",
    "facility",
    "severity",
    "severity_label",
    "app_tag",
    "subsystem",
    "call_ctx",
    "message",
)


def _normalize_ip(raw: str | None) -> str:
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


class SmgSyslogRuntime:
    """Core runtime coordinating UDP ingestion, 10-min lossless archives, DB event batches, and AntiFraud."""

    def __init__(
        self,
        pool: asyncpg.Pool,
        *,
        archive_dir: Path,
        udp_port: int,
    ) -> None:
        self._pool = pool
        self._archive = TenMinuteArchiveManager(archive_dir)
        self._udp_port = int(udp_port)
        self._cfg = SyslogRuntimeConfig(enabled=False)
        self._sources_by_ip: dict[str, SmgSourceConfig] = {}
        self._antifraud = AntiFraudAggregator()
        self._event_queue: deque[tuple[Any, ...]] = deque()
        self._ensured_event_days: set[str] = set()
        self._listening: bool = False
        self._recv_buffer_bytes: int = 0
        self._packets_received: int = 0
        self._lines_received: int = 0
        self._dropped_disabled: int = 0
        self._dropped_ip: int = 0
        self._dropped_unknown_source: int = 0
        self._dropped_queue_overflow: int = 0
        self._db_errors: int = 0
        self._started_at = datetime.now(timezone.utc)
        self._last_packet_at: datetime | None = None
        self._last_notify_mono: float = 0.0
        self._pending_notify: bool = False
        self._force_notify: bool = False

    def health_snapshot(self) -> dict[str, Any]:
        return {
            "status": "ok" if self._listening else "starting",
            "listening": self._listening,
            "enabled": self._cfg.enabled,
            "udp_port": self._udp_port,
            "recv_buffer_bytes": self._recv_buffer_bytes,
            "packets_received": self._packets_received,
            "lines_received": self._lines_received,
            "dropped_disabled": self._dropped_disabled,
            "dropped_ip": self._dropped_ip,
            "dropped_unknown_source": self._dropped_unknown_source,
            "dropped_queue_overflow": self._dropped_queue_overflow,
            "db_errors": self._db_errors,
            "active_slots": self._archive.active_count,
            "event_queue_size": len(self._event_queue),
            "configured_sources": len(self._sources_by_ip),
            "db_retention_days": self._cfg.db_retention_days,
            "started_at": self._started_at.isoformat(),
            "last_packet_at": self._last_packet_at.isoformat() if self._last_packet_at else None,
        }

    def set_listening(self, *, recv_buffer_bytes: int) -> None:
        self._listening = True
        self._recv_buffer_bytes = recv_buffer_bytes

    async def reload_config(self) -> None:
        """Reload Syslog runtime settings and SMG gateway IP->timezone map from PostgreSQL."""
        try:
            raw = await get_group_settings_raw(self._pool, SMG_CDR_GROUP_ID)
            cfg = parse_syslog_runtime_settings(raw)
            sources = parse_smg_sources(raw)
            by_ip: dict[str, SmgSourceConfig] = {}
            for src in sources:
                norm = _normalize_ip(src.address)
                if norm:
                    by_ip[norm] = src
            self._cfg = cfg
            self._sources_by_ip = by_ip
        except Exception:
            logger.exception("Failed to reload SMG Syslog settings from database")

    def handle_datagram(self, data: bytes, remote_ip: str, *, received_at: datetime | None = None) -> int:
        """Process one incoming UDP syslog datagram synchronously on the event loop."""
        norm_ip = _normalize_ip(remote_ip)
        if not self._cfg.enabled:
            self._dropped_disabled += 1
            return 0
        if self._cfg.allowed_ips and not ip_matches_networks(norm_ip, self._cfg.allowed_ips):
            self._dropped_ip += 1
            return 0

        # Strictly accept data ONLY from SMG gateways explicitly configured in Settings
        src = self._sources_by_ip.get(norm_ip)
        if src is None:
            self._dropped_unknown_source += 1
            return 0

        text = decode_syslog_datagram(data)
        if not text:
            return 0

        now_utc = received_at or datetime.now(timezone.utc)
        self._packets_received += 1
        self._last_packet_at = now_utc

        node_key = src.marker
        source_marker: str = src.marker
        source_node_name: str = src.node_name
        source_address: str = src.address
        source_timezone = src.timezone

        lines = split_syslog_datagram_lines(text)
        if not lines:
            return 0

        processed = 0
        for line in lines:
            parsed = parse_syslog_line(
                line,
                received_at_utc=now_utc,
                source_timezone=source_timezone,
            )
            # 1. Write verbatim line to active 10-min disk archive
            try:
                self._archive.write_line(
                    node_key=node_key,
                    source_marker=source_marker,
                    source_node_name=source_node_name,
                    source_address=source_address,
                    source_timezone=source_timezone,
                    remote_ip=norm_ip or "unknown",
                    slot_local_start=parsed.slot_local_start,
                    slot_utc_start=parsed.slot_utc_start,
                    received_at=now_utc,
                    raw_line=parsed.raw_line,
                )
            except OSError:
                logger.exception("Failed to append Syslog line to archive for node=%s", node_key)

            # 2. Feed stateful AntiFraud RADIUS transaction assembler
            self._antifraud.feed(
                parsed,
                node_key=node_key,
                source_marker=source_marker,
                remote_ip=norm_ip or "unknown",
            )

            # 3. Enqueue indexed event row (bounded memory)
            if len(self._event_queue) < _MAX_EVENT_QUEUE:
                self._event_queue.append(
                    (
                        parsed.received_at,
                        parsed.event_time,
                        parsed.slot_local_start,
                        node_key,
                        source_marker,
                        source_node_name,
                        source_timezone,
                        norm_ip or "unknown",
                        parsed.stream_type,
                        parsed.facility,
                        parsed.severity,
                        parsed.severity_label,
                        parsed.app_tag,
                        parsed.subsystem,
                        parsed.call_ctx,
                        parsed.message,
                    )
                )
            else:
                self._dropped_queue_overflow += 1

            processed += 1
            self._lines_received += 1

        self._pending_notify = True
        return processed

    async def _upsert_active_slots_db(self, handles: list[ActiveSlotHandle]) -> None:
        if not handles:
            return
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                for h in handles:
                    await conn.execute(
                        """
                        INSERT INTO block_smg_syslog.archive_blocks (
                            node_key,
                            source_marker,
                            source_node_name,
                            source_address,
                            source_timezone,
                            remote_ip,
                            slot_local_start,
                            slot_year,
                            slot_month,
                            slot_day,
                            slot_hour,
                            slot_minute,
                            slot_utc_start,
                            rel_path,
                            is_active,
                            is_compressed,
                            line_count,
                            raw_bytes,
                            first_received_at,
                            last_received_at
                        )
                        VALUES (
                            $1, $2, $3, $4, $5, $6,
                            $7, $8, $9, $10, $11, $12, $13,
                            $14, TRUE, FALSE, $15, $16, $17, $18
                        )
                        ON CONFLICT (node_key, slot_local_start) DO UPDATE SET
                            source_marker = COALESCE(EXCLUDED.source_marker, block_smg_syslog.archive_blocks.source_marker),
                            source_node_name = COALESCE(EXCLUDED.source_node_name, block_smg_syslog.archive_blocks.source_node_name),
                            source_address = COALESCE(EXCLUDED.source_address, block_smg_syslog.archive_blocks.source_address),
                            source_timezone = EXCLUDED.source_timezone,
                            rel_path = CASE
                                WHEN block_smg_syslog.archive_blocks.is_compressed THEN block_smg_syslog.archive_blocks.rel_path
                                ELSE EXCLUDED.rel_path
                            END,
                            is_active = TRUE,
                            line_count = GREATEST(block_smg_syslog.archive_blocks.line_count, EXCLUDED.line_count),
                            raw_bytes = GREATEST(block_smg_syslog.archive_blocks.raw_bytes, EXCLUDED.raw_bytes),
                            last_received_at = GREATEST(block_smg_syslog.archive_blocks.last_received_at, EXCLUDED.last_received_at)
                        """,
                        h.node_key,
                        h.source_marker,
                        h.source_node_name,
                        h.source_address,
                        h.source_timezone,
                        h.remote_ip,
                        h.slot_local_start,
                        h.slot_local_start.year,
                        h.slot_local_start.month,
                        h.slot_local_start.day,
                        h.slot_local_start.hour,
                        h.slot_local_start.minute,
                        h.slot_utc_start,
                        h.rel_path,
                        h.line_count,
                        h.raw_bytes,
                        h.first_received_at,
                        h.last_received_at,
                    )

    async def _upsert_closed_slot_db(self, rec: ClosedSlotRecord) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO block_smg_syslog.archive_blocks (
                    node_key,
                    source_marker,
                    source_node_name,
                    source_address,
                    source_timezone,
                    remote_ip,
                    slot_local_start,
                    slot_year,
                    slot_month,
                    slot_day,
                    slot_hour,
                    slot_minute,
                    slot_utc_start,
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
                )
                VALUES (
                    $1, $2, $3, $4, $5, $6,
                    $7, $8, $9, $10, $11, $12, $13,
                    $14, FALSE, TRUE, $15, $16, $17, $18, $19, $20, $21
                )
                ON CONFLICT (node_key, slot_local_start) DO UPDATE SET
                    source_marker = COALESCE(EXCLUDED.source_marker, block_smg_syslog.archive_blocks.source_marker),
                    source_node_name = COALESCE(EXCLUDED.source_node_name, block_smg_syslog.archive_blocks.source_node_name),
                    source_address = COALESCE(EXCLUDED.source_address, block_smg_syslog.archive_blocks.source_address),
                    rel_path = EXCLUDED.rel_path,
                    is_active = FALSE,
                    is_compressed = TRUE,
                    line_count = GREATEST(block_smg_syslog.archive_blocks.line_count, EXCLUDED.line_count),
                    raw_bytes = GREATEST(block_smg_syslog.archive_blocks.raw_bytes, EXCLUDED.raw_bytes),
                    compressed_bytes = EXCLUDED.compressed_bytes,
                    sha256 = EXCLUDED.sha256,
                    last_received_at = GREATEST(block_smg_syslog.archive_blocks.last_received_at, EXCLUDED.last_received_at),
                    closed_at = EXCLUDED.closed_at
                """,
                rec.node_key,
                rec.source_marker,
                rec.source_node_name,
                rec.source_address,
                rec.source_timezone,
                rec.remote_ip,
                rec.slot_local_start,
                rec.slot_local_start.year,
                rec.slot_local_start.month,
                rec.slot_local_start.day,
                rec.slot_local_start.hour,
                rec.slot_local_start.minute,
                rec.slot_utc_start,
                rec.rel_path,
                rec.line_count,
                rec.raw_bytes,
                rec.compressed_bytes,
                rec.sha256,
                rec.first_received_at,
                rec.last_received_at,
                rec.closed_at,
            )

    async def _flush_events_db(self) -> int:
        total_flushed = 0
        for batch_idx in range(_MAX_EVENT_BATCHES_PER_FLUSH):
            if not self._event_queue:
                break
            batch: list[tuple[Any, ...]] = []
            while self._event_queue and len(batch) < _EVENTS_BATCH_SIZE:
                batch.append(self._event_queue.popleft())
            if not batch:
                break

            try:
                # Ensure daily partitions exist before bulk COPY
                needed_days: dict[str, datetime] = {}
                for row in batch:
                    ts: datetime = row[0]
                    day_key = ts.astimezone(timezone.utc).strftime("%Y-%m-%d")
                    if day_key not in self._ensured_event_days:
                        needed_days[day_key] = ts

                async with self._pool.acquire() as conn:
                    for day_key, sample_ts in needed_days.items():
                        await conn.execute(
                            "SELECT block_smg_syslog.ensure_events_partition($1::timestamptz)",
                            sample_ts,
                        )
                        self._ensured_event_days.add(day_key)

                    await conn.copy_records_to_table(
                        "events",
                        schema_name="block_smg_syslog",
                        records=batch,
                        columns=_EVENT_COPY_COLUMNS,
                    )
                total_flushed += len(batch)
                if len(batch) < _EVENTS_BATCH_SIZE:
                    break
                if batch_idx + 1 < _MAX_EVENT_BATCHES_PER_FLUSH and self._event_queue:
                    # Yield to the event loop between batches so UDP datagrams keep draining
                    await asyncio.sleep(0)
            except Exception:
                self._db_errors += 1
                # Re-queue batch at front if capacity permits so transient DB restarts don't drop events
                if len(self._event_queue) + len(batch) <= _MAX_EVENT_QUEUE:
                    for item in reversed(batch):
                        self._event_queue.appendleft(item)
                logger.exception("Failed to flush %d Syslog event(s) to PostgreSQL", len(batch))
                break
        return total_flushed

    async def _persist_antifraud_transactions(self, txs: list[AntiFraudTransaction]) -> int:
        if not txs:
            return 0
        cdr_updated = 0
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                affected_sids: set[str] = set()
                affected_tags: set[str] = set()
                for tx in txs:
                    tx.finalize_attempts()
                    norm_tag = tx.unique_tag or normalize_unique_tag(tx.h323_conf_id)
                    await conn.execute(
                        """
                        INSERT INTO block_smg_syslog.antifraud_transactions (
                            received_at,
                            event_time,
                            slot_local_start,
                            node_key,
                            source_marker,
                            remote_ip,
                            call_ctx,
                            request_id,
                            packet_kind,
                            port_name,
                            radius_server,
                            radius_group,
                            radius_server_idx,
                            request_type,
                            acct_session_id,
                            h323_conf_id,
                            unique_tag,
                            calling_station_id,
                            called_station_id,
                            in_trunk,
                            out_trunk,
                            reply_status,
                            reply_time_ms,
                            reply_message,
                            release_cause,
                            send_count,
                            attempts,
                            retries_exhausted,
                            call_released,
                            request_attrs,
                            reply_attrs,
                            raw_lines,
                            updated_at
                        )
                        VALUES (
                            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                            $11, $12, $13, $14, $15, $16, $17, $18, $19, $20,
                            $21, $22, $23, $24, $25, $26, $27::jsonb, $28, $29,
                            $30::jsonb, $31::jsonb, $32, NOW()
                        )
                        """,
                        tx.received_at,
                        tx.event_time,
                        tx.slot_local_start,
                        tx.node_key,
                        tx.source_marker,
                        tx.remote_ip,
                        tx.call_ctx,
                        tx.request_id,
                        tx.packet_kind,
                        tx.port_name,
                        tx.radius_server,
                        tx.radius_group,
                        tx.radius_server_idx,
                        tx.request_type,
                        tx.acct_session_id,
                        tx.h323_conf_id,
                        norm_tag,
                        tx.calling_station_id,
                        tx.called_station_id,
                        tx.in_trunk,
                        tx.out_trunk,
                        tx.reply_status,
                        tx.reply_time_ms,
                        tx.reply_message,
                        tx.release_cause,
                        tx.send_count,
                        json.dumps(tx.attempts, ensure_ascii=False),
                        tx.retries_exhausted,
                        tx.call_released,
                        json.dumps(tx.request_attrs, ensure_ascii=False),
                        json.dumps(tx.reply_attrs, ensure_ascii=False),
                        "\n".join(tx.raw_lines),
                    )
                    if tx.h323_conf_id:
                        affected_sids.add(tx.h323_conf_id)
                    if tx.acct_session_id:
                        affected_sids.add(tx.acct_session_id)
                    if norm_tag:
                        affected_tags.add(norm_tag)
                        spaced_tag = format_unique_tag_spaced(norm_tag)
                        if spaced_tag:
                            affected_sids.add(spaced_tag)

                # Opportunistically backfill any already-loaded CDR details rows waiting on late Syslog,
                # recomputing full multi-server summary across ALL transactions of each call so e.g.
                # `Timeout -> Accept` or `Timeout -> Reject` updates all 5 AntiFraud columns accurately.
                # Uses exact `radius_acct_session_id = ANY($3)` to hit `idx_smg_cdr_details_radius_sid` (<0.1ms)
                # instead of an unindexed `regexp_replace` scan across 4 days of CDRs.
                if affected_sids:
                    has_details = await conn.fetchval(
                        "SELECT to_regclass('block_smg_cdr.cdr_details') IS NOT NULL"
                    )
                    if has_details:
                        min_call_dt = min(tx.event_time for tx in txs) - timedelta(days=2)
                        max_call_dt = max(tx.event_time for tx in txs) + timedelta(days=2)
                        sids_list = sorted(affected_sids)
                        cdr_rows = await conn.fetch(
                            """
                            SELECT id, call_time, radius_acct_session_id, rejecting_radius_server
                            FROM block_smg_cdr.cdr_details
                            WHERE call_time >= $1
                              AND call_time <= $2
                              AND radius_acct_session_id = ANY($3::text[])
                            """,
                            min_call_dt,
                            max_call_dt,
                            sids_list,
                        )
                        if cdr_rows:
                            servers_by_ip = await load_antifraud_servers_by_ip(conn)
                            cdr_sids = sorted(
                                {
                                    str(r["radius_acct_session_id"]).strip()
                                    for r in cdr_rows
                                    if r["radius_acct_session_id"]
                                }
                            )
                            cdr_tags = sorted(
                                {
                                    t
                                    for s in cdr_sids
                                    if (t := normalize_unique_tag(s)) is not None
                                }
                            )
                            all_tx_rows = await conn.fetch(
                                """
                                SELECT
                                    id, event_time, packet_kind, request_id, radius_server,
                                    request_type, acct_session_id, h323_conf_id, unique_tag,
                                    reply_status, reply_time_ms, release_cause,
                                    send_count, attempts, retries_exhausted, call_released,
                                    CASE
                                        WHEN NOT call_released
                                         AND release_cause IS NULL
                                         AND lower(COALESCE(reply_status, '')) IN ('reject', 'timeout')
                                        THEN raw_lines
                                        ELSE NULL
                                    END AS raw_lines
                                FROM block_smg_syslog.antifraud_transactions
                                WHERE h323_conf_id = ANY($1::text[])
                                   OR acct_session_id = ANY($1::text[])
                                   OR unique_tag = ANY($2::text[])
                                ORDER BY event_time ASC, id ASC
                                """,
                                cdr_sids,
                                cdr_tags,
                            )
                            txs_by_key: dict[str, list[Any]] = {}
                            for tr in all_tx_rows:
                                keys: set[str] = set()
                                if tr["h323_conf_id"]:
                                    keys.add(str(tr["h323_conf_id"]).strip())
                                    nt = normalize_unique_tag(tr["h323_conf_id"])
                                    if nt:
                                        keys.add(nt)
                                if tr["acct_session_id"]:
                                    keys.add(str(tr["acct_session_id"]).strip())
                                if tr["unique_tag"]:
                                    keys.add(str(tr["unique_tag"]).strip().lower())
                                for k in keys:
                                    txs_by_key.setdefault(k, []).append(tr)

                            for cr in cdr_rows:
                                rsid = str(cr["radius_acct_session_id"]).strip()
                                rtag = normalize_unique_tag(rsid)
                                seen_ids: set[int] = set()
                                matched: list[Any] = []
                                for k in (rsid, rtag):
                                    if not k:
                                        continue
                                    for tr in txs_by_key.get(k, ()):
                                        tid = int(tr["id"])
                                        if tid not in seen_ids:
                                            seen_ids.add(tid)
                                            matched.append(tr)
                                matched.sort(key=lambda r: (r["event_time"], int(r["id"])))
                                summary = summarize_antifraud_exchange(
                                    matched,
                                    servers_by_ip,
                                    rejecting_radius_server=cr["rejecting_radius_server"],
                                )
                                delays = summary["delays"]
                                await conn.execute(
                                    """
                                    UPDATE block_smg_cdr.cdr_details
                                    SET antifraud_status = $1,
                                        antifraud_attempt_status = $2,
                                        af_delay_dev = $3,
                                        af_delay_prod = $4,
                                        af_delay_parking = $5
                                    WHERE id = $6 AND call_time = $7
                                    """,
                                    summary["category"],
                                    summary["exchange_status"],
                                    delays["dev"],
                                    delays["prod"],
                                    delays["parking"],
                                    int(cr["id"]),
                                    cr["call_time"],
                                )
                                cdr_updated += 1
        if cdr_updated > 0:
            try:
                await notify_smg_cdr_details_updated(self._pool)
            except Exception:
                logger.debug("Non-fatal error notifying smg_cdr_details after late AntiFraud backfill", exc_info=True)
        return len(txs)

    async def flush_once(self, *, force_antifraud: bool = False) -> dict[str, int]:
        """Flush active file handles, event batches, and completed AntiFraud transactions to DB."""
        dirty_handles = self._archive.flush_all()
        if dirty_handles:
            try:
                await self._upsert_active_slots_db(dirty_handles)
                self._archive.mark_synced(dirty_handles)
            except Exception:
                self._db_errors += 1
                logger.exception("Failed to sync active Syslog archive slots to DB")

        events_flushed = await self._flush_events_db()

        ready_af = self._antifraud.drain_ready(force_all=force_antifraud)
        af_flushed = 0
        if ready_af:
            try:
                af_flushed = await self._persist_antifraud_transactions(ready_af)
            except Exception:
                self._db_errors += 1
                logger.exception("Failed to persist %d AntiFraud transaction(s)", len(ready_af))

        now_mono = time.monotonic()
        if self._force_notify or (
            self._pending_notify and (now_mono - self._last_notify_mono) >= _NOTIFY_THROTTLE_SECONDS
        ):
            self._pending_notify = False
            self._force_notify = False
            self._last_notify_mono = now_mono
            await self._notify_syslog_block_updated()

        return {
            "active_synced": len(dirty_handles),
            "events_flushed": events_flushed,
            "antifraud_flushed": af_flushed,
        }

    async def rotate_expired_slots(self, *, now_utc: datetime | None = None) -> int:
        """Close and gzip-compress any expired 10-minute slots."""
        expired = self._archive.pop_expired_slots(now_utc or datetime.now(timezone.utc))
        rotated = 0
        for handle in expired:
            try:
                closed = await self._archive.compress_slot(handle)
                await self._upsert_closed_slot_db(closed)
                rotated += 1
                logger.info(
                    "Archived 10-min SMG Syslog block %s: lines=%d, raw=%dB, gz=%dB",
                    closed.rel_path,
                    closed.line_count,
                    closed.raw_bytes,
                    closed.compressed_bytes,
                )
            except Exception:
                logger.exception("Failed to archive expired Syslog slot %s", handle.rel_path)
        if rotated:
            self._pending_notify = True
            self._force_notify = True
        return rotated

    async def recover_unclosed_past_slots(self) -> int:
        """On startup, compress past active `.log` blocks and seed stats for current open active slots."""
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=10, seconds=5)
        try:
            async with self._pool.acquire() as conn:
                has_table = await conn.fetchval(
                    "SELECT to_regclass('block_smg_syslog.archive_blocks') IS NOT NULL"
                )
                if not has_table:
                    return 0
                current_rows = await conn.fetch(
                    """
                    SELECT node_key, slot_local_start, line_count, raw_bytes, first_received_at
                    FROM block_smg_syslog.archive_blocks
                    WHERE is_active = TRUE
                      AND is_compressed = FALSE
                      AND slot_utc_start > $1
                    """,
                    cutoff,
                )
                if current_rows:
                    self._archive.seed_existing_slot_stats(
                        {
                            (str(r["node_key"]), r["slot_local_start"]): (
                                int(r["line_count"] or 0),
                                int(r["raw_bytes"] or 0),
                                r["first_received_at"],
                            )
                            for r in current_rows
                        }
                    )
                rows = await conn.fetch(
                    """
                    SELECT
                        id, node_key, source_marker, source_node_name, source_address,
                        source_timezone, remote_ip, slot_local_start, slot_utc_start,
                        rel_path, line_count, first_received_at, last_received_at
                    FROM block_smg_syslog.archive_blocks
                    WHERE is_active = TRUE
                      AND is_compressed = FALSE
                      AND slot_utc_start <= $1
                    ORDER BY slot_utc_start ASC
                    """,
                    cutoff,
                )
        except Exception:
            logger.exception("Failed to query unclosed Syslog slots on startup")
            return 0

        recovered = 0
        for row in rows:
            rel_path = str(row["rel_path"])
            try:
                abs_path = resolve_archive_file_path(self._archive.root, rel_path)
                if not abs_path.is_file():
                    # Check if already compressed before crash
                    gz_candidate = abs_path.with_name(abs_path.name + ".gz")
                    if gz_candidate.is_file():
                        async with self._pool.acquire() as conn:
                            await conn.execute(
                                """
                                UPDATE block_smg_syslog.archive_blocks
                                SET rel_path = $2,
                                    is_active = FALSE,
                                    is_compressed = TRUE,
                                    compressed_bytes = $3,
                                    closed_at = COALESCE(closed_at, NOW())
                                WHERE id = $1
                                """,
                                int(row["id"]),
                                str(gz_candidate.relative_to(self._archive.root.resolve())),
                                gz_candidate.stat().st_size,
                            )
                        recovered += 1
                    continue

                lines_disk, _ = await asyncio.to_thread(count_file_lines_and_bytes_sync, abs_path)
                gz_path, raw_bytes, compressed_bytes, sha256 = await asyncio.to_thread(
                    compress_log_file_sync,
                    abs_path,
                )
                rel_gz = str(gz_path.relative_to(self._archive.root.resolve()))
                async with self._pool.acquire() as conn:
                    await conn.execute(
                        """
                        UPDATE block_smg_syslog.archive_blocks
                        SET rel_path = $2,
                            is_active = FALSE,
                            is_compressed = TRUE,
                            line_count = GREATEST(line_count, $3),
                            raw_bytes = $4,
                            compressed_bytes = $5,
                            sha256 = $6,
                            closed_at = NOW()
                        WHERE id = $1
                        """,
                        int(row["id"]),
                        rel_gz,
                        lines_disk,
                        raw_bytes,
                        compressed_bytes,
                        sha256,
                    )
                recovered += 1
            except Exception:
                logger.exception("Failed to recover unclosed Syslog slot %s", rel_path)

        if recovered:
            logger.info("Recovered and compressed %d unclosed past Syslog archive block(s)", recovered)
        return recovered

    async def run_housekeeping(self) -> int:
        """Drop expired daily partitions of `block_smg_syslog.events` (archives & AntiFraud stay forever)."""
        try:
            async with self._pool.acquire() as conn:
                has_fn = await conn.fetchval(
                    "SELECT to_regprocedure('block_smg_syslog.drop_expired_events_partitions(integer)') IS NOT NULL"
                )
                if not has_fn:
                    return 0
                dropped = int(
                    await conn.fetchval(
                        "SELECT block_smg_syslog.drop_expired_events_partitions($1)",
                        self._cfg.db_retention_days,
                    )
                    or 0
                )
            if dropped:
                self._ensured_event_days.clear()
                logger.info(
                    "Dropped %d expired daily Syslog events partition(s) (retention=%d days)",
                    dropped,
                    self._cfg.db_retention_days,
                )
            return dropped
        except Exception:
            logger.exception("Failed to prune expired Syslog events partitions")
            return 0

    async def _notify_syslog_block_updated(self) -> None:
        now = datetime.now(timezone.utc)
        try:
            async with self._pool.acquire() as conn:
                total_blocks = int(
                    await conn.fetchval("SELECT COUNT(*) FROM block_smg_syslog.archive_blocks") or 0
                )
                version: int = await conn.fetchval(
                    """
                    INSERT INTO core.block_state (
                        block_id, data_version, sync_status, last_synced_at, last_error, row_count_estimate, updated_at
                    )
                    VALUES ($1, 1, 'ok', $2, NULL, $3, $2)
                    ON CONFLICT (block_id) DO UPDATE SET
                        data_version = core.block_state.data_version + 1,
                        sync_status = 'ok',
                        last_synced_at = $2,
                        last_error = NULL,
                        row_count_estimate = $3,
                        updated_at = $2
                    RETURNING data_version
                    """,
                    SMG_SYSLOG_BLOCK_ID,
                    now,
                    total_blocks,
                )
                payload = json.dumps(
                    {
                        "block_id": SMG_SYSLOG_BLOCK_ID,
                        "version": version,
                        "sync_status": "ok",
                        "last_error": None,
                        "ts": now.isoformat(),
                    }
                )
                await conn.execute("SELECT pg_notify($1, $2)", BLOCK_UPDATED_CHANNEL, payload)
        except Exception:
            logger.debug("Non-fatal error notifying smg_syslog block state", exc_info=True)

    async def shutdown(self) -> None:
        await self.flush_once(force_antifraud=True)
        # Drain any remaining queued events beyond the per-tick batch cap before exit
        while self._event_queue:
            flushed = await self._flush_events_db()
            if flushed <= 0:
                break
        self._archive.close_all_for_shutdown()


class _SyslogUdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, runtime: SmgSyslogRuntime) -> None:
        self._runtime = runtime

    def datagram_received(self, data: bytes, addr: tuple[Any, ...]) -> None:
        remote_ip = str(addr[0]) if addr else ""
        try:
            self._runtime.handle_datagram(data, remote_ip)
        except Exception:
            logger.exception("Unhandled error processing UDP syslog datagram from %s", remote_ip)

    def error_received(self, exc: Exception) -> None:
        logger.warning("UDP Syslog socket error: %s", exc)


async def _start_health_server(
    runtime: SmgSyslogRuntime,
    *,
    host: str,
    port: int,
) -> asyncio.AbstractServer:
    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await asyncio.wait_for(reader.read(1024), timeout=2.0)
            body = json.dumps(runtime.health_snapshot(), ensure_ascii=False).encode("utf-8")
            response = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json; charset=utf-8\r\n"
                + f"Content-Length: {len(body)}\r\n".encode("ascii")
                + b"Connection: close\r\n\r\n"
                + body
            )
            writer.write(response)
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()

    return await asyncio.start_server(_handle, host=host, port=port)


async def run_syslog_receiver() -> None:
    logging.basicConfig(
        level=getattr(logging, settings.oss_log_level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    db = Database(settings.database_url, command_timeout=settings.oss_db_command_timeout)
    await db.connect()
    pool = db.require_pool()

    archive_dir = Path(settings.oss_syslog_archive_dir)
    udp_port = int(settings.oss_syslog_port)
    bind_host = settings.oss_syslog_bind_host
    health_port = int(settings.oss_syslog_health_port)

    runtime = SmgSyslogRuntime(pool, archive_dir=archive_dir, udp_port=udp_port)
    await runtime.reload_config()
    await runtime.recover_unclosed_past_slots()

    loop = asyncio.get_running_loop()
    transport, _protocol = await loop.create_datagram_endpoint(
        lambda: _SyslogUdpProtocol(runtime),
        local_addr=(bind_host, udp_port),
    )

    # Request a generous kernel receive buffer (default 32 MiB) to avoid UDP packet drops on trace bursts
    actual_rcvbuf = 0
    sock = transport.get_extra_info("socket")
    if sock is not None:
        desired = max(262_144, int(settings.oss_syslog_recv_buffer_bytes))
        with suppress(OSError):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, desired)
        with suppress(OSError):
            actual_rcvbuf = int(sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF))

    runtime.set_listening(recv_buffer_bytes=actual_rcvbuf)
    health_server = await _start_health_server(runtime, host="0.0.0.0", port=health_port)

    logger.info(
        "SMG Syslog UDP receiver listening on %s:%d/udp (SO_RCVBUF=%d, health=%d, enabled=%s, archive_dir=%s)",
        bind_host,
        udp_port,
        actual_rcvbuf,
        health_port,
        runtime.health_snapshot()["enabled"],
        archive_dir,
    )

    stop_event = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)

    # Listen for PG notifications to reload settings immediately after UI Save
    reload_flag = asyncio.Event()
    listen_conn: asyncpg.Connection | None = None
    try:
        listen_conn = await asyncpg.connect(settings.database_url)
        await listen_conn.add_listener(
            BLOCK_UPDATED_CHANNEL,
            lambda *_args: reload_flag.set(),
        )
    except Exception:
        logger.warning("Could not establish PG LISTEN for instant Syslog config reload; falling back to polling")

    last_rotate = time.monotonic()
    last_config = time.monotonic()
    last_housekeeping = 0.0

    try:
        while not stop_event.is_set():
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=_FLUSH_INTERVAL_SECONDS)
            if stop_event.is_set():
                break

            now_mono = time.monotonic()
            if reload_flag.is_set() or (now_mono - last_config) >= _CONFIG_POLL_INTERVAL_SECONDS:
                reload_flag.clear()
                last_config = now_mono
                await runtime.reload_config()

            await runtime.flush_once()

            if (now_mono - last_rotate) >= _ROTATE_INTERVAL_SECONDS:
                last_rotate = now_mono
                await runtime.rotate_expired_slots()

            if (now_mono - last_housekeeping) >= _HOUSEKEEPING_INTERVAL_SECONDS:
                last_housekeeping = now_mono
                await runtime.run_housekeeping()
    finally:
        logger.info("Shutting down SMG Syslog UDP receiver...")
        transport.close()
        health_server.close()
        with suppress(Exception):
            await health_server.wait_closed()
        if listen_conn is not None:
            with suppress(Exception):
                await listen_conn.close()
        await runtime.shutdown()
        await db.close()


def main() -> None:
    asyncio.run(run_syslog_receiver())


if __name__ == "__main__":
    main()
