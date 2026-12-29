from __future__ import annotations

import logging
import re
import time
import weakref
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

import asyncpg
import httpx

from app.core.block_contract import BlockDefinition, CollectorContext, ColumnSpec
from app.core.migrations import MIGRATION_ADVISORY_LOCK_NS
from app.core.settings_store import get_group_settings_raw
from blocks.rtu_cdr.details_service import (
    CDR_DETAILS_WRITE_LOCK_KEY,
    notify_rtu_cdr_details_updated,
    notify_rtu_cdr_marking_updated,
)
from blocks.rtu_cdr.ftp_config import RTU_CDR_GROUP_ID
from blocks.rtu_cdr.month_scope import month_bounds_naive_utc, parse_month_key
from blocks.rtu_cdr.voipmonitor_client import (
    VoipmonitorApiError,
    VoipmonitorClient,
    VoipmonitorConfig,
    VoipmonitorConfigError,
    normalize_voipmonitor_base_url,
    parse_voipmonitor_config,
)

logger = logging.getLogger("oss.rtu_cdr.calltrace")

MAX_CALLTRACE_ATTEMPTS = 5
# Backoff delays before attempt #1, #2, #3, #4 (attempt #0 runs immediately).
CALLTRACE_RETRY_BACKOFF_MINUTES: tuple[int, ...] = (0, 2, 5, 15, 30)
CALLTRACE_MATCH_MAX_TIME_DIFF_SECONDS = 15.0
CALLTRACE_WINDOW_SPAN = timedelta(minutes=30)
CALLTRACE_WINDOW_PADDING = timedelta(seconds=90)
CALLTRACE_MAX_PENDING_PER_RUN = 10_000

_CALLTRACE_ENRICH_LOCK_KEY = "block:block_rtu_cdr:calltrace_enrich"
VOIPMONITOR_URL_CACHE_TTL_SECONDS = 30.0
_VM_URL_CACHE_MISS = object()
_vm_url_cache: weakref.WeakKeyDictionary[Any, tuple[float, str | None]] = weakref.WeakKeyDictionary()
_vm_url_fallback_cache: dict[int, tuple[float, str | None]] = {}
_POSITIVE_INT_RE = re.compile(r"^\d+$")
_VM_DT_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S",
)


def extract_ip_only(addr: Any) -> str | None:
    """Extract bare IPv4/IPv6 address from `ip:port` or plain `ip` strings."""
    if addr is None:
        return None
    s = str(addr).strip()
    if not s:
        return None
    if s.startswith("["):
        end = s.find("]")
        if end > 1:
            return s[1:end].strip() or None
    # IPv4:port has exactly one colon; bare IPv6 has multiple colons
    if s.count(":") == 1:
        host, _port = s.rsplit(":", 1)
        return host.strip() or None
    return s


_MIN_VM_YEAR = 2000
_MAX_VM_YEAR = 2100
_MAX_CONSECUTIVE_WINDOW_ERRORS = 3


def _to_naive_utc(dt: datetime) -> datetime | None:
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    if dt.year < _MIN_VM_YEAR or dt.year > _MAX_VM_YEAR:
        return None
    return dt


