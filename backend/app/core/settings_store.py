from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from typing import Any, Sequence
from urllib.parse import urlsplit

import asyncpg

from app.core.block_contract import BlockDefinition, GroupSettingsSpec, SettingFieldSpec
from app.core.query_engine import _serialize_value
from app.core.schedule_settings import TIME_HHMM_RE, compute_next_run_at, resolve_block_schedule
from app.core.secrets_crypto import decrypt_secret, encrypt_secret
from app.db import WORKER_COMMAND_CHANNEL


class SettingsValidationError(ValueError):
    """Raised when a client submits unknown or invalid setting keys."""


def _url_origin_tuple(raw_url: str) -> tuple[str, str, int] | None:
    cleaned = raw_url.strip()
    if not cleaned:
        return None
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return (scheme, parsed.hostname.lower().rstrip("."), port)


def _field_section(field: Any) -> str:
    return (field.section or "").strip() or "Основные настройки"


def _parse_items_list_public(raw_val: str, field: SettingFieldSpec) -> list[dict[str, str]]:
    """Deserialize a stored JSON array setting into a clean list of string-keyed row dicts."""
    if not raw_val or not raw_val.strip():
        return []
    try:
        parsed = json.loads(raw_val)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    out: list[dict[str, str]] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        row: dict[str, str] = {}
        for col in field.list_columns:
            val = item.get(col.key)
            if val is None:
                row[col.key] = str(col.default) if col.default is not None else ""
            else:
                row[col.key] = str(val)
        out.append(row)
    return out


def _validate_and_serialize_items_list(raw_val: Any, field: SettingFieldSpec) -> str:
    """Validate an `items_list` setting payload against `field.list_columns` and return compact JSON."""
    if raw_val is None or raw_val == "":
        items: list[Any] = []
    elif isinstance(raw_val, str):
        try:
            decoded = json.loads(raw_val)
        except json.JSONDecodeError as exc:
            raise SettingsValidationError(
                f"Некорректный JSON для списка «{field.label}»."
            ) from exc
        if not isinstance(decoded, list):
            raise SettingsValidationError(
                f"Параметр «{field.label}» должен быть списком."
            )
        items = decoded
    elif isinstance(raw_val, list):
        items = raw_val
    else:
        raise SettingsValidationError(f"Параметр «{field.label}» должен быть списком.")

    normalized_rows: list[dict[str, str]] = []
    seen_unique: dict[str, set[str]] = {
        col.key: set() for col in field.list_columns if col.unique
    }

    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise SettingsValidationError(
                f"В списке «{field.label}» строка #{idx} имеет некорректный формат."
            )
        row: dict[str, str] = {}
        for col in field.list_columns:
            raw_cell = item.get(col.key)
            cell_str = "" if raw_cell is None else str(raw_cell).strip()
            if not cell_str and col.default is not None and not col.required:
                cell_str = str(col.default)
            if col.required and not cell_str:
                raise SettingsValidationError(
                    f"В списке «{field.label}» (строка #{idx}) не заполнено обязательное поле «{col.label}»."
                )
            if cell_str and col.type == "select" and col.options:
                allowed = {opt_val for opt_val, _lbl in col.options}
                if cell_str not in allowed:
                    raise SettingsValidationError(
                        f"В списке «{field.label}» (строка #{idx}) недопустимое значение "
                        f"{cell_str!r} для поля «{col.label}»."
                    )
            if cell_str and col.unique:
                cmp_key = cell_str.lower() if col.unique_case_insensitive else cell_str
                if cmp_key in seen_unique[col.key]:
                    raise SettingsValidationError(
                        f"В списке «{field.label}» дублируется значение «{cell_str}» "
                        f"в поле «{col.label}»."
                    )
                seen_unique[col.key].add(cmp_key)
            row[col.key] = cell_str
        normalized_rows.append(row)

    return json.dumps(normalized_rows, ensure_ascii=False, separators=(",", ":"))


async def ensure_settings_table(pool: asyncpg.Pool) -> None:
    """Idempotently ensure core.block_group_settings exists even on already-initialized DBs."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(742911, hashtext('core:settings_table'))"
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS core.block_group_settings (
                    group_id TEXT NOT NULL,
                    setting_key TEXT NOT NULL,
                    value TEXT NOT NULL DEFAULT '',
                    is_secret BOOLEAN NOT NULL DEFAULT FALSE,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (group_id, setting_key)
                )
                """
            )


