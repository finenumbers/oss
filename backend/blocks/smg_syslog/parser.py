from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from blocks.smg_syslog.config import AntiFraudServerConfig, normalize_radius_server_ip

STREAM_TRACES = "Трассировки"
STREAM_CONFIG = "Конфигурация"
STREAM_ACCESS = "Доступ"
STREAM_OTHER = "Прочее"

_SEVERITY_LABELS: tuple[str, ...] = (
    "EMERG",
    "ALERT",
    "CRIT",
    "ERR",
    "WARN",
    "NOTICE",
    "INFO",
    "DEBG",
)

_LEVEL_TAG_TO_SEV: dict[str, tuple[int, str]] = {
    "EMRG": (0, "EMERG"),
    "EMERG": (0, "EMERG"),
    "ALRT": (1, "ALERT"),
    "ALERT": (1, "ALERT"),
    "CRIT": (2, "CRIT"),
    "ERR": (3, "ERR"),
    "ERRO": (3, "ERR"),
    "ERROR": (3, "ERR"),
    "WARN": (4, "WARN"),
    "NOTI": (5, "NOTICE"),
    "NOTICE": (5, "NOTICE"),
    "INFO": (6, "INFO"),
    "DEBG": (7, "DEBG"),
    "DEBUG": (7, "DEBG"),
}

_MONTH_ABBR: dict[str, int] = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}

# Standard RFC 3164 PRI prefix: `<14>`
_PRI_RE = re.compile(r"^<(\d{1,3})>\s*")

# Eltex SMG-1016M trace stream:
# `<smg1016m>  17:10:53.415329  [INFO] [C001A9A] RADIUS. ...`
_SMG_TRACE_RE = re.compile(
    r"^<(?P<app>[A-Za-z0-9_.-]+)>\s+"
    r"(?P<h>\d{2}):(?P<m>\d{2}):(?P<s>\d{2})(?:\.(?P<us>\d{1,6}))?\s+"
    r"\[(?P<lvl>[A-Za-z ]{2,6})\]\s*"
    r"(?:\[(?P<ctx>C[0-9A-Fa-f]{4,10})\]\s*)?"
    r"(?P<msg>.*)$"
)

# Eltex SMG-1016M auxiliary process traces (e.g. `<pa_sip>2026-12-28 15:16:30.929 ipc.c thread_1 ...`):
_SMG_ISO_PROC_RE = re.compile(
    r"^<(?P<app>[A-Za-z0-9_.-]+)>\s*"
    r"(?P<y>\d{4})-(?P<mo>\d{2})-(?P<d>\d{2})\s+"
    r"(?P<h>\d{2}):(?P<m>\d{2}):(?P<s>\d{2})(?:\.(?P<us>\d{1,6}))?\s+"
    r"(?P<msg>.*)$"
)

_PA_ERR_MARKER_RE = re.compile(r"\s!\.")
_PA_INFO_MARKER_RE = re.compile(r"\s{2}\.")

# BSD RFC 3164 stream (authlog / userlog / OS daemons):
# `Dec 28 17:10:04 webspp[26439]: SEC: User ...`
_RFC3164_RE = re.compile(
    r"^(?P<mon>[A-Za-z]{3})\s+(?P<day>\d{1,2})\s+"
    r"(?P<h>\d{2}):(?P<m>\d{2}):(?P<s>\d{2})\s+"
    r"(?:(?P<host>[A-Za-z0-9_.:-]+)\s+)?"
    r"(?P<tag>[A-Za-z0-9_./-]+)(?:\[\d+\])?:\s*(?P<msg>.*)$"
)

# Alternate RFC 3164 without hostname (tag directly after timestamp):
_RFC3164_NOHOST_RE = re.compile(
    r"^(?P<mon>[A-Za-z]{3})\s+(?P<day>\d{1,2})\s+"
    r"(?P<h>\d{2}):(?P<m>\d{2}):(?P<s>\d{2})\s+"
    r"(?P<tag>[A-Za-z0-9_./-]+)(?:\[\d+\])?:\s*(?P<msg>.*)$"
)

# AntiFraud / RADIUS trace line patterns (observed on Eltex SMG-1016M ECSS-10 3.x)
_UNIQUE_TAG_RE = re.compile(r"Set UniqueTag:\s*'([^']*)'", re.IGNORECASE)

_RADIUS_SEND_RE = re.compile(
    r"(?:RADIUS\.\s+Send request\.\s+)?"
    r"(?:Port\s+(?P<port>\S+?)\.\s+)?"
    r"(?:(?P<kind>Access|Accounting)\s+request\s+ID\[(?P<req_id>\d+)\]\.\s+)?"
    r"(?:Group\[(?P<grp>-?\d+)\]\s+)?"
    r"Server\[(?P<srv_idx>-?\d+)\]:\s*"
    r"(?P<srv_host>(?:\[[0-9a-fA-F:]+\]|[0-9.]+|[A-Za-z0-9.-]+)):(?P<srv_port>\d+)(?::\S+)?",
    re.IGNORECASE,
)

_RADIUS_SEND_SKIP_RE = re.compile(r"\bis timed out\b|\bSkipping\s+server", re.IGNORECASE)

_RADIUS_IS_SENT_RE = re.compile(
    r"Request ID\s*\[(?P<req_id>\d+)\]\s+(?:is sent|send)\b",
    re.IGNORECASE,
)

_RADIUS_RESEND_RE = re.compile(
    r"Request ID\s*\[(?P<req_id>\d+)\].*(?:Resend request|Request timeout|Attempt\s+\d+\s+out\s+of\s+\d+)",
    re.IGNORECASE,
)

_RADIUS_EXHAUSTED_RE = re.compile(
    r"(?:Request ID\s*\[(?P<req_id>\d+)\].*)?(?:Retries are exhausted|srv-retries exhausted|retries exhausted)",
    re.IGNORECASE,
)

_RADIUS_VALID_REPLY_MS_RE = re.compile(
    r"Request ID\s*\[(?P<req_id>\d+)\]\s+got valid reply\b.*?\(in\s+(?P<ms>\d+)\s+ms\)",
    re.IGNORECASE,
)

_RADIUS_ACCS_PREP_RE = re.compile(
    r"RADIUS\.\s+(?P<kind>Accs|Acct)-Request\.\s+Port\s+(?P<port>\S+?)\.\s+"
    r"cld\s+<(?P<cld>[^>]*)>,\s*clg\s+<(?P<clg>[^>]*)>"
)

_RADIUS_BLOCK_HDR_RE = re.compile(
    r"^--\s*RADIUS\.\s+(?P<kind>Accs|Acct)-(?P<dir>Request|Reply)\s+\[(?P<req_id>\d+)\]\s*--$"
)

_RADIUS_BLOCK_END_RE = re.compile(r"^-{8,}$")

_RADIUS_ATTR_RE = re.compile(
    r"^(?P<key>[A-Za-z0-9_.-]+)\s*=\s*'(?P<val>.*)'$"
)

_RADIUS_PROC_REPLY_RE = re.compile(
    r"(?:RADIUS\.\s+Proc Reply\.\s+(?:Port\s+(?P<port>\S+?)\.\s+)?)?"
    r"Request ID\s*\[(?P<req_id>\d+)\]\s+"
    r"(?P<kind>Accs|Acct)-Reply\s+\[(?P<status>[A-Za-z0-9_-]+)\]"
    r"(?:\.\s+Time\s+\[(?P<t1>\d+)(?::(?P<t2>\d+))?\])?",
    re.IGNORECASE,
)

_RADIUS_TIMEOUT_RE = re.compile(
    r"RADIUS\..*(?:Request ID\s*\[(?P<req_id>\d+)\].*(?:timeout|timed?\s*out|no\s+reply|unavail|failed|error)"
    r"|(?:timeout|timed?\s*out|no\s+reply|unavail).*Request ID\s*\[(?P<req_id2>\d+)\])",
    re.IGNORECASE,
)

_RADIUS_RELEASE_RE = re.compile(
    r"RADIUS\.\s+Call release\.\s+(?:Port\s+(?P<port>\S+?)\.\s+)?"
    r"(?:(?:Access|Accounting)\s+request\s+ID\[(?P<req_id>\d+)\]\.\s+)?"
    r"Cause\s+'(?P<cause>[^']+)'(?:\s+RestrictOut\s+'(?P<restrict>[^']+)')?",
    re.IGNORECASE,
)

_RADIUS_RELEASE_COLON_RE = re.compile(
    r"RADIUS:\s*release call\b",
    re.IGNORECASE,
)

_RADIUS_RELEASE_LOCAL_RE = re.compile(
    r"Release local reason:\s*(?P<reason>RADIUS[^\r\n]*)",
    re.IGNORECASE,
)

_RADIUS_CAUSE_0015_RE = re.compile(r"Cause\s+'0x0015'", re.IGNORECASE)

