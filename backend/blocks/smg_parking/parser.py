from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping

UNKNOWN_SMG_NODE_LABEL = "Неизвестный"

_MONTH_MAP: dict[str, int] = {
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

# Example FreeRADIUS detail header: "Sun Dec 27 06:29:29 2026"
_CTIME_HEADER_RE = re.compile(
    r"^[A-Za-z]{3}\s+([A-Za-z]{3})\s+(\d{1,2})\s+(\d{2}):(\d{2}):(\d{2})\s+(\d{4})$"
)

_AVPAIR_KEYS = frozenset({"cisco-avpair", "eltex-avpair"})


@dataclass(frozen=True, slots=True)
class SmgSourceMatch:
    node_name: str
    source_marker: str
    timezone: str


@dataclass(frozen=True, slots=True)
class ParsedParkingPacket:
    packet_time_utc: datetime | None
    packet_type: str | None
    src_ip: str | None
    dst_ip: str | None
    src_port: int | None
    dst_port: int | None
    user_name: str | None
    calling_station_id: str | None
    called_station_id: str | None
    src_number_in: str | None
    dst_number_in: str | None
    src_number_out: str | None
    dst_number_out: str | None
    in_trunk: str | None
    out_trunk: str | None
    remote_id: str | None
    call_origin: str | None
    call_type: str | None
    request_type: str | None
    nas_ip_address: str | None
    nas_port: str | None
    nas_port_type: str | None
    framed_ip_address: str | None
    acct_session_id: str | None
    h323_conf_id: str | None
    h323_gw_id: str | None
    h323_gw_address: str | None
    eltex_avpair: str | None
    unix_timestamp: int | None
    attributes: tuple[dict[str, str], ...]
    raw_packet: str


def decode_parking_text(raw: bytes) -> str:
    """Decode raw FreeRADIUS detail bytes verbatim (UTF-8 first, CP1251 fallback)."""
    cleaned = raw.replace(b"\x00", b"").replace(b"\r\n", b"\n").replace(b"\r", b"\n").rstrip(b"\n")
    if not cleaned:
        return ""
    try:
        return cleaned.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return cleaned.decode("cp1251")
        except UnicodeDecodeError:
            return cleaned.decode("utf-8", errors="replace")


def normalize_ip_str(value: str | None) -> str | None:
    """Normalize an IP/host value for reliable matching against `block_smg_cdr.sources.address`."""
    if value is None:
        return None
    s = value.strip()
    if not s:
        return None
    if s.lower().startswith("::ffff:"):
        s = s[7:].strip()
    return s.lower() or None


def _unquote_radius_value(raw_val: str) -> str:
    s = raw_val.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        return inner.replace('\\"', '"').replace("\\\\", "\\")
    return s


def _parse_int(raw_val: str | None) -> int | None:
    if raw_val is None:
        return None
    s = raw_val.strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        return None


def parse_detail_header_utc(line: str) -> datetime | None:
    """Parse a FreeRADIUS detail ctime UTC header line (locale-independent)."""
    m = _CTIME_HEADER_RE.match(line.strip())
    if not m:
        return None
    mon = _MONTH_MAP.get(m.group(1).lower())
    if mon is None:
        return None
    try:
        return datetime(
            int(m.group(6)),
            mon,
            int(m.group(2)),
            int(m.group(3)),
            int(m.group(4)),
            int(m.group(5)),
            tzinfo=timezone.utc,
        )
    except ValueError:
        return None


def extract_complete_parking_packets(
    raw_bytes: bytes,
    *,
    start_offset: int,
    max_bytes: int,
) -> tuple[list[tuple[int, str]], int]:
    """Split an SFTP byte delta into complete FreeRADIUS `detail` packet blocks.

    FreeRADIUS `rlm_detail` terminates every multi-line packet with a blank line (`\\n\\n`).
    Any trailing partial block without its terminating blank line is left unread so the next
    sync tick reads it atomically once FreeRADIUS finishes flushing it.
    """
    if not raw_bytes:
        return [], start_offset

    packets: list[tuple[int, str]] = []
    consumed_end_pos = 0
    cur_block_start: int | None = None
    cur_block_lines: list[bytes] = []

    pos = 0
    for raw_line in raw_bytes.splitlines(keepends=True):
        line_len = len(raw_line)
        line_end = pos + line_len
        if not raw_line.endswith(b"\n"):
            # Incomplete trailing line — stop and wait for next tick
            break

        stripped = raw_line.rstrip(b"\r\n\x00")
        if not stripped.strip():
            if cur_block_lines and cur_block_start is not None:
                text = decode_parking_text(b"".join(cur_block_lines))
                if text:
                    packets.append((start_offset + cur_block_start, text))
                cur_block_start = None
                cur_block_lines = []
            consumed_end_pos = line_end
        else:
            if cur_block_start is None:
                cur_block_start = pos
            cur_block_lines.append(raw_line)

        pos = line_end

    # Safety valve: prevent cursor deadlock if a malformed single chunk reaches max_bytes
    # without any blank-line separator.
    if not packets and consumed_end_pos == 0 and len(raw_bytes) >= max_bytes:
        last_nl = raw_bytes.rfind(b"\n")
        flush_end = last_nl + 1 if last_nl != -1 else len(raw_bytes)
        text = decode_parking_text(raw_bytes[:flush_end])
        if text:
            packets.append((start_offset, text))
        consumed_end_pos = flush_end

    return packets, start_offset + consumed_end_pos


def parse_parking_packet(
    raw_packet: str,
    *,
    fallback_time_utc: datetime | None = None,
) -> ParsedParkingPacket:
    """Parse one complete FreeRADIUS `detail` packet block into structured fields and ordered attributes."""
    normalized_raw = raw_packet.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    lines = normalized_raw.split("\n") if normalized_raw else []

    header_dt: datetime | None = None
    attributes: list[dict[str, str]] = []
    scalar_attrs: dict[str, str] = {}
    cisco_avpairs: dict[str, str] = {}
    eltex_avpairs: list[str] = []

    for idx, line in enumerate(lines):
        if not line.strip():
            continue
        is_indented = line[0] in (" ", "\t")
        if idx == 0 and not is_indented:
            parsed_hdr = parse_detail_header_utc(line)
            if parsed_hdr is not None:
                header_dt = parsed_hdr
                continue

        if "=" not in line:
            continue
        raw_key, raw_val = line.split("=", 1)
        key = raw_key.strip()
        if not key:
            continue
        val = _unquote_radius_value(raw_val)
        key_low = key.lower()

        attr_item: dict[str, str] = {"key": key, "value": val}
        if key_low in _AVPAIR_KEYS and "=" in val:
            av_k, av_v = val.split("=", 1)
            av_k_clean = av_k.strip()
            av_v_clean = av_v.strip()
            attr_item["avpair_key"] = av_k_clean
            attr_item["avpair_value"] = av_v_clean
            if key_low == "cisco-avpair":
                cisco_avpairs[av_k_clean.lower()] = av_v_clean
            elif key_low == "eltex-avpair":
                eltex_avpairs.append(val)
        elif key_low == "eltex-avpair":
            eltex_avpairs.append(val)
        else:
            scalar_attrs[key_low] = val

        attributes.append(attr_item)

    unix_ts = _parse_int(scalar_attrs.get("timestamp"))
    packet_time_utc: datetime | None = None
    if unix_ts is not None and unix_ts > 0:
        try:
            packet_time_utc = datetime.fromtimestamp(unix_ts, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            packet_time_utc = None
    if packet_time_utc is None:
        packet_time_utc = header_dt or fallback_time_utc

    def _clean(val: str | None) -> str | None:
        if val is None:
            return None
        s = val.strip()
        return s or None

    return ParsedParkingPacket(
        packet_time_utc=packet_time_utc,
        packet_type=_clean(scalar_attrs.get("packet-type")),
        src_ip=_clean(scalar_attrs.get("packet-src-ip-address")),
        dst_ip=_clean(scalar_attrs.get("packet-dst-ip-address")),
        src_port=_parse_int(scalar_attrs.get("packet-src-port")),
        dst_port=_parse_int(scalar_attrs.get("packet-dst-port")),
        user_name=_clean(scalar_attrs.get("user-name")),
        calling_station_id=_clean(scalar_attrs.get("calling-station-id")),
        called_station_id=_clean(scalar_attrs.get("called-station-id")),
        src_number_in=_clean(cisco_avpairs.get("xpgk-src-number-in")),
        dst_number_in=_clean(cisco_avpairs.get("xpgk-dst-number-in")),
        src_number_out=_clean(cisco_avpairs.get("xpgk-src-number-out")),
        dst_number_out=_clean(cisco_avpairs.get("xpgk-dst-number-out")),
        in_trunk=_clean(cisco_avpairs.get("in-trunkgroup-label")),
        out_trunk=_clean(cisco_avpairs.get("out-trunkgroup-label")),
        remote_id=_clean(cisco_avpairs.get("h323-remote-id")),
        call_origin=_clean(scalar_attrs.get("h323-call-origin")),
        call_type=_clean(scalar_attrs.get("h323-call-type")),
        request_type=_clean(cisco_avpairs.get("xpgk-request-type")),
        nas_ip_address=_clean(scalar_attrs.get("nas-ip-address")),
        nas_port=_clean(scalar_attrs.get("nas-port")),
        nas_port_type=_clean(scalar_attrs.get("nas-port-type")),
        framed_ip_address=_clean(scalar_attrs.get("framed-ip-address")),
        acct_session_id=_clean(scalar_attrs.get("acct-session-id")),
        h323_conf_id=_clean(scalar_attrs.get("h323-conf-id")),
        h323_gw_id=_clean(scalar_attrs.get("h323-gw-id")),
        h323_gw_address=_clean(cisco_avpairs.get("h323-gw-address")),
        eltex_avpair=", ".join(eltex_avpairs) if eltex_avpairs else None,
        unix_timestamp=unix_ts,
        attributes=tuple(attributes),
        raw_packet=normalized_raw,
    )


def resolve_smg_node_for_packet(
    pkt: ParsedParkingPacket,
    sources_by_ip: Mapping[str, SmgSourceMatch],
) -> tuple[str, str | None, str | None]:
    """Match a Parking RADIUS packet to a configured SMG-1016M gateway by IP address."""
    for candidate in (pkt.src_ip, pkt.nas_ip_address, pkt.h323_gw_address, pkt.h323_gw_id):
        norm = normalize_ip_str(candidate)
        if norm and norm in sources_by_ip:
            match = sources_by_ip[norm]
            return match.node_name, match.source_marker, match.timezone
    return UNKNOWN_SMG_NODE_LABEL, None, None
