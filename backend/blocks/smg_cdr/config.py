from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import asyncpg

from app.config import settings
from app.core.block_contract import ConnectionTestResult
from app.core.settings_store import SettingsValidationError
from app.db import BLOCK_UPDATED_CHANNEL, WORKER_COMMAND_CHANNEL, _truncate_notify_error
from blocks.rtu_cdr.ftp_config import (
    RTU_CDR_GROUP_ID,
    RtuCdrConfigError,
    _run_ftp_selfcheck_sync,
    parse_ftp_runtime_settings,
)
from blocks.smg_cdr.scope import VIEW_KEY_FILES, rebuild_monthly_node_stats
from blocks.smg_parking.collector import refresh_smg_parking_nodes_in_tx
from blocks.smg_parking.config import SMG_PARKING_BLOCK_ID, parse_parking_ssh_settings
from blocks.smg_syslog.config import (
    SMG_SYSLOG_BLOCK_ID,
    parse_antifraud_servers,
    parse_syslog_runtime_settings,
    sync_antifraud_servers_table_in_tx,
)

SMG_CDR_GROUP_ID = "smg_cdr"
SMG_CDR_DETAILS_BLOCK_ID = "smg_cdr_details"
SMG_CDR_RAW_BLOCK_ID = "smg_cdr_raw"
SMG_SOURCES_SETTING_KEY = "smg_sources"

SMG_TIMEZONE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Europe/Kaliningrad", "Калининград (UTC+2)"),
    ("Europe/Moscow", "Москва (UTC+3)"),
    ("Europe/Samara", "Самара (UTC+4)"),
    ("Asia/Yekaterinburg", "Екатеринбург (UTC+5)"),
    ("Asia/Omsk", "Омск (UTC+6)"),
    ("Asia/Novosibirsk", "Новосибирск (UTC+7)"),
    ("Asia/Krasnoyarsk", "Красноярск (UTC+7)"),
    ("Asia/Irkutsk", "Иркутск (UTC+8)"),
    ("Asia/Yakutsk", "Якутск (UTC+9)"),
    ("Asia/Vladivostok", "Владивосток (UTC+10)"),
    ("Asia/Magadan", "Магадан (UTC+11)"),
    ("Asia/Kamchatka", "Камчатка (UTC+12)"),
    ("UTC", "UTC (UTC+0)"),
)

_TIMEZONE_LABEL_BY_ID: dict[str, str] = dict(SMG_TIMEZONE_OPTIONS)


@dataclass(frozen=True, slots=True)
class SmgSourceConfig:
    node_name: str
    address: str
    marker: str
    timezone: str
    sort_order: int = 0

    @property
    def timezone_label(self) -> str:
        return _TIMEZONE_LABEL_BY_ID.get(self.timezone, self.timezone)


def parse_smg_sources(raw_settings: Mapping[str, str]) -> tuple[SmgSourceConfig, ...]:
    """Parse configured SMG-1016M gateway sources from `smg_sources` JSON setting."""
    raw_json = (raw_settings.get(SMG_SOURCES_SETTING_KEY) or "").strip()
    if not raw_json:
        return ()
    try:
        items = json.loads(raw_json)
    except json.JSONDecodeError:
        return ()
    if not isinstance(items, list):
        return ()

    sources: list[SmgSourceConfig] = []
    seen_markers: set[str] = set()
    seen_names: set[str] = set()
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        node_name = str(item.get("node_name") or "").strip()
        address = str(item.get("address") or "").strip()
        marker = str(item.get("marker") or "").strip()
        tz = str(item.get("timezone") or "").strip() or "Europe/Moscow"
        if not node_name or not address or not marker:
            continue
        if marker in seen_markers or node_name.lower() in seen_names:
            continue
        seen_markers.add(marker)
        seen_names.add(node_name.lower())
        sources.append(
            SmgSourceConfig(
                node_name=node_name,
                address=address,
                marker=marker,
                timezone=tz,
                sort_order=idx,
            )
        )
    return tuple(sources)