async def get_group_settings_raw(
    pool: asyncpg.Pool,
    group_id: str,
) -> dict[str, str]:
    """Return decrypted key->value settings for internal use by block collectors/workers."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT setting_key, value, is_secret
            FROM core.block_group_settings
            WHERE group_id = $1
            """,
            group_id,
        )
    out: dict[str, str] = {}
    for row in rows:
        raw_val = str(row["value"])
        if row["is_secret"]:
            out[row["setting_key"]] = decrypt_secret(raw_val)
        else:
            out[row["setting_key"]] = raw_val
    return out


async def get_group_settings_public(
    pool: asyncpg.Pool,
    spec: GroupSettingsSpec,
    group_blocks: Sequence[BlockDefinition] | None = None,
) -> dict[str, Any]:
    """Return group settings metadata + current values with secret fields safely redacted."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT setting_key, value, updated_at
            FROM core.block_group_settings
            WHERE group_id = $1
            """,
            spec.group_id,
        )
        collector_blocks = [
            b
            for b in (group_blocks or ())
            if b.collector is not None and not b.collector.is_on_demand_only
        ]
        state_by_block: dict[str, Any] = {}
        if collector_blocks:
            state_rows = await conn.fetch(
                """
                SELECT block_id, last_synced_at, sync_status
                FROM core.block_state
                WHERE block_id = ANY($1::text[])
                """,
                [b.id for b in collector_blocks],
            )
            state_by_block = {r["block_id"]: r for r in state_rows}

    stored = {row["setting_key"]: row for row in rows}
    raw_map = {row["setting_key"]: row["value"] for row in rows}

    fields_out: list[dict[str, Any]] = []
    for field in spec.fields:
        rec = stored.get(field.key)
        raw_val = rec["value"] if rec is not None else ""
        has_value = bool(raw_val)
        updated_at = _serialize_value(rec["updated_at"]) if rec is not None else None

        if field.is_secret:
            public_val: Any = ""
        elif field.type == "items_list":
            public_val = _parse_items_list_public(raw_val, field) if rec is not None else []
        elif rec is not None:
            if field.type == "boolean":
                public_val = raw_val.strip().lower() in ("1", "true", "yes", "on")
            else:
                public_val = raw_val
        else:
            public_val = "" if field.default is None else field.default

        fields_out.append(
            {
                **field.to_meta(),
                "value": public_val,
                "has_value": has_value,
                "updated_at": updated_at,
            }
        )

    schedules_out: list[dict[str, Any]] = []
    now_utc = datetime.now(timezone.utc)
    for block in collector_blocks:
        sched = resolve_block_schedule(block, raw_map)
        st = state_by_block.get(block.id)
        last_synced = st["last_synced_at"] if st is not None else None
        next_run = compute_next_run_at(sched, now_utc=now_utc, last_synced_at_utc=last_synced)
        schedules_out.append(
            {
                "block_id": block.id,
                "block_title": block.title,
                "section": f"Автозагрузка — {block.title}",
                "enabled": sched.enabled,
                "mode": sched.mode,
                "interval_hours": sched.interval_hours,
                "interval_minutes": sched.interval_minutes,
                "interval_seconds": sched.interval_seconds,
                "daily_time": sched.daily_time,
                "timezone": sched.timezone_name,
                "run_on_start": sched.run_on_start,
                "last_synced_at": _serialize_value(last_synced),
                "next_run_at": _serialize_value(next_run),
            }
        )

    return {
        "group_id": spec.group_id,
        "group_title": spec.group_title,
        "description": spec.description,
        "fields": fields_out,
        "schedules": schedules_out,
        "connection_tests": [ct.to_meta() for ct in spec.connection_tests],
    }