_RADIUS_SEQ_UPDATE_RE = re.compile(
    r"Request ID\s*\[(?P<old_id>\d+)\].*Sequence number updated\s*\[\d+\]->\[(?P<new_id>\d+)\]",
    re.IGNORECASE,
)

# Recognizes the start of a new syslog message inside a UDP datagram (PRI, Eltex `<app> HH:MM:SS` / ISO, or RFC 3164)
_SYSLOG_LINE_START_RE = re.compile(
    r"^(?:<\d{1,3}>|<[A-Za-z0-9_.-]+>\s*(?:\d{2}:\d{2}:\d{2}|\d{4}-\d{2}-\d{2})|[A-Za-z]{3}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}\s+)"
)
_DATAGRAM_NEWLINE_RE = re.compile(r"\r\n|\n|\r")

_INT4_MAX = 2_147_483_647
_UNNAMED_SERVER = "сервер не назван"

AF_CATEGORY_PASSED = "Пропущен"
AF_CATEGORY_BLOCKED = "Заблокирован"
AF_CATEGORY_REJECT_IGNORED = "Отказ не применён"
AF_CATEGORY_NO_REPLY = "Нет ответа"
AF_CATEGORY_RELEASED_NO_REPLY = "Снят без ответа"
AF_CATEGORY_ERROR = "Ошибка"
AF_CATEGORY_PENDING = "Запрос"
AF_CATEGORY_NONE = "Нет"

AF_EXCHANGE_FIRST_TRY = "С первой попытки"
AF_EXCHANGE_RETRY = "Повтор"
AF_EXCHANGE_NO_ANSWER = "Нет ответа"
AF_EXCHANGE_WRONG_TYPE = "Не тип number"


def normalize_unique_tag(raw: str | None) -> str | None:
    """Normalize a 32-hex SMG UniqueTag / h323-conf-id (rejecting zero-suffix placeholder tags)."""
    if not raw:
        return None
    cleaned = re.sub(r"[^0-9a-fA-F]", "", str(raw)).lower()
    if len(cleaned) != 32:
        return None
    if cleaned[8:] == "0" * 24:
        return None
    return cleaned


def format_unique_tag_spaced(norm_tag: str | None) -> str | None:
    """Format a normalized 32-hex tag into SMG canonical `8-8-8-8` space-separated lowercase form."""
    tag = normalize_unique_tag(norm_tag)
    if not tag:
        return None
    return f"{tag[0:8]} {tag[8:16]} {tag[16:24]} {tag[24:32]}"


def _is_timeout_continue_line(text: str) -> bool:
    """A timeout release with `RestrictOut[no restrict]` or `Cause: 'timeout'` continues the call."""
    if re.search(r"release call request", text, re.IGNORECASE) and re.search(
        r"Cause:\s*'timeout'", text, re.IGNORECASE
    ):
        return True
    return bool(
        re.search(r"Cause\[timeout\]", text, re.IGNORECASE)
        and re.search(r"RestrictOut\[no restrict\]", text, re.IGNORECASE)
    )


def _is_real_radius_release_line(text: str) -> bool:
    """Return True if a line denotes an actual AntiFraud call release (excluding empty/timeout-continue)."""
    if re.search(r"server rejected", text, re.IGNORECASE):
        return False
    if _is_timeout_continue_line(text):
        return False
    return bool(
        _RADIUS_RELEASE_RE.search(text)
        or _RADIUS_RELEASE_COLON_RE.search(text)
        or _RADIUS_RELEASE_LOCAL_RE.search(text)
        or _RADIUS_CAUSE_0015_RE.search(text)
    )