async def validate_smg_group_settings(
    conn: asyncpg.Connection,
    final_settings: dict[str, str],
) -> None:
    """Cross-field validation for `smg_cdr` settings (FTP config, login collision, timezones)."""
    try:
        ftp_cfg = parse_ftp_runtime_settings(final_settings)
    except RtuCdrConfigError as exc:
        raise SettingsValidationError(str(exc)) from exc

    if ftp_cfg.login:
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext($1))",
            "core:ftp_login_uniqueness",
        )
        other_login = await conn.fetchval(
            """
            SELECT value
            FROM core.block_group_settings
            WHERE group_id = $1 AND setting_key = 'ftp_login'
            """,
            RTU_CDR_GROUP_ID,
        )
        if other_login is not None and str(other_login).strip().lower() == ftp_cfg.login.lower():
            raise SettingsValidationError(
                f"Логин FTP «{ftp_cfg.login}» уже используется в блоке «Трафик РТУ». "
                "Укажите отдельный логин для «Трафик SMG»."
            )

    raw_json = (final_settings.get(SMG_SOURCES_SETTING_KEY) or "").strip()
    if raw_json:
        try:
            items = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise SettingsValidationError("Некорректный формат списка источников SMG.") from exc
        if isinstance(items, list):
            for idx, item in enumerate(items, start=1):
                if not isinstance(item, dict):
                    continue
                tz_name = str(item.get("timezone") or "").strip()
                if tz_name:
                    try:
                        ZoneInfo(tz_name)
                    except (ZoneInfoNotFoundError, KeyError) as exc:
                        raise SettingsValidationError(
                            f"В источнике SMG #{idx} указан неизвестный часовой пояс: {tz_name!r}."
                        ) from exc

    # Validate Syslog settings (IP whitelist & DB retention days), AntiFraud RADIUS servers, and Parking SSH
    parse_syslog_runtime_settings(final_settings)
    parse_antifraud_servers(final_settings, strict=True)
    parse_parking_ssh_settings(final_settings, strict=True)


async def sync_smg_sources_table_in_tx(
    conn: asyncpg.Connection,
    sources: tuple[SmgSourceConfig, ...],
) -> bool:
    """Synchronize `block_smg_cdr.sources` with the configured sources list inside an active transaction.

    Returns True iff the stored sources list changed.
    """
    has_table = await conn.fetchval(
        "SELECT to_regclass('block_smg_cdr.sources') IS NOT NULL"
    )
    if not has_table:
        return False

    existing_rows = await conn.fetch(
        """
        SELECT source_marker, node_name, address, timezone, sort_order
        FROM block_smg_cdr.sources
        ORDER BY sort_order ASC, source_marker ASC
        """
    )
    existing_tuples = [
        (
            str(r["source_marker"]),
            str(r["node_name"]),
            str(r["address"]),
            str(r["timezone"]),
            int(r["sort_order"] or 0),
        )
        for r in existing_rows
    ]
    next_tuples = [
        (s.marker, s.node_name, s.address, s.timezone, s.sort_order)
        for s in sources
    ]
    if existing_tuples == next_tuples:
        return False

    await conn.execute("DELETE FROM block_smg_cdr.sources")
    if sources:
        await conn.executemany(
            """
            INSERT INTO block_smg_cdr.sources (
                source_marker, node_name, address, timezone, sort_order, updated_at
            )
            VALUES ($1, $2, $3, $4, $5, NOW())
            """,
            next_tuples,
        )
    return True