def _validate_and_normalize_field_value(field: SettingFieldSpec, raw_val: Any) -> str:
    """Normalize and type-validate a single setting value for both save and test-connection."""
    if raw_val is None:
        str_val = ""
    elif field.type == "items_list":
        return _validate_and_serialize_items_list(raw_val, field)
    elif field.type == "boolean":
        if isinstance(raw_val, str):
            return "true" if raw_val.strip().lower() in ("1", "true", "yes", "on") else "false"
        return "true" if bool(raw_val) else "false"
    else:
        str_val = str(raw_val)
        if field.type != "password":
            str_val = str_val.strip()

    if str_val == "":
        return ""

    if field.type == "select" and field.options:
        allowed = {opt_val for opt_val, _lbl in field.options}
        if str_val not in allowed:
            raise SettingsValidationError(
                f"Недопустимое значение {str_val!r} для параметра «{field.label}»"
            )
    elif field.type == "time":
        if not TIME_HHMM_RE.match(str_val):
            raise SettingsValidationError(
                f"Некорректное время {str_val!r} для «{field.label}» (ожидается ЧЧ:ММ, например 03:00)"
            )
    elif field.type == "url":
        parsed = urlsplit(str_val)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            raise SettingsValidationError(
                f"Некорректный URL {str_val!r} для «{field.label}» (ожидается http:// или https://)"
            )
        try:
            _ = parsed.port
        except ValueError as exc:
            raise SettingsValidationError(
                f"Некорректный порт в URL {str_val!r} для «{field.label}»"
            ) from exc
    elif field.type == "number":
        try:
            num_val = float(str_val)
        except ValueError as exc:
            raise SettingsValidationError(
                f"Некорректное число {str_val!r} для параметра «{field.label}»"
            ) from exc
        if not math.isfinite(num_val):
            raise SettingsValidationError(
                f"Некорректное число {str_val!r} для параметра «{field.label}»"
            )
        if field.min_value is not None and num_val < field.min_value:
            raise SettingsValidationError(
                f"Значение «{field.label}» должно быть не меньше {field.min_value:g}"
            )
        if field.max_value is not None and num_val > field.max_value:
            raise SettingsValidationError(
                f"Значение «{field.label}» должно быть не больше {field.max_value:g}"
            )
        str_val = str(int(num_val)) if num_val.is_integer() else f"{num_val:g}"

    return str_val


async def resolve_effective_settings(
    pool: asyncpg.Pool,
    spec: GroupSettingsSpec,
    values: dict[str, Any] | None = None,
    clear_keys: list[str] | None = None,
) -> dict[str, str]:
    """Merge stored settings with unsaved form draft values IN MEMORY ONLY (never writes to DB).

    Used by read-only connection checks so users can verify both already-saved credentials
    (including redacted secrets) and freshly typed credentials before saving.
    """
    field_map = spec.field_map()
    submitted = values or {}
    clear_set = set(clear_keys or [])

    for key in set(submitted.keys()) | clear_set:
        if key not in field_map:
            raise SettingsValidationError(
                f"Unknown setting key {key!r} for block group {spec.group_id!r}"
            )

    stored = await get_group_settings_raw(pool, spec.group_id)

    # Security (C-2): if a URL setting's scheme/host/port (or an endpoint target field such as SSH host/port)
    # changes relative to DB, never reuse stored secrets from the same section
    # (prevents credential exfiltration via test-connection).
    changed_url_sections: set[str] = set()
    for key, field in field_map.items():
        if field.type != "url" and not field.affects_section_secrets:
            continue
        stored_val = (stored.get(key) or "").strip()
        if not stored_val:
            continue
        if key in clear_set:
            changed_url_sections.add(_field_section(field))
            continue
        if key in submitted:
            raw_new = submitted[key]
            new_val = "" if raw_new is None else str(raw_new).strip()
            if field.type == "url":
                if _url_origin_tuple(stored_val) != _url_origin_tuple(new_val):
                    changed_url_sections.add(_field_section(field))
            elif stored_val.lower() != new_val.lower():
                changed_url_sections.add(_field_section(field))

    effective: dict[str, str] = {}

    for key, field in field_map.items():
        if field.is_secret and _field_section(field) in changed_url_sections:
            effective[key] = ""
        elif key in stored:
            effective[key] = stored[key]
        elif field.default is not None:
            if field.type == "boolean":
                effective[key] = "true" if bool(field.default) else "false"
            else:
                effective[key] = str(field.default)
        else:
            effective[key] = ""

    for key in clear_set:
        effective[key] = ""

    for key, raw_val in submitted.items():
        if key in clear_set:
            continue
        field = field_map[key]
        str_val = _validate_and_normalize_field_value(field, raw_val)

        # Blank secret input preserves the stored secret unless explicitly marked for clearing.
        if field.is_secret and str_val == "":
            continue

        effective[key] = str_val

    return effective