def parse_voipmonitor_timestamp(raw: Any) -> datetime | None:
    """Parse VoIPmonitor UTC timestamp (with or without milliseconds/offset) into naive UTC datetime."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return _to_naive_utc(raw)
    s = str(raw).strip()
    if not s:
        return None
    cleaned = s[:-1] if s.endswith(("Z", "z")) else s
    for fmt in _VM_DT_FORMATS:
        try:
            return _to_naive_utc(datetime.strptime(cleaned, fmt))
        except ValueError:
            continue
    try:
        iso_text = f"{s[:-1]}+00:00" if s.endswith(("Z", "z")) else s
        return _to_naive_utc(datetime.fromisoformat(iso_text))
    except ValueError:
        return None


def _clean_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _clean_cdr_id(val: Any) -> str | None:
    s = _clean_str(val)
    if s is None or not _POSITIVE_INT_RE.match(s) or s == "0":
        return None
    return s


def _parse_sensor_id(val: Any) -> int | None:
    s = _clean_str(val)
    if s is None:
        return None
    try:
        return int(s)
    except ValueError:
        return None


def is_voipmonitor_configured(raw_settings: Mapping[str, str]) -> bool:
    """Return True if URL, login, and password for VoIPmonitor are all present."""
    return bool(
        (raw_settings.get("voipmonitor_url") or "").strip()
        and (raw_settings.get("voipmonitor_login") or "").strip()
        and (raw_settings.get("voipmonitor_password") or "")
    )


def build_voipmonitor_link_template(raw_settings: Mapping[str, str]) -> str | None:
    """Build `{base_url}/admin.php?cdrId={value}` template from stored `voipmonitor_url`."""
    raw_url = (raw_settings.get("voipmonitor_url") or "").strip()
    if not raw_url:
        return None
    try:
        base_url = normalize_voipmonitor_base_url(raw_url)
    except VoipmonitorConfigError:
        return None
    return f"{base_url}/admin.php?cdrId={{value}}"


def invalidate_voipmonitor_url_cache(pool: Any | None = None) -> None:
    """Clear cached `voipmonitor_url` link templates (all pools or one pool)."""
    if pool is None:
        _vm_url_cache.clear()
        _vm_url_fallback_cache.clear()
        return
    try:
        _vm_url_cache.pop(pool, None)
    except TypeError:
        _vm_url_fallback_cache.pop(id(pool), None)


def _get_cached_voipmonitor_link_template(pool: Any) -> Any:
    now = time.monotonic()
    try:
        entry = _vm_url_cache.get(pool)
        if entry is None:
            return _VM_URL_CACHE_MISS
        expires_at, val = entry
        if now >= expires_at:
            _vm_url_cache.pop(pool, None)
            return _VM_URL_CACHE_MISS
        return val
    except TypeError:
        pid = id(pool)
        entry = _vm_url_fallback_cache.get(pid)
        if entry is None:
            return _VM_URL_CACHE_MISS
        expires_at, val = entry
        if now >= expires_at:
            _vm_url_fallback_cache.pop(pid, None)
            return _VM_URL_CACHE_MISS
        return val


def _set_cached_voipmonitor_link_template(
    pool: Any,
    value: str | None,
    *,
    ttl_seconds: float = VOIPMONITOR_URL_CACHE_TTL_SECONDS,
) -> None:
    if ttl_seconds <= 0:
        return
    entry = (time.monotonic() + ttl_seconds, value)
    try:
        _vm_url_cache[pool] = entry
    except TypeError:
        _vm_url_fallback_cache[id(pool)] = entry


async def fetch_voipmonitor_link_template_cached(
    pool: asyncpg.Pool,
    *,
    ttl_seconds: float = VOIPMONITOR_URL_CACHE_TTL_SECONDS,
) -> str | None:
    """Fetch only `voipmonitor_url` (no secret decryption) with a short per-pool TTL cache."""
    cached = _get_cached_voipmonitor_link_template(pool)
    if cached is not _VM_URL_CACHE_MISS:
        return cached

    async with pool.acquire() as conn:
        raw_url = await conn.fetchval(
            """
            SELECT value
            FROM core.block_group_settings
            WHERE group_id = $1 AND setting_key = 'voipmonitor_url'
            """,
            RTU_CDR_GROUP_ID,
        )
    link_template = build_voipmonitor_link_template({"voipmonitor_url": str(raw_url or "")})
    _set_cached_voipmonitor_link_template(pool, link_template, ttl_seconds=ttl_seconds)
    return link_template


async def resolve_rtu_cdr_details_columns(
    pool: asyncpg.Pool,
    block: BlockDefinition,
    _view_id: str | None,
) -> tuple[ColumnSpec, ...] | None:
    """Attach dynamic VoIPmonitor `?cdrId={value}` links to `calltrace_in` and `calltrace_out`."""
    link_template = await fetch_voipmonitor_link_template_cached(pool)
    if not link_template:
        return block.columns
    return tuple(
        replace(col, link_template=link_template)
        if col.key in ("calltrace_in", "calltrace_out")
        else col
        for col in block.columns
    )


def match_voipmonitor_leg(
    *,
    expected_call_id: str | None,
    expected_src_ip: str | None,
    expected_dst_ip: str | None,
    ref_time: datetime | None,
    candidates: Sequence[Mapping[str, Any]],
    required_sensor_id: int | None = None,
    max_time_diff_seconds: float = CALLTRACE_MATCH_MAX_TIME_DIFF_SECONDS,
) -> str | None:
    """Strictly verify a single VoIPmonitor CDR card for one RTU call leg (zero false positives).

    A candidate is accepted ONLY when ALL 4 checks pass simultaneously:
      1. Exact SIP `callId` equality (case-sensitive, no wildcard/substring match).
      2. Exact signaling IP pair and direction (`sipcallerip` == `expected_src_ip` and
         `sipcalledip` == `expected_dst_ip`).
      3. UTC timestamp proximity (`|calldate - ref_time| <= max_time_diff_seconds`).
      4. Optional `id_sensor == required_sensor_id` (if explicitly configured).

    Returns the VoIPmonitor numeric `cdrId` ONLY when strictly one unique `cdrId` matches.
    Returns `None` on zero matches, missing inputs, or any ambiguity (>1 distinct `cdrId`).
    """
    exp_cid = _clean_str(expected_call_id)
    exp_src = extract_ip_only(expected_src_ip)
    exp_dst = extract_ip_only(expected_dst_ip)
    if not exp_cid or not exp_src or not exp_dst or ref_time is None:
        return None
    ref_naive = _to_naive_utc(ref_time)
    if ref_naive is None:
        return None

    matched_ids: set[str] = set()
    for cand in candidates:
        if _clean_str(cand.get("callId")) != exp_cid:
            continue
        if required_sensor_id is not None:
            if _parse_sensor_id(cand.get("id_sensor")) != required_sensor_id:
                continue
        cdr_id = _clean_cdr_id(cand.get("cdrId"))
        if cdr_id is None:
            continue
        if extract_ip_only(cand.get("sipcallerip")) != exp_src:
            continue
        if extract_ip_only(cand.get("sipcalledip")) != exp_dst:
            continue
        vm_dt = parse_voipmonitor_timestamp(cand.get("calldate"))
        if vm_dt is None:
            continue
        if abs((vm_dt - ref_naive).total_seconds()) > max_time_diff_seconds:
            continue
        matched_ids.add(cdr_id)

    if len(matched_ids) == 1:
        return next(iter(matched_ids))
    return None


@dataclass(frozen=True, slots=True)
class PendingCalltraceRow:
    cdr_date: datetime
    cdr_id: str
    calltrace_in: str | None
    calltrace_out: str | None
    calltrace_attempts: int
    setup_time: datetime | None
    term_setup_time: datetime | None
    src_in_leg_call_id: str | None
    src_out_leg_call_id: str | None
    remote_src_sig_address: str | None
    local_src_sig_address: str | None
    local_dst_sig_address: str | None
    remote_dst_sig_address: str | None

    @property
    def anchor_time(self) -> datetime:
        return self.setup_time or self.cdr_date

    @property
    def min_ref_time(self) -> datetime:
        t1 = self.setup_time or self.cdr_date
        t2 = self.term_setup_time or t1
        return t1 if t1 <= t2 else t2

    @property
    def max_ref_time(self) -> datetime:
        t1 = self.setup_time or self.cdr_date
        t2 = self.term_setup_time or t1
        return t1 if t1 >= t2 else t2


def group_pending_rows_into_windows(
    rows: Sequence[PendingCalltraceRow],
    *,
    max_span: timedelta = CALLTRACE_WINDOW_SPAN,
) -> list[list[PendingCalltraceRow]]:
    """Group pending rows into minimal chronological windows spanning at most `max_span`."""
    if not rows:
        return []
    ordered = sorted(rows, key=lambda r: (r.anchor_time, r.cdr_id))
    windows: list[list[PendingCalltraceRow]] = []
    current: list[PendingCalltraceRow] = [ordered[0]]
    win_start = ordered[0].anchor_time

    for row in ordered[1:]:
        if row.anchor_time - win_start <= max_span:
            current.append(row)
        else:
            windows.append(current)
            current = [row]
            win_start = row.anchor_time
    if current:
        windows.append(current)
    return windows


def _is_row_due_for_attempt(
    attempts: int,
    checked_at: datetime | None,
    now_utc: datetime,
) -> bool:
    if attempts >= MAX_CALLTRACE_ATTEMPTS:
        return False
    if attempts <= 0 or checked_at is None:
        return True
    backoff_idx = min(attempts, len(CALLTRACE_RETRY_BACKOFF_MINUTES) - 1)
    required_delay = timedelta(minutes=CALLTRACE_RETRY_BACKOFF_MINUTES[backoff_idx])
    checked_aware = (
        checked_at.replace(tzinfo=timezone.utc)
        if checked_at.tzinfo is None
        else checked_at.astimezone(timezone.utc)
    )
    now_aware = (
        now_utc.replace(tzinfo=timezone.utc)
        if now_utc.tzinfo is None
        else now_utc.astimezone(timezone.utc)
    )
    return (now_aware - checked_aware) >= required_delay


async def reset_calltrace_attempts(
    pool: asyncpg.Pool,
    *,
    month_key: str | None = None,
) -> int:
    """Reset retry counters for unresolved rows so they are re-checked immediately."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock($1, hashtext($2))",
                MIGRATION_ADVISORY_LOCK_NS,
                CDR_DETAILS_WRITE_LOCK_KEY,
            )
            if month_key:
                year, month, _ = parse_month_key(month_key)
                start, end = month_bounds_naive_utc(year, month)
                tag = await conn.execute(
                    """
                    UPDATE block_rtu_cdr.cdr_details
                    SET calltrace_attempts = 0,
                        calltrace_checked_at = NULL
                    WHERE cdr_date >= $1 AND cdr_date < $2
                      AND (calltrace_in IS NULL OR calltrace_out IS NULL)
                    """,
                    start,
                    end,
                )
            else:
                tag = await conn.execute(
                    """
                    UPDATE block_rtu_cdr.cdr_details
                    SET calltrace_attempts = 0,
                        calltrace_checked_at = NULL
                    WHERE calltrace_in IS NULL OR calltrace_out IS NULL
                    """
                )
    try:
        return int(tag.split()[-1])
    except (ValueError, IndexError):
        return 0