async def backfill_empty_files_by_ip_in_tx(conn: asyncpg.Connection) -> int:
    """Attribute unassigned `empty` SMG CDR files to their gateway when `remote_ip` uniquely matches `sources.address`."""
    has_files = await conn.fetchval(
        "SELECT to_regclass('block_smg_cdr.ingested_files') IS NOT NULL"
    )
    has_sources = await conn.fetchval(
        "SELECT to_regclass('block_smg_cdr.sources') IS NOT NULL"
    )
    if not has_files or not has_sources:
        return 0

    status_tag: str = await conn.execute(
        """
        WITH unique_addr_sources AS (
            SELECT
                lower(btrim(regexp_replace(address, '^::ffff:', ''))) AS norm_addr,
                (array_agg(source_marker))[1] AS source_marker,
                (array_agg(node_name))[1] AS node_name,
                (array_agg(address))[1] AS address,
                (array_agg(timezone))[1] AS timezone
            FROM block_smg_cdr.sources
            WHERE btrim(address) <> ''
            GROUP BY 1
            HAVING COUNT(*) = 1
        )
        UPDATE block_smg_cdr.ingested_files f
        SET source_marker = s.source_marker,
            source_node_name = s.node_name,
            source_address = s.address,
            source_timezone = s.timezone
        FROM unique_addr_sources s
        WHERE f.status = 'empty'
          AND f.source_marker IS NULL
          AND f.remote_ip IS NOT NULL
          AND lower(btrim(regexp_replace(f.remote_ip, '^::ffff:', ''))) = s.norm_addr
        """
    )
    try:
        return int(status_tag.split()[-1])
    except (IndexError, ValueError):
        return 0


async def _enqueue_worker_command_in_tx(
    conn: asyncpg.Connection,
    block_id: str,
    action_id: str,
) -> int | None:
    """Enqueue a deduplicated pending worker command inside an active transaction."""
    has_cmds = await conn.fetchval(
        "SELECT to_regclass('core.sync_commands') IS NOT NULL"
    )
    if not has_cmds:
        return None
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext($1))",
        f"sync_cmd:{block_id}:{action_id}",
    )
    existing_cmd = await conn.fetchval(
        """
        SELECT id
        FROM core.sync_commands
        WHERE block_id = $1 AND action_id = $2 AND status = 'pending'
        LIMIT 1
        """,
        block_id,
        action_id,
    )
    if existing_cmd is not None:
        return None
    cmd_id = await conn.fetchval(
        """
        INSERT INTO core.sync_commands (block_id, action_id, payload, status)
        VALUES ($1, $2, '{}'::jsonb, 'pending')
        RETURNING id
        """,
        block_id,
        action_id,
    )
    await conn.execute(
        "SELECT pg_notify($1, $2)",
        WORKER_COMMAND_CHANNEL,
        json.dumps({"id": cmd_id, "block_id": block_id, "action_id": action_id}),
    )
    return int(cmd_id)


