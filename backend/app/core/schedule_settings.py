from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.block_contract import BlockDefinition, SettingFieldSpec

TIME_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

SCHEDULE_MODE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("interval_minutes", "По интервалу (минуты)"),
    ("interval", "По интервалу (часы)"),
    ("daily", "Ежедневно по времени"),
)

TIMEZONE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Europe/Moscow", "Москва (UTC+3)"),
    ("Europe/Kaliningrad", "Калининград (UTC+2)"),
    ("Europe/Samara", "Самара (UTC+4)"),
    ("Asia/Yekaterinburg", "Екатеринбург (UTC+5)"),
    ("Asia/Omsk", "Омск (UTC+6)"),
    ("Asia/Novosibirsk", "Новосибирск (UTC+7)"),
    ("Asia/Irkutsk", "Иркутск (UTC+8)"),
    ("Asia/Yakutsk", "Якутск (UTC+9)"),
    ("Asia/Vladivostok", "Владивосток (UTC+10)"),
    ("UTC", "UTC (UTC+0)"),
)

DEFAULT_TIMEZONE = "Europe/Moscow"
DEFAULT_DAILY_TIME = "03:00"
MIN_INTERVAL_MINUTES = 1.0  # 60 seconds
MAX_INTERVAL_MINUTES = 43_200.0  # 720 hours (30 days)
MIN_INTERVAL_HOURS = 0.25
MAX_INTERVAL_HOURS = 720.0


def schedule_keys_for_block(block_id: str) -> dict[str, str]:
    prefix = f"sched_{block_id}"
    return {
        "enabled": f"{prefix}_enabled",
        "mode": f"{prefix}_mode",
        "interval_minutes": f"{prefix}_interval_minutes",
        "interval_hours": f"{prefix}_interval_hours",
        "daily_time": f"{prefix}_daily_time",
        "timezone": f"{prefix}_timezone",
        "run_on_start": f"{prefix}_run_on_start",
    }


def _default_schedule_mode(block: BlockDefinition) -> str:
    spec = block.collector
    if (
        spec is not None
        and spec.interval_seconds is not None
        and math.isfinite(spec.interval_seconds)
        and 0 < spec.interval_seconds < 3600.0
    ):
        return "interval_minutes"
    return "interval"


def _default_interval_minutes(block: BlockDefinition) -> float:
    spec = block.collector
    if (
        spec is None
        or spec.interval_seconds is None
        or not math.isfinite(spec.interval_seconds)
        or spec.interval_seconds <= 0
    ):
        return 60.0
    minutes = round(spec.interval_seconds / 60.0, 2)
    minutes = max(MIN_INTERVAL_MINUTES, min(MAX_INTERVAL_MINUTES, minutes))
    if minutes.is_integer():
        return float(int(minutes))
    return minutes


def _default_interval_hours(block: BlockDefinition) -> float:
    spec = block.collector
    if (
        spec is None
        or spec.interval_seconds is None
        or not math.isfinite(spec.interval_seconds)
        or spec.interval_seconds <= 0
    ):
        return 24.0
    hours = round(spec.interval_seconds / 3600.0, 2)
    hours = max(MIN_INTERVAL_HOURS, min(MAX_INTERVAL_HOURS, hours))
    if hours.is_integer():
        return float(int(hours))
    return hours


