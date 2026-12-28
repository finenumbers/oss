from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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

# Mask RADIUS shared secret on SMG trace line:
# `... Server[0]: 198.51.100.10:1812:MySharedSecret` -> `... Server[0]: 198.51.100.10:1812:***`
_RADIUS_SECRET_RE = re.compile(
    r"(Server\[\d+\]:\s*(?:\[[0-9a-fA-F:]+\]|[0-9.]+|[A-Za-z0-9.-]+):\d+):(\S+)"
)

# AntiFraud / RADIUS trace line patterns (observed on Eltex SMG-1016M ECSS-10 3.x)
_RADIUS_SEND_RE = re.compile(
    r"RADIUS\.\s+Send request\.\s+Port\s+(?P<port>\S+?)\.\s+"
    r"(?P<kind>Access|Accounting)\s+request\s+ID\[(?P<req_id>\d+)\]\.\s+"
    r"Group\[(?P<grp>-?\d+)\]\s+Server\[(?P<srv_idx>-?\d+)\]:\s*"
    r"(?P<srv_host>(?:\[[0-9a-fA-F:]+\]|[0-9.]+|[A-Za-z0-9.-]+)):(?P<srv_port>\d+)(?::\S+)?"
)

_RADIUS_ACCS_PREP_RE = re.compile(
    r"RADIUS\.\s+(?P<kind>Accs|Acct)-Request\.\s+Port\s+(?P<port>\S+?)\.\s+"
    r"cld\s+<(?P<cld>[^>]*)>,\s*clg\s+<(?P<clg>[^>]*)>"
)

_RADIUS_BLOCK_HDR_RE = re.compile(
    r"^--\s*RADIUS\.\s+(?P<kind>Accs|Acct)-(?P<dir>Request|Reply)\s+\[(?P<req_id>\d+)\]\s*--$"
)

_RADIUS_ATTR_RE = re.compile(
    r"^(?P<key>[A-Za-z0-9_.-]+)\s*=\s*'(?P<val>.*)'$"
)

_RADIUS_PROC_REPLY_RE = re.compile(
    r"RADIUS\.\s+Proc Reply\.\s+Port\s+(?P<port>\S+?)\.\s+"
    r"Request ID\s+\[(?P<req_id>\d+)\]\s+"
    r"(?P<kind>Accs|Acct)-Reply\s+\[(?P<status>[A-Za-z0-9_-]+)\]"
    r"(?:\.\s+Time\s+\[(?P<t1>\d+)(?::(?P<t2>\d+))?\])?"
)

_RADIUS_TIMEOUT_RE = re.compile(
    r"RADIUS\..*(?:Request ID\s*\[(?P<req_id>\d+)\].*(?:timeout|timed?\s*out|no\s+reply|unavail|failed|error)"
    r"|(?:timeout|timed?\s*out|no\s+reply|unavail).*Request ID\s*\[(?P<req_id2>\d+)\])",
    re.IGNORECASE,
)

_RADIUS_RELEASE_RE = re.compile(
    r"RADIUS\.\s+Call release\.\s+Port\s+(?P<port>\S+?)\.\s+"
    r"(?:(?:Access|Accounting)\s+request\s+ID\[(?P<req_id>\d+)\]\.\s+)?"
    r"Cause\s+'(?P<cause>[^']+)'(?:\s+RestrictOut\s+'(?P<restrict>[^']+)')?"
)

_RADIUS_RELEASE_LOCAL_RE = re.compile(
    r"Release local reason:\s*(?P<reason>RADIUS[^\r\n]*)",
    re.IGNORECASE,
)

_ACCESS_APPS: frozenset[str] = frozenset(
    {"webspp", "sshd", "dropbear", "login", "telnetd", "auth", "pam", "su", "sudo", "httpd", "nginx"}
)
_CONFIG_APPS: frozenset[str] = frozenset({"userlog", "cli", "cfglog", "config"})