async def _fetch_pending_rows(
    pool: asyncpg.Pool,
    *,
    now_utc: datetime,
    month_key: str | None = None,
    limit: int = CALLTRACE_MAX_PENDING_PER_RUN,
) -> list[PendingCalltraceRow]:
    now_aware = (
        now_utc.replace(tzinfo=timezone.utc)
        if now_utc.tzinfo is None
        else now_utc.astimezone(timezone.utc)
    )
    params: list[Any] = [MAX_CALLTRACE_ATTEMPTS, now_aware]
    month_sql = ""
    if month_key:
        year, month, _ = parse_month_key(month_key)
        start, end = month_bounds_naive_utc(year, month)
        month_sql = "AND d.cdr_date >= $3 AND d.cdr_date < $4"
        params.extend([start, end])
    params.append(limit)
    limit_param = f"${len(params)}"

    # Enforce retry backoff directly in SQL so rows waiting on backoff NEVER fill LIMIT
    # and starve freshly arrived calls (calltrace_attempts = 0).
    sql = f"""
        SELECT
            d.cdr_date,
            d.cdr_id,
            d.calltrace_in,
            d.calltrace_out,
            d.calltrace_attempts,
            d.calltrace_checked_at,
            r.setup_time,
            r.term_setup_time,
            r.src_in_leg_call_id,
            r.src_out_leg_call_id,
            r.remote_src_sig_address,
            r.local_src_sig_address,
            r.local_dst_sig_address,
            r.remote_dst_sig_address
        FROM block_rtu_cdr.cdr_details d
        JOIN block_rtu_cdr.raw_cdrs r
          ON r.cdr_date = d.cdr_date AND r.cdr_id = d.cdr_id
        WHERE (d.calltrace_in IS NULL OR d.calltrace_out IS NULL)
          AND d.calltrace_attempts < $1
          AND (
              d.calltrace_attempts <= 0
              OR d.calltrace_checked_at IS NULL
              OR d.calltrace_checked_at <= $2::timestamptz - (
                  CASE d.calltrace_attempts
                      WHEN 1 THEN INTERVAL '2 minutes'
                      WHEN 2 THEN INTERVAL '5 minutes'
                      WHEN 3 THEN INTERVAL '15 minutes'
                      ELSE INTERVAL '30 minutes'
                  END
              )
          )
          {month_sql}
        ORDER BY d.cdr_date ASC, d.cdr_id ASC
        LIMIT {limit_param}
    """
    async with pool.acquire() as conn:
        records = await conn.fetch(sql, *params)

    due: list[PendingCalltraceRow] = []
    for rec in records:
        attempts = int(rec["calltrace_attempts"] or 0)
        if not _is_row_due_for_attempt(attempts, rec["calltrace_checked_at"], now_aware):
            continue
        due.append(
            PendingCalltraceRow(
                cdr_date=rec["cdr_date"],
                cdr_id=str(rec["cdr_id"]),
                calltrace_in=_clean_str(rec["calltrace_in"]),
                calltrace_out=_clean_str(rec["calltrace_out"]),
                calltrace_attempts=attempts,
                setup_time=rec["setup_time"],
                term_setup_time=rec["term_setup_time"],
                src_in_leg_call_id=_clean_str(rec["src_in_leg_call_id"]),
                src_out_leg_call_id=_clean_str(rec["src_out_leg_call_id"]),
                remote_src_sig_address=_clean_str(rec["remote_src_sig_address"]),
                local_src_sig_address=_clean_str(rec["local_src_sig_address"]),
                local_dst_sig_address=_clean_str(rec["local_dst_sig_address"]),
                remote_dst_sig_address=_clean_str(rec["remote_dst_sig_address"]),
            )
        )
    return due