async def save_group_settings(
    pool: asyncpg.Pool,
    spec: GroupSettingsSpec,
    values: dict[str, Any],
    clear_keys: list[str] | None = None,
    group_blocks: Sequence[BlockDefinition] | None = None,
) -> dict[str, Any]:
    """Validate and atomically persist settings for a data block group."""
    field_map = spec.field_map()
    clear_set = set(clear_keys or [])

    for key in set(values.keys()) | clear_set:
        if key not in field_map:
            raise SettingsValidationError(
                f"Unknown setting key {key!r} for block group {spec.group_id!r}"
            )

    async with pool.acquire() as conn:
        async with conn.transaction():
            existing_rows = await conn.fetch(
                """
                SELECT setting_key, value, is_secret
                FROM core.block_group_settings
                WHERE group_id = $1
                ORDER BY setting_key
                FOR UPDATE
                """,
                spec.group_id,
            )
            existing_by_key = {row["setting_key"]: row for row in existing_rows}

            # Security (C-2): changing a URL field's scheme/host/port (or endpoint target such as SSH host/port)
            # requires explicitly re-entering or clearing any stored secret in the same section.
            changed_url_sections: set[str] = set()
            for key, field in field_map.items():
                if field.type != "url" and not field.affects_section_secrets:
                    continue
                prev_row = existing_by_key.get(key)
                prev_val = str(prev_row["value"]).strip() if prev_row is not None else ""
                if not prev_val:
                    continue
                if key in clear_set:
                    changed_url_sections.add(_field_section(field))
                    continue
                if key in values:
                    raw_new = values[key]
                    new_val = "" if raw_new is None else str(raw_new).strip()
                    if field.type == "url":
                        if _url_origin_tuple(prev_val) != _url_origin_tuple(new_val):
                            changed_url_sections.add(_field_section(field))
                    elif prev_val.lower() != new_val.lower():
                        changed_url_sections.add(_field_section(field))

            if changed_url_sections:
                for skey, sfield in field_map.items():
                    if not sfield.is_secret or _field_section(sfield) not in changed_url_sections:
                        continue
                    prev_secret = existing_by_key.get(skey)
                    if prev_secret is None or not str(prev_secret["value"]):
                        continue
                    if skey in clear_set:
                        continue
                    submitted_secret = values.get(skey)
                    if submitted_secret is None or str(submitted_secret) == "":
                        raise SettingsValidationError(
                            f"При изменении адреса сервера в секции «{_field_section(sfield)}» "
                            f"необходимо заново указать «{sfield.label}» или очистить его."
                        )

            for key in clear_set:
                await conn.execute(
                    """
                    DELETE FROM core.block_group_settings
                    WHERE group_id = $1 AND setting_key = $2
                    """,
                    spec.group_id,
                    key,
                )

            for key, raw_val in values.items():
                if key in clear_set:
                    continue
                field = field_map[key]
                str_val = _validate_and_normalize_field_value(field, raw_val)

                # Preserve existing secret when user submits blank password field without clearing
                if field.is_secret and str_val == "":
                    continue

                if not field.is_secret and str_val == "" and field.type not in ("boolean", "items_list"):
                    await conn.execute(
                        """
                        DELETE FROM core.block_group_settings
                        WHERE group_id = $1 AND setting_key = $2
                        """,
                        spec.group_id,
                        key,
                    )
                    continue

                stored_val = encrypt_secret(str_val) if field.is_secret else str_val

                await conn.execute(
                    """
                    INSERT INTO core.block_group_settings (group_id, setting_key, value, is_secret, updated_at)
                    VALUES ($1, $2, $3, $4, NOW())
                    ON CONFLICT (group_id, setting_key) DO UPDATE
                    SET value = EXCLUDED.value,
                        is_secret = EXCLUDED.is_secret,
                        updated_at = NOW()
                    """,
                    spec.group_id,
                    key,
                    stored_val,
                    field.is_secret,
                )

            if spec.custom_validator is not None or spec.after_save_hook is not None:
                final_rows = await conn.fetch(
                    """
                    SELECT setting_key, value, is_secret
                    FROM core.block_group_settings
                    WHERE group_id = $1
                    """,
                    spec.group_id,
                )
                final_settings: dict[str, str] = {}
                for frow in final_rows:
                    fval = str(frow["value"])
                    if frow["is_secret"]:
                        final_settings[frow["setting_key"]] = decrypt_secret(fval)
                    else:
                        final_settings[frow["setting_key"]] = fval
                if spec.custom_validator is not None:
                    await spec.custom_validator(conn, final_settings)
                if spec.after_save_hook is not None:
                    await spec.after_save_hook(conn, final_settings)

            await conn.execute(
                "SELECT pg_notify($1, $2)",
                WORKER_COMMAND_CHANNEL,
                json.dumps({"event": "settings_updated", "group_id": spec.group_id}),
            )

    if spec.group_id == "rtu_cdr":
        from blocks.rtu_cdr.calltrace_service import invalidate_voipmonitor_url_cache

        invalidate_voipmonitor_url_cache(pool)

    return await get_group_settings_public(pool, spec, group_blocks=group_blocks)