def redact_syslog_secrets(text: str) -> str:
    """Mask plaintext RADIUS shared secrets logged by SMG-1016M on `Send request` lines."""
    if "Server[" not in text:
        return text
    return _RADIUS_SECRET_RE.sub(r"\1:***", text)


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
    """Decode raw UDP syslog bytes cleanly (UTF-8 first, CP1251 fallback, strip trailing CRLF/NUL)."""
    cleaned = data.rstrip(b"\r\n\x00")
    if not cleaned:
        return ""
    try:
        return cleaned.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return cleaned.decode("cp1251")
        except UnicodeDecodeError:
            return cleaned.decode("utf-8", errors="replace")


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

    safe_message = redact_syslog_secrets(message)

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
        message=safe_message,
        raw_line=text,
    )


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
    calling_station_id: str | None = None
    called_station_id: str | None = None
    in_trunk: str | None = None
    out_trunk: str | None = None
    reply_status: str = "pending"
    reply_time_ms: int | None = None
    reply_message: str | None = None
    release_cause: str | None = None
    request_attrs: list[dict[str, str]] = field(default_factory=list)
    reply_attrs: list[dict[str, str]] = field(default_factory=list)
    raw_lines: list[str] = field(default_factory=list)
    _mode: str = "idle"  # 'idle' | 'req_attrs' | 'rep_attrs'
    _last_activity_mono: float = field(default_factory=time.monotonic)
    _completed_mono: float | None = None

    def append_raw(self, raw_line: str) -> None:
        sanitized = redact_syslog_secrets(raw_line)
        if len(self.raw_lines) < 250:
            self.raw_lines.append(sanitized)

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
            or self.request_attrs
            or self.reply_attrs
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
        tx._last_activity_mono = time.monotonic()
        self._last_req_by_ctx[(node_key, call_ctx)] = req_id
        return tx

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

        # 1. Attribute lines when actively collecting a `-- RADIUS. Accs/Acct-Request/Reply [ID] --` block
        m_attr = _RADIUS_ATTR_RE.match(msg)
        if m_attr:
            req_id = self._last_req_by_ctx.get((node_key, ctx))
            if req_id is not None:
                tx = self._txs.get((node_key, ctx, req_id))
                if tx is not None and tx._mode in ("req_attrs", "rep_attrs"):
                    tx.add_attr(
                        "req" if tx._mode == "req_attrs" else "rep",
                        m_attr.group("key"),
                        m_attr.group("val"),
                    )
                    tx.append_raw(parsed.raw_line)
                    tx._last_activity_mono = time.monotonic()
                    return

        # Close attribute collection mode if a non-attribute line arrived for the active tx
        active_req_id = self._last_req_by_ctx.get((node_key, ctx))
        if active_req_id is not None:
            active_tx = self._txs.get((node_key, ctx, active_req_id))
            if active_tx is not None and active_tx._mode != "idle":
                active_tx._mode = "idle"

        # 2. Block header: `-- RADIUS. Accs-Request [140] --` / `-- RADIUS. Accs-Reply [140] --`
        m_hdr = _RADIUS_BLOCK_HDR_RE.match(msg)
        if m_hdr:
            req_id = m_hdr.group("req_id")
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

        # 3. `RADIUS. Send request. Port ... Access request ID[140]. Group[0] Server[0]: IP:PORT:SECRET`
        m_send = _RADIUS_SEND_RE.search(msg)
        if m_send:
            req_id = m_send.group("req_id")
            tx = self._get_or_create(
                node_key=node_key,
                source_marker=source_marker,
                remote_ip=remote_ip,
                call_ctx=ctx,
                req_id=req_id,
                parsed=parsed,
            )
            tx.port_name = m_send.group("port")
            tx.packet_kind = "accounting" if m_send.group("kind").lower() == "accounting" else "access"
            if tx.packet_kind == "accounting" and not tx.request_type:
                tx.request_type = "accounting"
            tx.radius_group = int(m_send.group("grp"))
            tx.radius_server_idx = int(m_send.group("srv_idx"))
            tx.radius_server = f"{m_send.group('srv_host')}:{m_send.group('srv_port')}"
            tx.append_raw(parsed.raw_line)
            return

        # 4. `RADIUS. Proc Reply. Port ... Request ID [140] Accs-Reply [accept|reject]. Time [300:300]`
        m_proc = _RADIUS_PROC_REPLY_RE.search(msg)
        if m_proc:
            req_id = m_proc.group("req_id")
            tx = self._get_or_create(
                node_key=node_key,
                source_marker=source_marker,
                remote_ip=remote_ip,
                call_ctx=ctx,
                req_id=req_id,
                parsed=parsed,
            )
            if not tx.port_name:
                tx.port_name = m_proc.group("port")
            if m_proc.group("kind").lower() == "acct":
                tx.packet_kind = "accounting"
            status_raw = m_proc.group("status").strip().lower()
            if status_raw in ("accept", "reject", "response", "timeout", "error"):
                tx.reply_status = status_raw
            else:
                tx.reply_status = status_raw or "error"
            if m_proc.group("t1"):
                tx.reply_time_ms = int(m_proc.group("t1"))
            tx.append_raw(parsed.raw_line)
            tx._completed_mono = time.monotonic()
            return

        # 5. `RADIUS. Call release. Port ... Access request ID[007]. Cause 'reject' RestrictOut 'no access'`
        m_rel = _RADIUS_RELEASE_RE.search(msg)
        if m_rel:
            req_id = m_rel.group("req_id") or self._last_req_by_ctx.get((node_key, ctx))
            if req_id is not None:
                tx = self._txs.get((node_key, ctx, req_id))
                if tx is not None:
                    parts = [m_rel.group("cause")]
                    if m_rel.group("restrict"):
                        parts.append(m_rel.group("restrict"))
                    clause = " / ".join(parts)
                    if not tx.release_cause:
                        tx.release_cause = clause
                    elif clause not in tx.release_cause:
                        tx.release_cause = f"{tx.release_cause}; {clause}"
                    tx.append_raw(parsed.raw_line)
                    tx._last_activity_mono = time.monotonic()
                    return

        # 6. `Release local reason: RADIUS reject`
        m_loc = _RADIUS_RELEASE_LOCAL_RE.search(msg)
        if m_loc:
            req_id = self._last_req_by_ctx.get((node_key, ctx))
            if req_id is not None:
                tx = self._txs.get((node_key, ctx, req_id))
                if tx is not None:
                    reason = m_loc.group("reason").strip()
                    if not tx.release_cause:
                        tx.release_cause = reason
                    elif reason not in tx.release_cause:
                        tx.release_cause = f"{tx.release_cause}; {reason}"
                    tx.append_raw(parsed.raw_line)
                    tx._last_activity_mono = time.monotonic()
                    return

        # 7. Timeout / server unavailable error
        m_to = _RADIUS_TIMEOUT_RE.search(msg)
        if m_to:
            req_id = m_to.group("req_id") or m_to.group("req_id2") or self._last_req_by_ctx.get((node_key, ctx))
            if req_id is not None:
                tx = self._txs.get((node_key, ctx, req_id))
                if tx is not None:
                    if tx.reply_status == "pending":
                        tx.reply_status = "timeout"
                    tx.append_raw(parsed.raw_line)
                    tx._completed_mono = time.monotonic()
                    return

        # 8. Capture concise RADIUS prep/context line if an active tx already exists for this call_ctx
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

    def drain_ready(self, *, force_all: bool = False) -> list[AntiFraudTransaction]:
        """Pop completed or timed-out transactions ready to be persisted into PostgreSQL."""
        now = time.monotonic()
        ready_keys: list[tuple[str, str, str]] = []
        for key, tx in self._txs.items():
            if force_all:
                ready_keys.append(key)
            elif tx._completed_mono is not None and (now - tx._completed_mono) >= self._completed_linger:
                ready_keys.append(key)
            elif (now - tx._last_activity_mono) >= self._pending_timeout:
                if tx.reply_status == "pending":
                    tx.reply_status = "timeout"
                ready_keys.append(key)

        result: list[AntiFraudTransaction] = []
        for key in ready_keys:
            tx = self._txs.pop(key, None)
            if tx is None:
                continue
            ctx_key = (key[0], key[1])
            if self._last_req_by_ctx.get(ctx_key) == key[2]:
                self._last_req_by_ctx.pop(ctx_key, None)
            if tx.is_meaningful():
                result.append(tx)
        return result


def map_antifraud_reply_to_cdr_status(reply_status: str | None) -> str:
    """Convert raw `reply_status` to concise Russian/standard badge label in `cdr_details`."""
    low = (reply_status or "").strip().lower()
    if low == "accept":
        return "Accept"
    if low == "reject":
        return "Reject"
    if low == "timeout":
        return "Timeout"
    if low == "response":
        return "Accept"
    if low in ("error", "fail", "failed"):
        return "Ошибка"
    if low == "pending":
        return "Запрос"
    return "Нет"