async def _apply_window_updates(
    pool: asyncpg.Pool,
    updates: Sequence[tuple[datetime, str, str | None, str | None, int]],
    checked_at: datetime,
) -> None:
    if not updates:
        return
    cdr_dates = [u[0] for u in updates]
    cdr_ids = [u[1] for u in updates]
    ct_ins = [u[2] for u in updates]
    ct_outs = [u[3] for u in updates]
    attempts_list = [u[4] for u in updates]

    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock($1, hashtext($2))",
                MIGRATION_ADVISORY_LOCK_NS,
                CDR_DETAILS_WRITE_LOCK_KEY,
            )
            await conn.execute(
                """
                UPDATE block_rtu_cdr.cdr_details AS d
                SET calltrace_in = COALESCE(d.calltrace_in, u.calltrace_in),
                    calltrace_out = COALESCE(d.calltrace_out, u.calltrace_out),
                    calltrace_attempts = u.next_attempts,
                    calltrace_checked_at = $6
                FROM unnest(
                    $1::timestamp[],
                    $2::text[],
                    $3::text[],
                    $4::text[],
                    $5::smallint[]
                ) AS u(cdr_date, cdr_id, calltrace_in, calltrace_out, next_attempts)
                WHERE d.cdr_date = u.cdr_date
                  AND d.cdr_id = u.cdr_id
                """,
                cdr_dates,
                cdr_ids,
                ct_ins,
                ct_outs,
                attempts_list,
                checked_at,
            )