def build_collector_schedule_fields(block: BlockDefinition) -> tuple[SettingFieldSpec, ...]:
    """Generate declarative auto-download schedule fields for a section with a collector."""
    spec = block.collector
    if spec is None or spec.is_on_demand_only:
        return ()

    keys = schedule_keys_for_block(block.id)
    default_mode = _default_schedule_mode(block)
    default_minutes = _default_interval_minutes(block)
    default_minutes_display: int | float = (
        int(default_minutes) if default_minutes.is_integer() else default_minutes
    )
    default_hours = _default_interval_hours(block)
    default_hours_display: int | float = int(default_hours) if default_hours.is_integer() else default_hours
    default_enabled = bool(
        spec.interval_seconds is not None
        and math.isfinite(spec.interval_seconds)
        and spec.interval_seconds > 0
    )
    section_title = f"Автозагрузка — {block.title}"
    section_desc = "Расписание автоматического обновления данных этого раздела в фоне."

    return (
        SettingFieldSpec(
            key=keys["enabled"],
            label="Автозагрузка по расписанию включена",
            type="boolean",
            default=default_enabled,
            section=section_title,
            section_description=section_desc,
            layout="checkbox_inline",
        ),
        SettingFieldSpec(
            key=keys["run_on_start"],
            label="Загружать при старте, если данных нет",
            type="boolean",
            default=spec.run_on_start,
            section=section_title,
            section_description=section_desc,
            layout="checkbox_inline",
        ),
        SettingFieldSpec(
            key=keys["mode"],
            label="Режим расписания",
            type="select",
            default=default_mode,
            options=SCHEDULE_MODE_OPTIONS,
            section=section_title,
            section_description=section_desc,
            visible_when=(keys["enabled"], "true"),
            layout="grid_cell",
        ),
        SettingFieldSpec(
            key=keys["interval_minutes"],
            label="Интервал (минут)",
            type="number",
            default=default_minutes_display,
            placeholder="1",
            min_value=MIN_INTERVAL_MINUTES,
            max_value=MAX_INTERVAL_MINUTES,
            step=1,
            section=section_title,
            section_description=section_desc,
            visible_when=(keys["mode"], "interval_minutes"),
            layout="grid_cell",
        ),
        SettingFieldSpec(
            key=keys["interval_hours"],
            label="Интервал (часов)",
            type="number",
            default=default_hours_display,
            placeholder="24",
            min_value=MIN_INTERVAL_HOURS,
            max_value=MAX_INTERVAL_HOURS,
            step=0.25,
            section=section_title,
            section_description=section_desc,
            visible_when=(keys["mode"], "interval"),
            layout="grid_cell",
        ),
        SettingFieldSpec(
            key=keys["daily_time"],
            label="Время запуска (ЧЧ:ММ)",
            type="time",
            default=DEFAULT_DAILY_TIME,
            placeholder="03:00",
            section=section_title,
            section_description=section_desc,
            visible_when=(keys["mode"], "daily"),
            layout="grid_cell",
        ),
        SettingFieldSpec(
            key=keys["timezone"],
            label="Часовой пояс",
            type="select",
            default=DEFAULT_TIMEZONE,
            options=TIMEZONE_OPTIONS,
            section=section_title,
            section_description=section_desc,
            visible_when=(keys["mode"], "daily"),
            layout="grid_cell",
        ),
    )