async def sync_smg_sources_after_save(
    conn: asyncpg.Connection,
    final_settings: dict[str, str],
) -> None:
    """Sync SMG sources & AntiFraud servers, enqueue background refresh when needed, and broadcast SSE."""
    sources = parse_smg_sources(final_settings)
    sources_changed = await sync_smg_sources_table_in_tx(conn, sources)

    # Sync configurable AntiFraud RADIUS server directory; recompute `cdr_details` delay columns
    # asynchronously in the worker so saving settings never blocks the HTTP request or locks CDR rows.
    af_servers = parse_antifraud_servers(final_settings)
    _af_any_changed, af_roles_changed = await sync_antifraud_servers_table_in_tx(conn, af_servers)
    if af_roles_changed:
        await _enqueue_worker_command_in_tx(conn, SMG_CDR_DETAILS_BLOCK_ID, "refresh_antifraud")

    if sources_changed:
        await refresh_smg_parking_nodes_in_tx(conn)
        backfilled = await backfill_empty_files_by_ip_in_tx(conn)
        if backfilled > 0:
            has_stats = await conn.fetchval(
                "SELECT to_regclass('block_smg_cdr.monthly_node_stats') IS NOT NULL"
            )
            if has_stats:
                await rebuild_monthly_node_stats(conn, view_key=VIEW_KEY_FILES)

    has_files = await conn.fetchval(
        "SELECT to_regclass('block_smg_cdr.ingested_files') IS NOT NULL"
    )
    if has_files and sources:
        has_unknown = await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM block_smg_cdr.ingested_files WHERE status = 'unknown_source')"
        )
        if has_unknown:
            await _enqueue_worker_command_in_tx(conn, SMG_CDR_RAW_BLOCK_ID, "sync_now")

    # Broadcast SSE refresh so open "Детализация" and "Сырые данные" tabs immediately update their "Узел связи" dropdown.
    has_state = await conn.fetchval(
        "SELECT to_regclass('core.block_state') IS NOT NULL"
    )
    if has_state:
        now = datetime.now(timezone.utc)
        for target_block_id in (
            SMG_CDR_DETAILS_BLOCK_ID,
            SMG_CDR_RAW_BLOCK_ID,
            SMG_PARKING_BLOCK_ID,
            SMG_SYSLOG_BLOCK_ID,
        ):
            state_row = await conn.fetchrow(
                """
                INSERT INTO core.block_state (
                    block_id, data_version, sync_status, last_synced_at, last_error, updated_at
                )
                VALUES ($1, 1, 'ok', $2, NULL, $2)
                ON CONFLICT (block_id) DO UPDATE SET
                    data_version = core.block_state.data_version + 1,
                    updated_at = $2
                RETURNING data_version, sync_status, last_error
                """,
                target_block_id,
                now,
            )
            await conn.execute(
                "SELECT pg_notify($1, $2)",
                BLOCK_UPDATED_CHANNEL,
                json.dumps(
                    {
                        "block_id": target_block_id,
                        "version": int(state_row["data_version"] or 1) if state_row is not None else 1,
                        "sync_status": str(state_row["sync_status"]) if state_row is not None else "ok",
                        "last_error": _truncate_notify_error(state_row["last_error"]) if state_row is not None else None,
                        "ts": now.isoformat(),
                    }
                ),
            )


async def check_smg_cdr_ftp_connection(
    effective_settings: dict[str, str],
    *,
    host: str | None = None,
    port: int | None = None,
) -> ConnectionTestResult:
    """Validate SMG FTP receiver settings and perform a live passive-mode self-check."""
    try:
        cfg = parse_ftp_runtime_settings(effective_settings)
    except RtuCdrConfigError as exc:
        return ConnectionTestResult(ok=False, message=str(exc))

    if not cfg.enabled:
        return ConnectionTestResult(
            ok=False,
            message="Приём файлов по FTP выключен. Включите «Включить приём файлов по FTP» и сохраните настройки.",
        )

    missing: list[str] = []
    if not cfg.login:
        missing.append("Логин FTP")
    if not cfg.password:
        missing.append("Пароль FTP")
    if missing:
        return ConnectionTestResult(
            ok=False,
            message=f"Не заполнены обязательные поля: {', '.join(missing)}.",
        )

    target_host = host or settings.oss_ftp_internal_host
    target_port = port if port is not None else settings.oss_ftp_port
    res = await asyncio.to_thread(
        _run_ftp_selfcheck_sync,
        host=target_host,
        port=target_port,
        login=cfg.login,
        password=cfg.password,
        upload_dir=cfg.upload_dir,
    )
    if res.ok:
        pasv_ip = res.details.get("pasv_ip")
        pasv_port = res.details.get("pasv_port")
        pwd = res.details.get("pwd", "/")
        pasv_note = f", PASV {pasv_ip}:{pasv_port}" if pasv_ip and pasv_port else ", PASV OK"
        return ConnectionTestResult(
            ok=True,
            message=(
                f"FTP-сервер активен (порт {target_port}{pasv_note}, каталог {pwd}). "
                "Готов к приёму CDR-файлов от шлюзов SMG-1016M в пассивном режиме."
            ),
            details=res.details,
        )
    return res