async def enrich_missing_calltraces(
    pool: asyncpg.Pool,
    *,
    month_key: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    now_utc: datetime | None = None,
    notify: bool = True,
) -> dict[str, int]:
    """Enrich unresolved `cdr_details.calltrace_in/out` rows against VoIPmonitor API.

    Strictly read-only against VoIPmonitor. Uses a non-blocking PostgreSQL advisory lock
    so concurrent worker/ingest triggers never overlap.
    """
    raw_settings = await get_group_settings_raw(pool, RTU_CDR_GROUP_ID)
    if not is_voipmonitor_configured(raw_settings):
        return {
            "checked": 0,
            "updated_rows": 0,
            "matched_in": 0,
            "matched_out": 0,
            "windows": 0,
            "skipped_unconfigured": 1,
        }

    cfg: VoipmonitorConfig = parse_voipmonitor_config(raw_settings, timeout_seconds=30.0)
    run_now = now_utc or datetime.now(timezone.utc)

    async with pool.acquire() as lock_conn:
        locked = bool(
            await lock_conn.fetchval(
                "SELECT pg_try_advisory_lock($1, hashtext($2))",
                MIGRATION_ADVISORY_LOCK_NS,
                _CALLTRACE_ENRICH_LOCK_KEY,
            )
        )
        if not locked:
            return {
                "checked": 0,
                "updated_rows": 0,
                "matched_in": 0,
                "matched_out": 0,
                "windows": 0,
                "skipped_locked": 1,
            }
        try:
            pending = await _fetch_pending_rows(
                pool,
                now_utc=run_now,
                month_key=month_key,
            )
            if not pending:
                return {
                    "checked": 0,
                    "updated_rows": 0,
                    "matched_in": 0,
                    "matched_out": 0,
                    "windows": 0,
                }

            windows = group_pending_rows_into_windows(pending)
            total_checked = 0
            total_updated_rows = 0
            total_matched_in = 0
            total_matched_out = 0
            succeeded_windows = 0
            failed_windows = 0
            consecutive_errors = 0
            last_window_error: Exception | None = None

            async with VoipmonitorClient(cfg, transport=transport) as client:
                for win_rows in windows:
                    win_min = min(r.min_ref_time for r in win_rows) - CALLTRACE_WINDOW_PADDING
                    win_max = max(r.max_ref_time for r in win_rows) + CALLTRACE_WINDOW_PADDING
                    start_str = win_min.strftime("%Y-%m-%d %H:%M:%S")
                    end_str = win_max.strftime("%Y-%m-%d %H:%M:%S")
                    try:
                        vm_rows = await client.get_voip_calls(
                            start_time=start_str,
                            start_time_to=end_str,
                            sensor_id=cfg.sensor_id,
                        )
                    except (VoipmonitorApiError, httpx.HTTPError) as exc:
                        failed_windows += 1
                        consecutive_errors += 1
                        last_window_error = exc
                        logger.warning(
                            "VoIPmonitor Calltrace window %s..%s failed (%d row(s) deferred): %s",
                            start_str,
                            end_str,
                            len(win_rows),
                            exc,
                        )
                        if consecutive_errors >= _MAX_CONSECUTIVE_WINDOW_ERRORS:
                            logger.warning(
                                "Aborting remaining VoIPmonitor Calltrace windows after %d consecutive errors",
                                consecutive_errors,
                            )
                            break
                        continue

                    consecutive_errors = 0
                    succeeded_windows += 1
                    by_call_id: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
                    for vm_row in vm_rows:
                        cid = _clean_str(vm_row.get("callId"))
                        if cid:
                            by_call_id[cid].append(vm_row)

                    updates: list[tuple[datetime, str, str | None, str | None, int]] = []
                    for row in win_rows:
                        total_checked += 1
                        new_in: str | None = None
                        new_out: str | None = None

                        if row.calltrace_in is None and row.src_in_leg_call_id:
                            new_in = match_voipmonitor_leg(
                                expected_call_id=row.src_in_leg_call_id,
                                expected_src_ip=row.remote_src_sig_address,
                                expected_dst_ip=row.local_src_sig_address,
                                ref_time=row.setup_time or row.cdr_date,
                                candidates=by_call_id.get(row.src_in_leg_call_id, ()),
                                required_sensor_id=cfg.sensor_id,
                            )

                        if row.calltrace_out is None and row.src_out_leg_call_id:
                            new_out = match_voipmonitor_leg(
                                expected_call_id=row.src_out_leg_call_id,
                                expected_src_ip=row.local_dst_sig_address,
                                expected_dst_ip=row.remote_dst_sig_address,
                                ref_time=row.term_setup_time or row.setup_time or row.cdr_date,
                                candidates=by_call_id.get(row.src_out_leg_call_id, ()),
                                required_sensor_id=cfg.sensor_id,
                            )

                        final_in = row.calltrace_in or new_in
                        final_out = row.calltrace_out or new_out

                        in_done = final_in is not None or not row.src_in_leg_call_id
                        out_done = final_out is not None or not row.src_out_leg_call_id
                        if in_done and out_done:
                            next_attempts = MAX_CALLTRACE_ATTEMPTS
                        else:
                            next_attempts = min(MAX_CALLTRACE_ATTEMPTS, row.calltrace_attempts + 1)

                        if new_in is not None:
                            total_matched_in += 1
                        if new_out is not None:
                            total_matched_out += 1
                        if new_in is not None or new_out is not None:
                            total_updated_rows += 1

                        updates.append(
                            (row.cdr_date, row.cdr_id, new_in, new_out, next_attempts)
                        )

                    await _apply_window_updates(pool, updates, run_now)

            if total_updated_rows > 0:
                logger.info(
                    "Enriched VoIPmonitor Calltrace: checked=%d, updated_rows=%d, matched_in=%d, matched_out=%d, windows=%d, failed_windows=%d",
                    total_checked,
                    total_updated_rows,
                    total_matched_in,
                    total_matched_out,
                    succeeded_windows,
                    failed_windows,
                )
                if notify:
                    await notify_rtu_cdr_details_updated(pool, preserve_running=True)

            if failed_windows > 0 and succeeded_windows == 0 and last_window_error is not None:
                raise last_window_error

            return {
                "checked": total_checked,
                "updated_rows": total_updated_rows,
                "matched_in": total_matched_in,
                "matched_out": total_matched_out,
                "windows": succeeded_windows,
                "failed_windows": failed_windows,
            }
        finally:
            if not lock_conn.is_closed():
                await lock_conn.execute(
                    "SELECT pg_advisory_unlock($1, hashtext($2))",
                    MIGRATION_ADVISORY_LOCK_NS,
                    _CALLTRACE_ENRICH_LOCK_KEY,
                )