@dataclass(frozen=True, slots=True)
class ResolvedBlockSchedule:
    block_id: str
    block_title: str
    enabled: bool
    mode: str  # "interval_minutes" | "interval" | "daily"
    interval_hours: float
    interval_minutes: float
    daily_time: str
    timezone_name: str
    run_on_start: bool
    align_to_minute: bool = False

    @property
    def interval_seconds(self) -> float:
        if self.mode == "interval_minutes":
            return self.interval_minutes * 60.0
        return self.interval_hours * 3600.0


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def resolve_block_schedule(
    block: BlockDefinition,
    raw_settings: dict[str, str],
) -> ResolvedBlockSchedule:
    """Resolve effective runtime schedule from core.block_group_settings + CollectorSpec defaults."""
    spec = block.collector
    keys = schedule_keys_for_block(block.id)

    default_enabled = bool(
        spec is not None
        and spec.interval_seconds is not None
        and math.isfinite(spec.interval_seconds)
        and spec.interval_seconds > 0
    )
    default_mode = _default_schedule_mode(block)
    default_minutes = _default_interval_minutes(block)
    default_hours = _default_interval_hours(block)
    default_run_on_start = bool(spec.run_on_start) if spec is not None else False

    enabled = _parse_bool(raw_settings.get(keys["enabled"]), default_enabled)
    run_on_start = _parse_bool(raw_settings.get(keys["run_on_start"]), default_run_on_start)

    mode_raw = (raw_settings.get(keys["mode"]) or default_mode).strip().lower()
    mode = mode_raw if mode_raw in ("interval_minutes", "interval", "daily") else default_mode

    minutes_raw = (raw_settings.get(keys["interval_minutes"]) or "").strip()
    try:
        interval_minutes = float(minutes_raw) if minutes_raw else default_minutes
        if (
            not math.isfinite(interval_minutes)
            or interval_minutes < MIN_INTERVAL_MINUTES
            or interval_minutes > MAX_INTERVAL_MINUTES
        ):
            interval_minutes = default_minutes
    except ValueError:
        interval_minutes = default_minutes

    hours_raw = (raw_settings.get(keys["interval_hours"]) or "").strip()
    try:
        interval_hours = float(hours_raw) if hours_raw else default_hours
        if (
            not math.isfinite(interval_hours)
            or interval_hours < MIN_INTERVAL_HOURS
            or interval_hours > MAX_INTERVAL_HOURS
        ):
            interval_hours = default_hours
    except ValueError:
        interval_hours = default_hours

    time_raw = (raw_settings.get(keys["daily_time"]) or DEFAULT_DAILY_TIME).strip()
    daily_time = time_raw if TIME_HHMM_RE.match(time_raw) else DEFAULT_DAILY_TIME

    tz_raw = (raw_settings.get(keys["timezone"]) or DEFAULT_TIMEZONE).strip()
    try:
        ZoneInfo(tz_raw)
        timezone_name = tz_raw
    except ZoneInfoNotFoundError:
        timezone_name = DEFAULT_TIMEZONE

    return ResolvedBlockSchedule(
        block_id=block.id,
        block_title=block.title,
        enabled=enabled,
        mode=mode,
        interval_hours=interval_hours,
        interval_minutes=interval_minutes,
        daily_time=daily_time,
        timezone_name=timezone_name,
        run_on_start=run_on_start,
        align_to_minute=bool(spec.align_to_minute) if spec is not None else False,
    )


def _floor_to_minute(dt: datetime) -> datetime:
    return dt.replace(second=0, microsecond=0)


def _ceil_to_minute(dt: datetime) -> datetime:
    floored = dt.replace(second=0, microsecond=0)
    if dt == floored:
        return floored
    return floored + timedelta(minutes=1)


def compute_next_run_at(
    schedule: ResolvedBlockSchedule,
    now_utc: datetime | None = None,
    last_synced_at_utc: datetime | None = None,
) -> datetime | None:
    """Compute the next UTC datetime when the collector should auto-run, or None if disabled."""
    if not schedule.enabled:
        return None

    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)

    if schedule.mode == "daily":
        match = TIME_HHMM_RE.match(schedule.daily_time)
        hour = int(match.group(1)) if match else 3
        minute = int(match.group(2)) if match else 0
        tz = ZoneInfo(schedule.timezone_name)
        now_local = now.astimezone(tz)
        candidate_local = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate_local <= now_local:
            candidate_local = candidate_local + timedelta(days=1)
        return candidate_local.astimezone(timezone.utc)

    # Interval mode (minutes or hours)
    if schedule.mode == "interval_minutes":
        delta = timedelta(minutes=schedule.interval_minutes)
    else:
        delta = timedelta(hours=schedule.interval_hours)

    if schedule.align_to_minute:
        if last_synced_at_utc is not None:
            ref = (
                last_synced_at_utc.astimezone(timezone.utc)
                if last_synced_at_utc.tzinfo
                else last_synced_at_utc.replace(tzinfo=timezone.utc)
            )
            candidate = _floor_to_minute(_floor_to_minute(ref) + delta)
        else:
            candidate = _floor_to_minute(_floor_to_minute(now) + delta)

        if candidate > now:
            return candidate
        return _ceil_to_minute(now)

    if last_synced_at_utc is not None:
        ref = (
            last_synced_at_utc.astimezone(timezone.utc)
            if last_synced_at_utc.tzinfo
            else last_synced_at_utc.replace(tzinfo=timezone.utc)
        )
        candidate = ref + delta
        return candidate if candidate > now else now

    return now + delta