def _safe_reply_ms(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        ms = int(val)
    except (TypeError, ValueError):
        return None
    if ms < 0 or ms > _INT4_MAX:
        return None
    return ms

_ACCESS_APPS: frozenset[str] = frozenset(
    {"webspp", "sshd", "dropbear", "login", "telnetd", "auth", "pam", "su", "sudo", "httpd", "nginx"}
)
_CONFIG_APPS: frozenset[str] = frozenset({"userlog", "cli", "cfglog", "config"})


def resolve_zoneinfo(tz_name: str | None) -> ZoneInfo:
    if tz_name:
        try:
            return ZoneInfo(tz_name.strip())
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            pass
    return ZoneInfo("UTC")


def floor_ten_minute_slot(local_dt: datetime) -> datetime:
    """Floor a naive local datetime to the start of its 10-minute archive block."""
    minute_slot = (local_dt.minute // 10) * 10
    return local_dt.replace(minute=minute_slot, second=0, microsecond=0, tzinfo=None)


def compute_slot_bounds(
    received_at_utc: datetime,
    tz_name: str | None,
) -> tuple[datetime, datetime]:
    """Return `(slot_local_start_naive, slot_utc_start_aware)` for a UTC receive timestamp in node's TZ."""
    tz = resolve_zoneinfo(tz_name)
    recv_aware = (
        received_at_utc.astimezone(timezone.utc)
        if received_at_utc.tzinfo is not None
        else received_at_utc.replace(tzinfo=timezone.utc)
    )
    local_aware = recv_aware.astimezone(tz)
    minute_slot = (local_aware.minute // 10) * 10
    slot_local_aware = local_aware.replace(minute=minute_slot, second=0, microsecond=0)
    return slot_local_aware.replace(tzinfo=None), slot_local_aware.astimezone(timezone.utc)


def _resolve_local_time_only(
    recv_local_naive: datetime,
    hour: int,
    minute: int,
    second: int,
    microsecond: int,
) -> datetime:
    """Combine a time-only SMG timestamp (`HH:MM:SS.uuuuuu`) with the closest local calendar date."""
    candidate = recv_local_naive.replace(
        hour=hour,
        minute=minute,
        second=second,
        microsecond=microsecond,
    )
    delta = (candidate - recv_local_naive).total_seconds()
    if delta > 43_200:
        candidate -= timedelta(days=1)
    elif delta < -43_200:
        candidate += timedelta(days=1)
    return candidate


def _resolve_local_month_day_time(
    recv_local_naive: datetime,
    month: int,
    day: int,
    hour: int,
    minute: int,
    second: int,
) -> datetime:
    """Combine an RFC 3164 `Mmm DD HH:MM:SS` timestamp with the closest year."""
    year = recv_local_naive.year
    for candidate_year in (year, year - 1, year + 1):
        try:
            cand = datetime(candidate_year, month, day, hour, minute, second)
        except ValueError:
            continue
        if abs((cand - recv_local_naive).total_seconds()) <= 180 * 86_400:
            return cand
    return recv_local_naive


def _classify_stream_and_subsystem(
    *,
    facility: int | None,
    app_tag: str | None,
    is_smg_trace: bool,
    message: str,
) -> tuple[str, str]:
    app_low = (app_tag or "").strip().lower()
    msg_stripped = message.strip()
    msg_low = msg_stripped.lower()

    if app_low in _CONFIG_APPS or msg_low.startswith(("userlog:", "config:", "cli:")):
        return STREAM_CONFIG, "CONFIG"

    if facility in (4, 10) or app_low in _ACCESS_APPS:
        if app_low == "webspp" and msg_stripped.startswith("WEBS:"):
            return STREAM_ACCESS, "WEB"
        return STREAM_ACCESS, "AUTH"

    if is_smg_trace or app_low.startswith(("smg", "pa_")):
        if app_low.startswith("pa_sip") or "pbxipc-sip" in msg_low or "pbxipc:" in msg_low:
            return STREAM_TRACES, "SIP"
        if app_low.startswith(("pa_rtp", "pa_media")):
            return STREAM_TRACES, "MEDIA"
        if (
            "radius" in msg_low
            or "antifraud" in msg_low
            or "xpgk-" in msg_low
            or "xpkg-" in msg_low
            or "acct-session-id" in msg_low
            or "h323-conf-id" in msg_low
            or "cisco-avpair" in msg_low
            or "reply-message" in msg_low
        ):
            return STREAM_TRACES, "RADIUS"
        if "alarm" in msg_low and "/jx/alarm" not in msg_low:
            return STREAM_TRACES, "ALARM"
        if msg_stripped.startswith(("SIP.", "PBXIPC-SIP", "Port SIPT:")):
            return STREAM_TRACES, "SIP"
        if msg_stripped.startswith(("SS7", "ISUP", "MTP", "Port SS7:")):
            return STREAM_TRACES, "SS7"
        if msg_stripped.startswith(("Q931", "Q.931", "DSS1", "PRI", "Port PRI:")):
            return STREAM_TRACES, "Q931"
        if msg_stripped.startswith("cdr:"):
            return STREAM_TRACES, "CDR"
        if "rtp" in msg_low or "msp" in msg_low:
            return STREAM_TRACES, "MEDIA"
        return STREAM_TRACES, "CALL"

    return STREAM_OTHER, "SYSTEM"


@dataclass(frozen=True, slots=True)
class ParsedSyslogLine:
    received_at: datetime
    event_time: datetime
    slot_local_start: datetime
    slot_utc_start: datetime
    stream_type: str
    facility: int | None
    severity: int | None
    severity_label: str
    app_tag: str | None
    subsystem: str
    call_ctx: str | None
    message: str
    raw_line: str


def decode_syslog_datagram(data: bytes) -> str:
    """Decode raw UDP syslog bytes cleanly (UTF-8 first, CP1251 fallback, strip trailing CRLF/NUL).

    Embedded NUL bytes are escaped to `\\x00` so PostgreSQL UTF-8 TEXT/JSONB inserts never fail.
    """
    cleaned = data.rstrip(b"\r\n\x00")
    if not cleaned:
        return ""
    try:
        text = cleaned.decode("utf-8")
    except UnicodeDecodeError:
        try:
            text = cleaned.decode("cp1251")
        except UnicodeDecodeError:
            text = cleaned.decode("utf-8", errors="replace")
    if "\x00" in text:
        text = text.replace("\x00", "\\x00")
    return text


def split_syslog_datagram_lines(text: str) -> list[str]:
    """Split a decoded UDP syslog datagram into logical syslog lines without breaking binary values.

    Unlike `str.splitlines()`, this:
    1. Does NOT split on non-CRLF Unicode line separators (`\\x0b`, `\\x0c`, `\\x1c`-`\\x1e`, `\\x85`)
       that regularly appear inside raw binary RADIUS `Message-Authenticator` attributes.
    2. Only starts a new logical line on `\\r`/`\\n` when the following segment begins with a genuine
       syslog header (`<PRI>`, `<smg1016m>`, `<pa_sip>`, or RFC 3164 timestamp); otherwise keeps
       embedded CR/LF as escaped `\\n` inside the same logical line so archives, `events`, and
       RADIUS attribute parsing stay intact.
    """
    if not text:
        return []
    raw_parts = _DATAGRAM_NEWLINE_RE.split(text)
    merged: list[str] = []
    for part in raw_parts:
        if not merged:
            if part.strip():
                merged.append(part)
            continue
        if _SYSLOG_LINE_START_RE.match(part):
            merged.append(part)
        elif part != "":
            merged[-1] = f"{merged[-1]}\\n{part}"
    return [ln for ln in merged if ln.strip()]


def parse_syslog_line(
    raw_line: str,
    *,
    received_at_utc: datetime,
    source_timezone: str | None,
) -> ParsedSyslogLine:
    """Parse one raw Eltex SMG-1016M syslog line without ever raising or dropping data."""
    tz = resolve_zoneinfo(source_timezone)
    recv_utc = (
        received_at_utc.astimezone(timezone.utc)
        if received_at_utc.tzinfo is not None
        else received_at_utc.replace(tzinfo=timezone.utc)
    )
    recv_local_naive = recv_utc.astimezone(tz).replace(tzinfo=None)
    slot_local_start, slot_utc_start = compute_slot_bounds(recv_utc, source_timezone)

    text = raw_line.rstrip("\r\n")
    rest = text
    facility: int | None = None
    severity: int | None = None
    severity_label = "INFO"

    m_pri = _PRI_RE.match(rest)
    if m_pri:
        pri = int(m_pri.group(1))
        facility = pri >> 3
        severity = pri & 7
        severity_label = _SEVERITY_LABELS[severity] if 0 <= severity < len(_SEVERITY_LABELS) else "INFO"
        rest = rest[m_pri.end() :]

    app_tag: str | None = None
    call_ctx: str | None = None
    event_time = recv_local_naive
    is_smg_trace = False
    message = rest

    m_smg = _SMG_TRACE_RE.match(rest)
    if m_smg:
        is_smg_trace = True
        app_tag = m_smg.group("app")
        us_raw = m_smg.group("us") or "0"
        us = int(us_raw.ljust(6, "0")[:6])
        try:
            event_time = _resolve_local_time_only(
                recv_local_naive,
                int(m_smg.group("h")),
                int(m_smg.group("m")),
                int(m_smg.group("s")),
                us,
            )
        except ValueError:
            event_time = recv_local_naive
        lvl_token = m_smg.group("lvl").strip().upper()
        if lvl_token in _LEVEL_TAG_TO_SEV:
            severity, severity_label = _LEVEL_TAG_TO_SEV[lvl_token]
        if m_smg.group("ctx"):
            call_ctx = m_smg.group("ctx").upper()
        message = m_smg.group("msg")
    else:
        m_iso = _SMG_ISO_PROC_RE.match(rest)
        if m_iso:
            is_smg_trace = True
            app_tag = m_iso.group("app")
            us_raw = m_iso.group("us") or "0"
            us = int(us_raw.ljust(6, "0")[:6])
            try:
                event_time = datetime(
                    int(m_iso.group("y")),
                    int(m_iso.group("mo")),
                    int(m_iso.group("d")),
                    int(m_iso.group("h")),
                    int(m_iso.group("m")),
                    int(m_iso.group("s")),
                    us,
                )
            except ValueError:
                event_time = recv_local_naive
            message = m_iso.group("msg")
            if _PA_ERR_MARKER_RE.search(message):
                severity, severity_label = 3, "ERR"
            elif _PA_INFO_MARKER_RE.search(message):
                severity, severity_label = 6, "INFO"
        else:
            m_bsd = _RFC3164_NOHOST_RE.match(rest) or _RFC3164_RE.match(rest)
            if m_bsd:
                mon = _MONTH_ABBR.get(m_bsd.group("mon").lower())
                if mon is not None:
                    try:
                        event_time = _resolve_local_month_day_time(
                            recv_local_naive,
                            mon,
                            int(m_bsd.group("day")),
                            int(m_bsd.group("h")),
                            int(m_bsd.group("m")),
                            int(m_bsd.group("s")),
                        )
                    except ValueError:
                        event_time = recv_local_naive
                app_tag = m_bsd.group("tag")
                message = m_bsd.group("msg")

    stream_type, subsystem = _classify_stream_and_subsystem(
        facility=facility,
        app_tag=app_tag,
        is_smg_trace=is_smg_trace,
        message=message,
    )

    return ParsedSyslogLine(
        received_at=recv_utc,
        event_time=event_time,
        slot_local_start=slot_local_start,
        slot_utc_start=slot_utc_start,
        stream_type=stream_type,
        facility=facility,
        severity=severity,
        severity_label=severity_label,
        app_tag=app_tag,
        subsystem=subsystem,
        call_ctx=call_ctx,
        message=message,
        raw_line=text,
    )


@dataclass(slots=True)
class _CallCtxMeta:
    unique_tag: str | None = None
    h323_conf_id: str | None = None
    acct_session_id: str | None = None
    calling_station_id: str | None = None
    called_station_id: str | None = None
    request_type: str | None = None
    in_trunk: str | None = None
    out_trunk: str | None = None
    last_activity_mono: float = field(default_factory=time.monotonic)


@dataclass(slots=True)
class AntiFraudTransaction:
    received_at: datetime
    event_time: datetime
    slot_local_start: datetime
    node_key: str
    source_marker: str | None
    remote_ip: str
    call_ctx: str | None
    request_id: str | None
    packet_kind: str = "access"
    port_name: str | None = None
    radius_server: str | None = None
    radius_group: int | None = None
    radius_server_idx: int | None = None
    request_type: str | None = None
    acct_session_id: str | None = None
    h323_conf_id: str | None = None
    unique_tag: str | None = None
    calling_station_id: str | None = None
    called_station_id: str | None = None
    in_trunk: str | None = None
    out_trunk: str | None = None
    reply_status: str = "pending"
    reply_time_ms: int | None = None
    reply_message: str | None = None
    release_cause: str | None = None
    send_count: int = 1
    attempts: list[dict[str, Any]] = field(default_factory=list)
    retries_exhausted: bool = False
    call_released: bool = False
    request_attrs: list[dict[str, str]] = field(default_factory=list)
    reply_attrs: list[dict[str, str]] = field(default_factory=list)
    raw_lines: list[str] = field(default_factory=list)
    _mode: str = "idle"  # 'idle' | 'req_attrs' | 'rep_attrs'
    _saw_explicit_send: bool = False
    _has_authoritative_ms: bool = False
    _got_valid_reply: bool = False
    _last_activity_mono: float = field(default_factory=time.monotonic)
    _completed_mono: float | None = None

    def append_raw(self, raw_line: str) -> None:
        if len(self.raw_lines) < 1000:
            self.raw_lines.append(raw_line)

    def ensure_at_least_one_attempt(self) -> dict[str, Any]:
        if not self.attempts:
            self.attempts.append(
                {
                    "attempt": 1,
                    "request_id": self.request_id,
                    "server": self.radius_server,
                    "ip": normalize_radius_server_ip(self.radius_server),
                    "outcome": self.reply_status,
                    "reply_time_ms": self.reply_time_ms,
                    "exhausted": self.retries_exhausted,
                    "closed": False,
                    "released": self.call_released and self.reply_status == "reject",
                }
            )
            self.send_count = 1
        return self.attempts[-1]

    def finalize_attempts(self) -> None:
        if not self.attempts:
            self.ensure_at_least_one_attempt()
        self.send_count = max(1, len(self.attempts))
        srv_ip = normalize_radius_server_ip(self.radius_server)
        last_pending_idx: int | None = None
        for idx, att in enumerate(self.attempts):
            if not att.get("request_id") and self.request_id:
                att["request_id"] = self.request_id
            if not att.get("server") and self.radius_server:
                att["server"] = self.radius_server
            if not att.get("ip") and srv_ip:
                att["ip"] = srv_ip
            if att.get("outcome") == "pending":
                last_pending_idx = idx
        for idx, att in enumerate(self.attempts):
            if att.get("outcome") == "pending":
                if self.retries_exhausted:
                    att["closed"] = True
                    att["exhausted"] = idx == last_pending_idx
                elif self.reply_status == "timeout":
                    att["closed"] = True
                    att["exhausted"] = False

    def add_attr(self, target: str, key: str, value: str) -> None:
        entry: dict[str, str] = {"key": key, "value": value}
        low_key = key.lower()
        if low_key in ("cisco-avpair", "eltex-avpair") and "=" in value:
            av_k, av_v = value.split("=", 1)
            av_k_clean = av_k.strip()
            av_v_clean = av_v.strip()
            entry["avpair_key"] = av_k_clean
            entry["avpair_value"] = av_v_clean
            av_k_low = av_k_clean.lower()
            if target == "req":
                if av_k_low == "xpgk-request-type" and av_v_clean:
                    self.request_type = av_v_clean
                elif av_k_low == "in-trunkgroup-label" and av_v_clean:
                    self.in_trunk = av_v_clean
                elif av_k_low == "out-trunkgroup-label" and av_v_clean:
                    self.out_trunk = av_v_clean
                elif av_k_low == "h323-remote-id" and av_v_clean and not self.out_trunk:
                    self.out_trunk = av_v_clean
                elif av_k_low == "xpgk-src-number-in" and av_v_clean and not self.calling_station_id:
                    self.calling_station_id = av_v_clean
                elif av_k_low == "xpgk-dst-number-in" and av_v_clean and not self.called_station_id:
                    self.called_station_id = av_v_clean
        if target == "req":
            self.request_attrs.append(entry)
            if low_key == "acct-session-id" and value.strip():
                self.acct_session_id = value.strip()
            elif low_key == "h323-conf-id" and value.strip():
                self.h323_conf_id = value.strip()
                norm = normalize_unique_tag(self.h323_conf_id)
                if norm:
                    self.unique_tag = norm
            elif low_key == "calling-station-id" and value.strip():
                self.calling_station_id = value.strip()
            elif low_key == "called-station-id" and value.strip():
                self.called_station_id = value.strip()
        else:
            self.reply_attrs.append(entry)
            if low_key == "reply-message" and value.strip():
                self.reply_message = value.strip()

    def is_meaningful(self) -> bool:
        return bool(
            self.acct_session_id
            or self.h323_conf_id
            or self.unique_tag
            or self.request_attrs
            or self.reply_attrs
            or self.attempts
            or self.reply_status != "pending"
        )


class AntiFraudAggregator:
    """Stateful per-call assembler turning multi-line SMG RADIUS traces into structured transactions."""

    def __init__(
        self,
        *,
        completed_linger_seconds: float = 2.0,
        pending_timeout_seconds: float = 15.0,
        max_active: int = 10_000,
    ) -> None:
        self._completed_linger = max(0.0, float(completed_linger_seconds))
        self._pending_timeout = max(1.0, float(pending_timeout_seconds))
        self._max_active = max(100, int(max_active))
        # Key: (node_key, call_ctx, request_id)
        self._txs: dict[tuple[str, str, str], AntiFraudTransaction] = {}
        # Most recent active request_id per (node_key, call_ctx) for lines without explicit Request ID
        self._last_req_by_ctx: dict[tuple[str, str], str] = {}
        # Call-level identity metadata shared across all failover/retry Request IDs of the same call_ctx
        self._ctx_meta: dict[tuple[str, str], _CallCtxMeta] = {}
        # Pending server info parsed from `Access request ID[N]... Server[S]: IP:PORT` before `is sent`
        self._pending_send_meta: dict[tuple[str, str, str], dict[str, Any]] = {}
        # Sequence-number updates on resend (`Sequence number updated [old]->[new]`) awaiting target server check
        self._pending_resend_seq: dict[tuple[str, str, str], str] = {}
        # Merged alias mapping `(node_key, call_ctx, new_req_id) -> primary_req_id` when retry stays on same server
        self._req_id_alias: dict[tuple[str, str, str], str] = {}

    def _resolve_req_id(self, node_key: str, call_ctx: str, req_id: str) -> str:
        return self._req_id_alias.get((node_key, call_ctx, req_id), req_id)

    def _ctx_txs(self, node_key: str, call_ctx: str) -> list[AntiFraudTransaction]:
        return [tx for (nk, cc, _), tx in self._txs.items() if nk == node_key and cc == call_ctx]

    def _sync_ctx_meta_from_tx(self, node_key: str, call_ctx: str, tx: AntiFraudTransaction) -> None:
        ctx_key = (node_key, call_ctx)
        meta = self._ctx_meta.get(ctx_key)
        if meta is None:
            meta = _CallCtxMeta()
            self._ctx_meta[ctx_key] = meta
        meta.last_activity_mono = time.monotonic()

        if tx.unique_tag and not meta.unique_tag:
            meta.unique_tag = tx.unique_tag
        if tx.h323_conf_id and not meta.h323_conf_id:
            meta.h323_conf_id = tx.h323_conf_id
            if not meta.unique_tag:
                meta.unique_tag = normalize_unique_tag(tx.h323_conf_id)
        if tx.acct_session_id and not meta.acct_session_id:
            meta.acct_session_id = tx.acct_session_id
        if tx.calling_station_id and not meta.calling_station_id:
            meta.calling_station_id = tx.calling_station_id
        if tx.called_station_id and not meta.called_station_id:
            meta.called_station_id = tx.called_station_id
        if tx.request_type and not meta.request_type:
            meta.request_type = tx.request_type
        if tx.in_trunk and not meta.in_trunk:
            meta.in_trunk = tx.in_trunk
        if tx.out_trunk and not meta.out_trunk:
            meta.out_trunk = tx.out_trunk

        # Propagate call-level identifiers to every transaction in the same call_ctx
        for other in self._ctx_txs(node_key, call_ctx):
            self._apply_ctx_meta_to_tx(meta, other)

    @staticmethod
    def _apply_ctx_meta_to_tx(meta: _CallCtxMeta, tx: AntiFraudTransaction) -> None:
        if meta.unique_tag and not tx.unique_tag:
            tx.unique_tag = meta.unique_tag
        if meta.h323_conf_id and not tx.h323_conf_id:
            tx.h323_conf_id = meta.h323_conf_id
        if meta.acct_session_id and not tx.acct_session_id:
            tx.acct_session_id = meta.acct_session_id
        if meta.calling_station_id and not tx.calling_station_id:
            tx.calling_station_id = meta.calling_station_id
        if meta.called_station_id and not tx.called_station_id:
            tx.called_station_id = meta.called_station_id
        if meta.request_type and not tx.request_type:
            tx.request_type = meta.request_type
        if meta.in_trunk and not tx.in_trunk:
            tx.in_trunk = meta.in_trunk
        if meta.out_trunk and not tx.out_trunk:
            tx.out_trunk = meta.out_trunk

    def _get_or_create(
        self,
        *,
        node_key: str,
        source_marker: str | None,
        remote_ip: str,
        call_ctx: str,
        req_id: str,
        parsed: ParsedSyslogLine,
    ) -> AntiFraudTransaction:
        key = (node_key, call_ctx, req_id)
        tx = self._txs.get(key)
        if tx is None:
            if len(self._txs) >= self._max_active:
                oldest_key = min(self._txs, key=lambda k: self._txs[k]._last_activity_mono)
                self._txs.pop(oldest_key, None)
            tx = AntiFraudTransaction(
                received_at=parsed.received_at,
                event_time=parsed.event_time,
                slot_local_start=parsed.slot_local_start,
                node_key=node_key,
                source_marker=source_marker,
                remote_ip=remote_ip,
                call_ctx=call_ctx,
                request_id=req_id,
            )
            self._txs[key] = tx
            meta = self._ctx_meta.get((node_key, call_ctx))
            if meta is not None:
                self._apply_ctx_meta_to_tx(meta, tx)
            pending = self._pending_send_meta.get(key)
            if pending is not None:
                if pending.get("port_name") and not tx.port_name:
                    tx.port_name = pending["port_name"]
                if pending.get("packet_kind"):
                    tx.packet_kind = pending["packet_kind"]
                if pending.get("radius_group") is not None:
                    tx.radius_group = pending["radius_group"]
                if pending.get("radius_server_idx") is not None:
                    tx.radius_server_idx = pending["radius_server_idx"]
                if pending.get("radius_server"):
                    tx.radius_server = pending["radius_server"]
        tx._last_activity_mono = time.monotonic()
        self._last_req_by_ctx[(node_key, call_ctx)] = req_id
        return tx

    def _find_latest_tx(self, node_key: str, call_ctx: str, req_id: str | None = None) -> AntiFraudTransaction | None:
        if req_id is not None:
            resolved = self._resolve_req_id(node_key, call_ctx, req_id)
            tx = self._txs.get((node_key, call_ctx, resolved))
            if tx is not None:
                return tx
        last_req = self._last_req_by_ctx.get((node_key, call_ctx))
        if last_req is not None:
            return self._txs.get((node_key, call_ctx, last_req))
        return None

    def feed(
        self,
        parsed: ParsedSyslogLine,
        *,
        node_key: str,
        source_marker: str | None,
        remote_ip: str,
    ) -> None:
        """Process one parsed Syslog line and update any in-flight AntiFraud RADIUS transaction."""
        if parsed.stream_type != STREAM_TRACES or not parsed.call_ctx:
            return
        ctx = parsed.call_ctx
        msg = parsed.message.strip()
        if not msg:
            return

        # 0. Track `Set UniqueTag: '...'` at call_ctx level so all failover Request IDs inherit the call tag
        m_tag = _UNIQUE_TAG_RE.search(msg)
        if m_tag:
            raw_tag = m_tag.group(1).strip()
            norm_tag = normalize_unique_tag(raw_tag)
            if norm_tag:
                ctx_key = (node_key, ctx)
                prev_meta = self._ctx_meta.get(ctx_key)
                if prev_meta is not None and prev_meta.unique_tag and prev_meta.unique_tag != norm_tag:
                    # Callref reused by a brand-new call: force-complete older txs and reset call metadata
                    for old_tx in self._ctx_txs(node_key, ctx):
                        old_tx._completed_mono = 0.0
                    self._last_req_by_ctx.pop(ctx_key, None)
                    prev_meta = None
                if prev_meta is None:
                    prev_meta = _CallCtxMeta(unique_tag=norm_tag, h323_conf_id=raw_tag)
                    self._ctx_meta[ctx_key] = prev_meta
                else:
                    prev_meta.unique_tag = norm_tag
                    if not prev_meta.h323_conf_id:
                        prev_meta.h323_conf_id = raw_tag
                    prev_meta.last_activity_mono = time.monotonic()
                for tx in self._ctx_txs(node_key, ctx):
                    self._apply_ctx_meta_to_tx(prev_meta, tx)
                return

        # 1. Attribute lines when actively collecting a `-- RADIUS. Accs/Acct-Request/Reply [ID] --` block
        m_attr = _RADIUS_ATTR_RE.match(msg)
        if m_attr:
            req_id = self._last_req_by_ctx.get((node_key, ctx))
            if req_id is not None:
                tx = self._txs.get((node_key, ctx, req_id))
                if tx is not None and tx._mode in ("req_attrs", "rep_attrs"):
                    if (time.monotonic() - tx._last_activity_mono) <= 2.0:
                        tx.add_attr(
                            "req" if tx._mode == "req_attrs" else "rep",
                            m_attr.group("key"),
                            m_attr.group("val"),
                        )
                        tx.append_raw(parsed.raw_line)
                        tx._last_activity_mono = time.monotonic()
                        self._sync_ctx_meta_from_tx(node_key, ctx, tx)
                        return
                    tx._mode = "idle"

        # Close attribute collection mode on explicit dashed separator, any RADIUS/release event,
        # or if the attribute block has been inactive for >2s. Keep collecting across unrelated
        # non-RADIUS lines (e.g. `Conn[...]: Alloc pending`, `SIP.`) reordered over UDP.
        active_req_id = self._last_req_by_ctx.get((node_key, ctx))
        if active_req_id is not None:
            active_tx = self._txs.get((node_key, ctx, active_req_id))
            if active_tx is not None and active_tx._mode != "idle":
                if _RADIUS_BLOCK_END_RE.match(msg):
                    active_tx._mode = "idle"
                    return
                msg_low = msg.lower()
                if (
                    "radius" in msg_low
                    or "request id" in msg_low
                    or _is_real_radius_release_line(msg)
                    or (time.monotonic() - active_tx._last_activity_mono) > 2.0
                ):
                    active_tx._mode = "idle"

        # 2. Block header: `-- RADIUS. Accs-Request [140] --` / `-- RADIUS. Accs-Reply [140] --`
        m_hdr = _RADIUS_BLOCK_HDR_RE.match(msg)
        if m_hdr:
            req_id = self._resolve_req_id(node_key, ctx, m_hdr.group("req_id"))
            tx = self._get_or_create(
                node_key=node_key,
                source_marker=source_marker,
                remote_ip=remote_ip,
                call_ctx=ctx,
                req_id=req_id,
                parsed=parsed,
            )
            if m_hdr.group("kind").lower() == "acct":
                tx.packet_kind = "accounting"
                if not tx.request_type:
                    tx.request_type = "accounting"
            tx._mode = "req_attrs" if m_hdr.group("dir") == "Request" else "rep_attrs"
            tx.append_raw(parsed.raw_line)
            return

        # 3. Skip/timeout diagnostic lines during failover (`is timed out`, `Skipping server[N]`, `Sequence number updated`)
        # Track `Sequence number updated [old]->[new]` when `old` is an active pending transaction so a retry
        # on the SAME server (e.g. Server[1] skipping timed-out Server[0]) merges into one transaction.
        m_seq = _RADIUS_SEQ_UPDATE_RE.search(msg)
        if m_seq:
            raw_old_id = m_seq.group("old_id")
            new_id = m_seq.group("new_id")
            chained_old_id = self._pending_resend_seq.get((node_key, ctx, raw_old_id), raw_old_id)
            primary_old_id = self._resolve_req_id(node_key, ctx, chained_old_id)
            old_tx = self._txs.get((node_key, ctx, primary_old_id))
            if (
                old_tx is not None
                and old_tx.reply_status == "pending"
                and not old_tx.retries_exhausted
                and primary_old_id != new_id
            ):
                self._pending_resend_seq[(node_key, ctx, new_id)] = primary_old_id
                old_tx.append_raw(parsed.raw_line)
                old_tx._last_activity_mono = time.monotonic()
                return
            latest_tx = self._find_latest_tx(node_key, ctx)
            if latest_tx is not None:
                latest_tx.append_raw(parsed.raw_line)
                latest_tx._last_activity_mono = time.monotonic()
            return

        if _RADIUS_SEND_SKIP_RE.search(msg):
            latest_tx = self._find_latest_tx(node_key, ctx)
            if latest_tx is not None:
                latest_tx.append_raw(parsed.raw_line)
                latest_tx._last_activity_mono = time.monotonic()
            return

        # 4. `RADIUS. Send request. ... Access request ID[140]. Group[0] Server[0]: IP:PORT:SECRET`
        m_send = _RADIUS_SEND_RE.search(msg)
        if m_send:
            raw_req_id = m_send.group("req_id") or self._last_req_by_ctx.get((node_key, ctx))
            if raw_req_id is None:
                return
            kind_raw = (m_send.group("kind") or "").lower()
            packet_kind = "accounting" if kind_raw == "accounting" else "access"
            srv_addr = f"{m_send.group('srv_host')}:{m_send.group('srv_port')}"

            # If this send follows a `Sequence number updated [old]->[new]` on an active pending tx
            # targeting the SAME RADIUS server IP, alias `raw_req_id` to the existing transaction.
            req_id = self._resolve_req_id(node_key, ctx, raw_req_id)
            linked_old_id = self._pending_resend_seq.pop((node_key, ctx, raw_req_id), None)
            if linked_old_id is not None:
                old_tx = self._txs.get((node_key, ctx, linked_old_id))
                if (
                    old_tx is not None
                    and old_tx.reply_status == "pending"
                    and not old_tx.retries_exhausted
                    and normalize_radius_server_ip(old_tx.radius_server) == normalize_radius_server_ip(srv_addr)
                ):
                    self._req_id_alias[(node_key, ctx, raw_req_id)] = linked_old_id
                    req_id = linked_old_id

            send_meta = {
                "port_name": m_send.group("port"),
                "packet_kind": packet_kind,
                "radius_group": int(m_send.group("grp")) if m_send.group("grp") is not None else None,
                "radius_server_idx": int(m_send.group("srv_idx")) if m_send.group("srv_idx") is not None else None,
                "radius_server": srv_addr,
            }
            self._pending_send_meta[(node_key, ctx, req_id)] = send_meta
            tx = self._get_or_create(
                node_key=node_key,
                source_marker=source_marker,
                remote_ip=remote_ip,
                call_ctx=ctx,
                req_id=req_id,
                parsed=parsed,
            )
            if send_meta["port_name"]:
                tx.port_name = send_meta["port_name"]
            if kind_raw:
                tx.packet_kind = packet_kind
                if tx.packet_kind == "accounting" and not tx.request_type:
                    tx.request_type = "accounting"
            if send_meta["radius_group"] is not None:
                tx.radius_group = send_meta["radius_group"]
            if send_meta["radius_server_idx"] is not None:
                tx.radius_server_idx = send_meta["radius_server_idx"]
            tx.radius_server = srv_addr
            tx.append_raw(parsed.raw_line)
            return

        # 5. Actual packet transmission: `Request ID [077] is sent` / `Request ID [081] send.`
        m_sent = _RADIUS_IS_SENT_RE.search(msg)
        if m_sent:
            raw_req_id = m_sent.group("req_id")
            req_id = self._resolve_req_id(node_key, ctx, raw_req_id)
            tx = self._get_or_create(
                node_key=node_key,
                source_marker=source_marker,
                remote_ip=remote_ip,
                call_ctx=ctx,
                req_id=req_id,
                parsed=parsed,
            )
            tx._saw_explicit_send = True
            # If this is the first send of a new server transaction, any previous unanswered tx on the same call_ctx is exhausted
            if len(tx.attempts) == 0:
                for prev in self._ctx_txs(node_key, ctx):
                    if prev is tx:
                        continue
                    if prev.reply_status == "pending":
                        prev.reply_status = "timeout"
                        prev.retries_exhausted = True
                        last_p_idx = None
                        for idx_a, att in enumerate(prev.attempts):
                            if att.get("outcome") == "pending":
                                att["closed"] = True
                                att["exhausted"] = False
                                last_p_idx = idx_a
                        if last_p_idx is not None:
                            prev.attempts[last_p_idx]["exhausted"] = True
                        if prev._completed_mono is None:
                            prev._completed_mono = time.monotonic()
            else:
                # Re-sending closes the previous unanswered attempt (not yet exhausted)
                prev_att = tx.attempts[-1]
                if prev_att.get("outcome") == "pending":
                    prev_att["closed"] = True
                    prev_att["exhausted"] = False

            tx.attempts.append(
                {
                    "attempt": len(tx.attempts) + 1,
                    "request_id": raw_req_id,
                    "server": tx.radius_server,
                    "ip": normalize_radius_server_ip(tx.radius_server),
                    "outcome": "pending",
                    "reply_time_ms": None,
                    "exhausted": False,
                    "closed": False,
                    "released": False,
                }
            )
            tx.send_count = len(tx.attempts)
            tx.append_raw(parsed.raw_line)
            return

        # 6. Authoritative reply latency: `Request ID [083] got valid reply for accs (in 55 ms)`
        m_valid_ms = _RADIUS_VALID_REPLY_MS_RE.search(msg)
        if m_valid_ms:
            req_id = self._resolve_req_id(node_key, ctx, m_valid_ms.group("req_id"))
            tx = self._get_or_create(
                node_key=node_key,
                source_marker=source_marker,
                remote_ip=remote_ip,
                call_ctx=ctx,
                req_id=req_id,
                parsed=parsed,
            )
            tx._got_valid_reply = True
            ms_val = _safe_reply_ms(m_valid_ms.group("ms"))
            if ms_val is not None:
                tx.reply_time_ms = ms_val
                tx._has_authoritative_ms = True
                if tx.attempts:
                    tx.attempts[-1]["reply_time_ms"] = ms_val
            tx.append_raw(parsed.raw_line)
            return

        # 7. `RADIUS. Proc Reply. Port ... Request ID [140] Accs-Reply [accept|reject]. Time [336:335]`
        #    or bare `Request ID [083] Accs-Reply [reject]. Time [55:55]`
        m_proc = _RADIUS_PROC_REPLY_RE.search(msg)
        if m_proc:
            req_id = self._resolve_req_id(node_key, ctx, m_proc.group("req_id"))
            tx = self._get_or_create(
                node_key=node_key,
                source_marker=source_marker,
                remote_ip=remote_ip,
                call_ctx=ctx,
                req_id=req_id,
                parsed=parsed,
            )
            if m_proc.group("port") and not tx.port_name:
                tx.port_name = m_proc.group("port")
            if m_proc.group("kind").lower() == "acct":
                tx.packet_kind = "accounting"
            status_raw = m_proc.group("status").strip().lower()
            if status_raw in ("accept", "reject", "response", "timeout", "error"):
                tx.reply_status = status_raw
            else:
                tx.reply_status = status_raw or "error"
            # On Accs-Reply `Time [a:b]`, `b` (`t2`) is the RADIUS server RTT matching `(in N ms)`.
            if not tx._has_authoritative_ms:
                raw_ms = m_proc.group("t2") if m_proc.group("t2") is not None else m_proc.group("t1")
                ms_val = _safe_reply_ms(raw_ms)
                if ms_val is not None:
                    tx.reply_time_ms = ms_val
            att = tx.ensure_at_least_one_attempt()
            att["outcome"] = tx.reply_status
            att["closed"] = False
            att["exhausted"] = False
            if tx.reply_time_ms is not None:
                att["reply_time_ms"] = tx.reply_time_ms
            tx.append_raw(parsed.raw_line)
            tx._completed_mono = time.monotonic()
            return

        # 8. Retries exhausted: `Request ID[077]. Retries are exhausted` / `srv-retries exhausted`
        m_exh = _RADIUS_EXHAUSTED_RE.search(msg)
        if m_exh:
            raw_exh_id = m_exh.group("req_id")
            req_id = (
                self._resolve_req_id(node_key, ctx, raw_exh_id)
                if raw_exh_id
                else self._last_req_by_ctx.get((node_key, ctx))
            )
            tx = self._find_latest_tx(node_key, ctx, req_id)
            if tx is not None:
                tx.retries_exhausted = True
                if tx.reply_status == "pending":
                    tx.reply_status = "timeout"
                last_p_idx = None
                for idx_a, att in enumerate(tx.attempts):
                    if att.get("outcome") == "pending":
                        att["closed"] = True
                        att["exhausted"] = False
                        last_p_idx = idx_a
                if last_p_idx is not None:
                    tx.attempts[last_p_idx]["exhausted"] = True
                tx.append_raw(parsed.raw_line)
                tx._completed_mono = time.monotonic()
                tx._last_activity_mono = time.monotonic()
            return

        # 9. Resend / request timeout: `Request ID[079]. Resend request. Attempt 2 out of 2`
        m_resend = _RADIUS_RESEND_RE.search(msg)
        if m_resend:
            req_id = self._resolve_req_id(node_key, ctx, m_resend.group("req_id"))
            tx = self._find_latest_tx(node_key, ctx, req_id)
            if tx is not None:
                if tx.attempts and tx.attempts[-1].get("outcome") == "pending":
                    tx.attempts[-1]["closed"] = True
                    tx.attempts[-1]["exhausted"] = False
                tx.append_raw(parsed.raw_line)
                tx._last_activity_mono = time.monotonic()
            return

        # 10. Real RADIUS call release (excluding timeout-continue `Cause[timeout] RestrictOut[no restrict]`)
        if _is_real_radius_release_line(msg):
            m_rel = _RADIUS_RELEASE_RE.search(msg)
            m_loc = _RADIUS_RELEASE_LOCAL_RE.search(msg)
            req_id = (m_rel.group("req_id") if m_rel else None) or None
            tx = self._find_latest_tx(node_key, ctx, req_id)
            # Prefer the latest rejected tx in this call_ctx if present
            ctx_txs = self._ctx_txs(node_key, ctx)
            rejected_txs = [t for t in ctx_txs if t.reply_status == "reject"]
            if rejected_txs:
                tx = rejected_txs[-1]
            if tx is not None:
                tx.call_released = True
                for att in reversed(tx.attempts):
                    if att.get("outcome") == "reject":
                        att["released"] = True
                        break
                clause = ""
                if m_rel:
                    parts = [m_rel.group("cause")]
                    if m_rel.group("restrict"):
                        parts.append(m_rel.group("restrict"))
                    clause = " / ".join(parts)
                elif m_loc:
                    clause = m_loc.group("reason").strip()
                elif _RADIUS_CAUSE_0015_RE.search(msg):
                    clause = "Cause 0x0015"
                else:
                    clause = "RADIUS release call"
                if clause:
                    if not tx.release_cause:
                        tx.release_cause = clause
                    elif clause not in tx.release_cause:
                        tx.release_cause = f"{tx.release_cause}; {clause}"
                tx.append_raw(parsed.raw_line)
                tx._last_activity_mono = time.monotonic()
            return

        # 11. Timeout-continue release line (`Cause[timeout] RestrictOut[no restrict]`): record raw, do NOT mark call_released
        if _is_timeout_continue_line(msg):
            tx = self._find_latest_tx(node_key, ctx)
            if tx is not None:
                tx.append_raw(parsed.raw_line)
                tx._last_activity_mono = time.monotonic()
            return

        # 12. Generic timeout / server unavailable error
        m_to = _RADIUS_TIMEOUT_RE.search(msg)
        if m_to:
            req_id = m_to.group("req_id") or m_to.group("req_id2") or self._last_req_by_ctx.get((node_key, ctx))
            tx = self._find_latest_tx(node_key, ctx, req_id)
            if tx is not None:
                if tx.reply_status == "pending":
                    tx.reply_status = "timeout"
                for att in tx.attempts:
                    if att.get("outcome") == "pending":
                        att["closed"] = True
                tx.append_raw(parsed.raw_line)
                tx._completed_mono = time.monotonic()
            return

        # 13. Capture concise RADIUS prep/context line if an active tx already exists for this call_ctx
        m_prep = _RADIUS_ACCS_PREP_RE.search(msg)
        if m_prep:
            req_id = self._last_req_by_ctx.get((node_key, ctx))
            if req_id is not None:
                tx = self._txs.get((node_key, ctx, req_id))
                if tx is not None:
                    if not tx.called_station_id and m_prep.group("cld"):
                        tx.called_station_id = m_prep.group("cld")
                    if not tx.calling_station_id and m_prep.group("clg"):
                        tx.calling_station_id = m_prep.group("clg")
                    tx.append_raw(parsed.raw_line)
                    self._sync_ctx_meta_from_tx(node_key, ctx, tx)

    def drain_ready(self, *, force_all: bool = False) -> list[AntiFraudTransaction]:
        """Pop completed or timed-out transactions ready to be persisted into PostgreSQL."""
        now = time.monotonic()

        # Identify call_ctx keys that still have an actively pending failover request
        active_pending_ctxs: set[tuple[str, str]] = set()
        if not force_all:
            for (nk, cc, _), tx in self._txs.items():
                if (
                    tx._completed_mono is None
                    and (now - tx._last_activity_mono) < self._pending_timeout
                ):
                    active_pending_ctxs.add((nk, cc))

        ready_keys: list[tuple[str, str, str]] = []
        for key, tx in self._txs.items():
            ctx_key = (key[0], key[1])
            if force_all:
                ready_keys.append(key)
            elif tx._completed_mono is not None and (now - tx._completed_mono) >= self._completed_linger:
                # Hold earlier completed/timed-out failover legs while a sibling request in the same call_ctx is in flight
                if ctx_key not in active_pending_ctxs or tx._completed_mono == 0.0:
                    ready_keys.append(key)
            elif (now - tx._last_activity_mono) >= self._pending_timeout:
                ready_keys.append(key)

        result: list[AntiFraudTransaction] = []
        for key in ready_keys:
            tx = self._txs.pop(key, None)
            self._pending_send_meta.pop(key, None)
            if tx is None:
                continue
            # Resolve any still-pending transaction on timeout or forced shutdown so we never persist stuck `pending`
            # or falsely classify a call that already received `got valid reply for accs (in N ms)` as `timeout`.
            if tx.reply_status == "pending":
                if tx._got_valid_reply:
                    if tx.call_released:
                        tx.reply_status = "reject"
                    else:
                        tx.reply_status = "response" if tx.packet_kind == "accounting" else "accept"
                    att = tx.ensure_at_least_one_attempt()
                    att["outcome"] = tx.reply_status
                    att["closed"] = False
                    att["exhausted"] = False
                    att["released"] = tx.reply_status == "reject" and tx.call_released
                    if tx.reply_time_ms is not None:
                        att["reply_time_ms"] = tx.reply_time_ms
                else:
                    tx.reply_status = "timeout"

            ctx_key = (key[0], key[1])
            meta = self._ctx_meta.get(ctx_key)
            if meta is not None:
                self._apply_ctx_meta_to_tx(meta, tx)
            tx.finalize_attempts()
            if self._last_req_by_ctx.get(ctx_key) == key[2]:
                self._last_req_by_ctx.pop(ctx_key, None)
            # Prune sequence-number aliases pointing to this drained transaction
            for a_key, target_id in list(self._req_id_alias.items()):
                if a_key[0] == key[0] and a_key[1] == key[1] and target_id == key[2]:
                    self._req_id_alias.pop(a_key, None)
            for p_key, target_id in list(self._pending_resend_seq.items()):
                if p_key[0] == key[0] and p_key[1] == key[1] and target_id == key[2]:
                    self._pending_resend_seq.pop(p_key, None)
            if tx.is_meaningful():
                result.append(tx)

        # Clean up stale `_ctx_meta` entries that no longer have buffered transactions
        active_ctxs = {(nk, cc) for (nk, cc, _) in self._txs}
        for ctx_key in list(self._ctx_meta.keys()):
            if ctx_key not in active_ctxs and (
                force_all or (now - self._ctx_meta[ctx_key].last_activity_mono) >= max(60.0, self._pending_timeout * 2)
            ):
                self._ctx_meta.pop(ctx_key, None)
        if force_all:
            self._req_id_alias.clear()
            self._pending_resend_seq.clear()

        return result


def _decode_attempts_field(raw_val: Any) -> list[dict[str, Any]]:
    if isinstance(raw_val, list):
        return [item for item in raw_val if isinstance(item, dict)]
    if isinstance(raw_val, str) and raw_val.strip():
        try:
            parsed = json.loads(raw_val)
            if isinstance(parsed, list):
                return [item for item in parsed if isinstance(item, dict)]
        except json.JSONDecodeError:
            return []
    return []


def _format_req_id_display(raw_id: Any) -> str:
    s = str(raw_id or "").strip()
    if s.isdigit():
        return s.zfill(3)
    return s or "—"


def _tx_indicates_call_release(tx: Mapping[str, Any]) -> bool:
    if tx.get("call_released"):
        return True
    cause = str(tx.get("release_cause") or "").strip()
    if cause and not _is_timeout_continue_line(cause):
        low = cause.lower()
        if any(tok in low for tok in ("reject", "no access", "0x0015", "release")):
            return True
    raw_lines = str(tx.get("raw_lines") or "")
    if raw_lines:
        for ln in raw_lines.splitlines():
            if _is_real_radius_release_line(ln):
                return True
    return False


def summarize_antifraud_exchange(
    transactions: Sequence[Mapping[str, Any]],
    servers_by_ip: Mapping[str, AntiFraudServerConfig] | None = None,
    *,
    rejecting_radius_server: str | None = None,
) -> dict[str, Any]:
    """Compute unified multi-server AntiFraud verdict, attempt status, per-role delays, and server timeline.

    Used identically across CDR ingestion, late Syslog backfill, settings refresh, and the AntiFraud modal API.
    """
    srv_map = servers_by_ip or {}
    rej_srv = (rejecting_radius_server or "").strip() or None

    if not transactions:
        cat = AF_CATEGORY_BLOCKED if rej_srv else AF_CATEGORY_NONE
        return {
            "category": cat,
            "exchange_status": None,
            "delays": {"dev": None, "prod": None, "parking": None},
            "servers": [],
        }

    # Focus AntiFraud verdict on Access-Request legs (ignoring Accounting when Access exists)
    access_txs = [
        t for t in transactions if str(t.get("packet_kind") or "access").strip().lower() != "accounting"
    ]
    eval_txs = access_txs if access_txs else list(transactions)

    # Expand all chronological attempts across transactions
    expanded_attempts: list[dict[str, Any]] = []
    req_id_counts: dict[str, int] = {}

    for tx in eval_txs:
        req_id_str = _format_req_id_display(tx.get("request_id"))
        tx_srv = str(tx.get("radius_server") or "").strip() or None
        tx_ip = normalize_radius_server_ip(tx_srv)
        tx_status = str(tx.get("reply_status") or "pending").strip().lower()
        tx_ms = _safe_reply_ms(tx.get("reply_time_ms"))
        tx_exhausted = bool(tx.get("retries_exhausted"))
        tx_released = _tx_indicates_call_release(tx)

        raw_attempts = _decode_attempts_field(tx.get("attempts"))
        if raw_attempts:
            multi_in_tx = len(raw_attempts) > 1
            last_att_idx = len(raw_attempts)
            for idx, att in enumerate(raw_attempts, start=1):
                is_last_att = idx == last_att_idx
                att_req_id = _format_req_id_display(att.get("request_id") or tx.get("request_id"))
                att_srv = str(att.get("server") or tx_srv or "").strip() or None
                att_ip = normalize_radius_server_ip(att.get("ip") or att_srv)
                att_outcome = str(att.get("outcome") or "pending").strip().lower()
                att_ms = _safe_reply_ms(att.get("reply_time_ms"))
                # Only the final unanswered attempt of a transaction can be marked `retries exhausted`
                att_exhausted = is_last_att and (
                    bool(att.get("exhausted")) or (tx_exhausted and att_outcome in ("pending", "timeout"))
                )
                att_closed = bool(att.get("closed")) or (not is_last_att) or (
                    att_outcome == "pending" and tx_status == "timeout"
                )
                att_released = bool(att.get("released")) or (
                    att_outcome == "reject" and (tx_released or bool(rej_srv))
                )
                req_id_counts[att_req_id] = req_id_counts.get(att_req_id, 0) + 1
                expanded_attempts.append(
                    {
                        "request_id": att_req_id,
                        "attempt": int(att.get("attempt") or idx),
                        "multi_in_tx": multi_in_tx,
                        "server": att_srv,
                        "ip": att_ip,
                        "outcome": att_outcome,
                        "reply_time_ms": att_ms,
                        "exhausted": att_exhausted,
                        "closed": att_closed,
                        "released": att_released,
                    }
                )
        else:
            send_cnt = max(1, int(tx.get("send_count") or 1))
            multi_in_tx = send_cnt > 1
            for idx in range(1, send_cnt + 1):
                is_last = idx == send_cnt
                att_outcome = tx_status if is_last else "pending"
                att_ms = tx_ms if is_last else None
                att_exhausted = is_last and tx_exhausted and att_outcome in ("pending", "timeout")
                att_closed = (not is_last) or (att_outcome == "timeout")
                att_released = is_last and att_outcome == "reject" and (tx_released or bool(rej_srv))
                req_id_counts[req_id_str] = req_id_counts.get(req_id_str, 0) + 1
                expanded_attempts.append(
                    {
                        "request_id": req_id_str,
                        "attempt": idx,
                        "multi_in_tx": multi_in_tx,
                        "server": tx_srv,
                        "ip": tx_ip,
                        "outcome": att_outcome,
                        "reply_time_ms": att_ms,
                        "exhausted": att_exhausted,
                        "closed": att_closed,
                        "released": att_released,
                    }
                )

    # Build server timeline rows and per-role delay samples
    delays_by_role: dict[str, list[str]] = {"dev": [], "prod": [], "parking": []}
    server_rows: list[dict[str, Any]] = []

    for att in expanded_attempts:
        ip = att["ip"]
        cfg = srv_map.get(ip) if ip else None
        srv_name = cfg.name if cfg else None
        srv_role = cfg.role if cfg else None
        if srv_name and ip:
            server_label = f"{srv_name} {ip}"
        elif ip:
            server_label = ip
        else:
            server_label = _UNNAMED_SERVER

        outcome_raw = att["outcome"]
        ms = att["reply_time_ms"]
        released = att["released"]
        exhausted = att["exhausted"]
        closed = att["closed"]

        if outcome_raw == "reject":
            norm_outcome = "reject"
            outcome_label = "Access-Reject"
            outcome_text = f"Access-Reject{f', {ms} мс' if ms is not None else ''}{', вызов снят' if released else ''}"
        elif outcome_raw in ("accept", "response"):
            norm_outcome = "accept"
            outcome_label = "Access-Accept" if outcome_raw == "accept" else "Accounting-Response"
            outcome_text = f"{outcome_label}{f', {ms} мс' if ms is not None else ''}"
        elif outcome_raw == "error":
            norm_outcome = "error"
            outcome_label = "ошибка"
            outcome_text = "ошибка"
        elif exhausted:
            norm_outcome = "exhausted"
            outcome_label = "нет ответа, повторы исчерпаны"
            outcome_text = outcome_label
        elif closed or outcome_raw == "timeout":
            norm_outcome = "no_reply"
            outcome_label = "нет ответа"
            outcome_text = outcome_label
        else:
            norm_outcome = "pending"
            outcome_label = "ждём ответ"
            outcome_text = outcome_label

        req_id_str = att["request_id"]
        show_attempt = bool(att.get("multi_in_tx")) or req_id_counts.get(req_id_str, 0) > 1
        attempt_suffix = f", попытка {att['attempt']}" if show_attempt else ""
        formatted_line = f"{server_label} — {outcome_text}, запрос {req_id_str}{attempt_suffix}"

        # Never report a server delay for unanswered/timeout/pending attempts
        if ms is not None and norm_outcome in ("accept", "reject") and srv_role in delays_by_role:
            delays_by_role[srv_role].append(str(ms))

        server_rows.append(
            {
                "server_name": srv_name,
                "server_ip": ip or None,
                "server_role": srv_role,
                "server_label": server_label,
                "request_id": req_id_str,
                "attempt": att["attempt"],
                "show_attempt": show_attempt,
                "outcome": norm_outcome,
                "outcome_label": outcome_label,
                "reply_time_ms": ms,
                "released": released,
                "formatted_line": formatted_line,
            }
        )

    # Determine overall call AntiFraud category from chronological legs (last decided verdict wins)
    any_call_released = any(_tx_indicates_call_release(t) for t in eval_txs) or bool(rej_srv)
    decided_txs = [
        t
        for t in eval_txs
        if str(t.get("reply_status") or "").strip().lower() in ("accept", "reject", "response")
    ]
    if decided_txs:
        last_tx = decided_txs[-1]
        last_status = str(last_tx.get("reply_status") or "").strip().lower()
        if last_status == "reject":
            last_released = _tx_indicates_call_release(last_tx) or any_call_released
            category = AF_CATEGORY_BLOCKED if last_released else AF_CATEGORY_REJECT_IGNORED
        else:
            category = AF_CATEGORY_PASSED
    else:
        statuses = {str(t.get("reply_status") or "").strip().lower() for t in eval_txs}
        any_exhausted = any(bool(t.get("retries_exhausted")) for t in eval_txs)
        if "timeout" in statuses or any_exhausted:
            category = AF_CATEGORY_RELEASED_NO_REPLY if any_call_released else AF_CATEGORY_NO_REPLY
        elif "error" in statuses:
            category = AF_CATEGORY_ERROR
        else:
            category = AF_CATEGORY_PENDING

    # Determine exchange attempt status (`С первой попытки` / `Повтор` / `Нет ответа` / `Не тип number`)
    has_foreign_type = any(
        (rt := str(t.get("request_type") or "").strip().lower()) != ""
        and rt not in ("number", "accounting")
        for t in eval_txs
    )
    retried = len(eval_txs) > 1 or len(expanded_attempts) > 1

    if category == AF_CATEGORY_NONE:
        exchange_status: str | None = None
    elif has_foreign_type:
        exchange_status = AF_EXCHANGE_WRONG_TYPE
    elif category in (AF_CATEGORY_NO_REPLY, AF_CATEGORY_RELEASED_NO_REPLY) and not retried:
        exchange_status = AF_EXCHANGE_NO_ANSWER
    elif retried:
        exchange_status = AF_EXCHANGE_RETRY
    elif category in (AF_CATEGORY_PASSED, AF_CATEGORY_BLOCKED, AF_CATEGORY_REJECT_IGNORED):
        exchange_status = AF_EXCHANGE_FIRST_TRY
    else:
        exchange_status = AF_EXCHANGE_NO_ANSWER if category == AF_CATEGORY_ERROR else None

    return {
        "category": category,
        "exchange_status": exchange_status,
        "delays": {
            "dev": ", ".join(delays_by_role["dev"]) or None,
            "prod": ", ".join(delays_by_role["prod"]) or None,
            "parking": ", ".join(delays_by_role["parking"]) or None,
        },
        "servers": server_rows,
    }


def map_antifraud_reply_to_cdr_status(reply_status: str | None) -> str:
    """Convert raw single `reply_status` to concise Russian verdict label in `cdr_details`."""
    low = (reply_status or "").strip().lower()
    if low in ("accept", "response"):
        return AF_CATEGORY_PASSED
    if low == "reject":
        return AF_CATEGORY_BLOCKED
    if low == "timeout":
        return AF_CATEGORY_NO_REPLY
    if low in ("error", "fail", "failed"):
        return AF_CATEGORY_ERROR
    if low == "pending":
        return AF_CATEGORY_PENDING
    return AF_CATEGORY_NONE