async def enrich_missing_calltraces_safe(
    pool: asyncpg.Pool,
    *,
    month_key: str | None = None,
    notify: bool = True,
) -> dict[str, int] | None:
    """Best-effort wrapper for ingest/recalculate hooks (never breaks FTP ingest on API outage)."""
    try:
        return await enrich_missing_calltraces(pool, month_key=month_key, notify=notify)
    except (VoipmonitorConfigError, VoipmonitorApiError) as exc:
        logger.warning("VoIPmonitor Calltrace enrichment skipped due to API/config error: %s", exc)
        return None
    except Exception:
        logger.exception("Unexpected error during VoIPmonitor Calltrace enrichment")
        return None


async def collect_rtu_cdr_calltraces(ctx: CollectorContext) -> int:
    """Periodic worker collector for `rtu_cdr_details`: enriches all pending Calltrace In/Out."""
    stats = await enrich_missing_calltraces(ctx.pool, month_key=None, notify=False)
    ctx.data_changed = bool(stats and stats.get("updated_rows", 0) > 0)
    if ctx.data_changed:
        await notify_rtu_cdr_marking_updated(ctx.pool, preserve_running=True)
    async with ctx.pool.acquire() as conn:
        return int(
            await conn.fetchval(
                """
                SELECT COALESCE(SUM(row_count), 0)::bigint
                FROM block_rtu_cdr.monthly_stats
                WHERE view_key = 'details'
                """
            )
            or 0
        )
