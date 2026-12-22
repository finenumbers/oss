from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, Mapping, Sequence

from app.core.block_contract import ColumnSpec, ColumnType

SmgParserKind = Literal["text", "timestamp", "smallint", "int"]

_SMALLINT_MIN = -32_768
_SMALLINT_MAX = 32_767
_INT_MIN = -2_147_483_648
_INT_MAX = 2_147_483_647

_ZERO_TIMESTAMPS: frozenset[str] = frozenset(
    {
        "00:00:00",
        "00.00.00 00:00:00",
        "00.00.0000 00:00:00",
        "0000-00-00 00:00:00",
        "0000-00-00t00:00:00",
        "null",
        "none",
        "-",
    }
)

# Unmodified wall-clock datetime regexes (captures YYYY, MM, DD, HH, MI, SS verbatim — NEVER converts TZ)
_DT_YMD_HMS_RE = re.compile(
    r"^\s*(\d{4})[-/.](\d{2})[-/.](\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\s*$"
)
_DT_DMY_HMS_RE = re.compile(
    r"^\s*(\d{2})\.(\d{2})\.(\d{4})[T ](\d{2}):(\d{2}):(\d{2})(?:\.\d+)?\s*$"
)
_DT_COMPACT_14_RE = re.compile(r"^\s*(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})\s*$")
_DT_YMD_ONLY_RE = re.compile(r"^\s*(\d{4})[-/.](\d{2})[-/.](\d{2})\s*$")
_DT_DMY_ONLY_RE = re.compile(r"^\s*(\d{2})\.(\d{2})\.(\d{4})\s*$")

_BANNER_TS_RE = re.compile(r"File started at\s*['\"]?(\d{14})['\"]?", re.IGNORECASE)
_FILENAME_TS_RE = re.compile(r"(20\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})")


@dataclass(frozen=True, slots=True)
class SmgCdrFieldSpec:
    key: str
    csv_header: str
    parser: SmgParserKind
    col_type: ColumnType
    width: int
    min_width: int = 85
    format: str | None = None

    def to_column_spec(self) -> ColumnSpec:
        align = "right" if self.col_type == "integer" else None
        return ColumnSpec(
            key=self.key,
            label=self.csv_header,
            type=self.col_type,
            width=self.width,
            min_width=self.min_width,
            align=align,
            format=self.format,
        )


# Exact 52 canonical columns exported by Eltex SMG-1016M (ECSS-10), in native export order 1..52.
# Older/50-column SMG configs omit the last 2 columns (`Time in queue`, `Redirection type`),
# which cleanly store as NULL.
SMG_CDR_FIELDS: tuple[SmgCdrFieldSpec, ...] = (
    SmgCdrFieldSpec("device_sign", "Device Sign", "text", "enum", 120, 95, "mono"),
    SmgCdrFieldSpec("setup_time", "Setup time", "timestamp", "datetime", 155, 140, "mono"),
    SmgCdrFieldSpec("connect_time", "Connect time", "timestamp", "datetime", 155, 140, "mono"),
    SmgCdrFieldSpec("disconnect_time", "Disconnect time", "timestamp", "datetime", 155, 140, "mono"),
    SmgCdrFieldSpec("duration", "Duration", "int", "integer", 95, 80),
    SmgCdrFieldSpec("release_cause", "Release cause", "int", "integer", 115, 90),
    SmgCdrFieldSpec("call_release_info", "Call release info", "text", "enum", 145, 110),
    SmgCdrFieldSpec("incoming_ip_address", "Incoming IP-address", "text", "text", 150, 120, "mono"),
    SmgCdrFieldSpec("incoming_type", "Incoming type", "text", "enum", 120, 95),
    SmgCdrFieldSpec("incoming_description", "Incoming description", "text", "text", 215, 140),
    SmgCdrFieldSpec("outgoing_ip_address", "Outgoing IP-address", "text", "text", 150, 120, "mono"),
    SmgCdrFieldSpec("outgoing_type", "Outgoing type", "text", "enum", 120, 95),
    SmgCdrFieldSpec("outgoing_description", "Outgoing description", "text", "text", 215, 140),
    SmgCdrFieldSpec("incoming_cgpn", "Incoming CgPN", "text", "text", 135, 105, "mono"),
    SmgCdrFieldSpec("outgoing_cgpn", "Outgoing CgPN", "text", "text", 135, 105, "mono_bold"),
    SmgCdrFieldSpec("incoming_cdpn", "Incoming CdPN", "text", "text", 135, 105, "mono"),
    SmgCdrFieldSpec("outgoing_cdpn", "Outgoing CdPN", "text", "text", 135, 105, "mono_bold"),
    SmgCdrFieldSpec("redirecting_mark", "Redirecting mark", "text", "enum", 130, 100),
    SmgCdrFieldSpec("pickup_mark", "Pickup mark", "text", "enum", 110, 90),
    SmgCdrFieldSpec("release_side_mark", "Release side mark", "text", "enum", 135, 100),
    SmgCdrFieldSpec("incoming_ss7_cic", "Incoming SS7 CIC", "int", "integer", 135, 100),
    SmgCdrFieldSpec("incoming_sip_call_id", "Incoming SIP Call-ID", "text", "text", 270, 160, "mono"),
    SmgCdrFieldSpec("outgoing_ss7_cic", "Outgoing SS7 CIC", "int", "integer", 135, 100),
    SmgCdrFieldSpec("outgoing_sip_call_id", "Outgoing SIP Call-ID", "text", "text", 270, 160, "mono"),
    SmgCdrFieldSpec("incoming_ss7_category", "Incoming SS7 category", "smallint", "integer", 160, 110),
    SmgCdrFieldSpec(
        "incoming_cpc_rus",
        "Incoming Calling party category (RUS)",
        "smallint",
        "integer",
        215,
        130,
    ),
    SmgCdrFieldSpec("outgoing_ss7_category", "Outgoing SS7 category", "smallint", "integer", 160, 110),
    SmgCdrFieldSpec(
        "outgoing_cpc_rus",
        "Outgoing Calling party category (RUS)",
        "smallint",
        "integer",
        215,
        130,
    ),
    SmgCdrFieldSpec("incoming_e1_stream", "Incoming E1 stream", "smallint", "integer", 145, 105),
    SmgCdrFieldSpec("incoming_e1_channel", "Incoming E1 channel", "smallint", "integer", 150, 105),
    SmgCdrFieldSpec("outgoing_e1_stream", "Outgoing E1 stream", "smallint", "integer", 145, 105),
    SmgCdrFieldSpec("outgoing_e1_channel", "Outgoing E1 channel", "smallint", "integer", 150, 105),
    SmgCdrFieldSpec("sequence_number", "Sequence number", "text", "text", 185, 145, "mono"),
    SmgCdrFieldSpec(
        "incoming_redirecting_number",
        "Incoming redirecting number",
        "text",
        "text",
        180,
        130,
        "mono",
    ),
    SmgCdrFieldSpec(
        "outgoing_redirecting_number",
        "Outgoing redirecting number",
        "text",
        "text",
        180,
        130,
        "mono",
    ),
    SmgCdrFieldSpec(
        "radius_acct_session_id",
        "RADIUS Accounting-Session-Id",
        "text",
        "text",
        265,
        170,
        "mono",
    ),
    SmgCdrFieldSpec("global_callref", "Global Callref", "text", "text", 150, 110, "mono"),
    SmgCdrFieldSpec("incoming_numplan", "Incoming numplan", "smallint", "integer", 140, 100),
    SmgCdrFieldSpec("outgoing_numplan", "Outgoing numplan", "smallint", "integer", 140, 100),
    SmgCdrFieldSpec("unique_tag_id", "UniqueTag identifier", "text", "text", 265, 170, "mono"),
    SmgCdrFieldSpec("calling_nai", "Calling NAI", "smallint", "integer", 105, 85),
    SmgCdrFieldSpec("called_nai", "Called NAI", "smallint", "integer", 105, 85),
    SmgCdrFieldSpec(
        "incoming_redirecting_nai",
        "Incoming redirecting NAI",
        "smallint",
        "integer",
        175,
        115,
    ),
    SmgCdrFieldSpec(
        "outgoing_redirecting_nai",
        "Outgoing redirecting NAI",
        "smallint",
        "integer",
        175,
        115,
    ),
    SmgCdrFieldSpec("call_transfer_mark", "Call transfer mark", "text", "enum", 140, 105),
    SmgCdrFieldSpec("call_record_path", "Call record path", "text", "text", 180, 120, "mono"),
    SmgCdrFieldSpec("ivr_call_record_path", "IVR call record path", "text", "text", 180, 120, "mono"),
    SmgCdrFieldSpec(
        "rejecting_radius_server",
        "Rejecting RADIUS server address",
        "text",
        "text",
        215,
        135,
        "mono",
    ),
    SmgCdrFieldSpec("calling_nai_original", "Calling NAI original", "smallint", "integer", 150, 105),
    SmgCdrFieldSpec("called_nai_original", "Called NAI original", "smallint", "integer", 150, 105),
    SmgCdrFieldSpec("time_in_queue", "Time in queue", "int", "integer", 120, 90),
    SmgCdrFieldSpec("redirection_type", "Redirection type", "text", "enum", 135, 100),
)

assert len(SMG_CDR_FIELDS) == 52

SMG_CDR_FIELD_KEYS: tuple[str, ...] = tuple(f.key for f in SMG_CDR_FIELDS)
SMG_CDR_FIELD_MAP: Mapping[str, SmgCdrFieldSpec] = {f.key: f for f in SMG_CDR_FIELDS}
SMG_CDR_CANONICAL_COLUMNS: tuple[ColumnSpec, ...] = tuple(f.to_column_spec() for f in SMG_CDR_FIELDS)

# Normalized CSV header -> canonical column key
_HEADER_KEY_BY_NORM: dict[str, str] = {}
for _spec in SMG_CDR_FIELDS:
    _norm_header = " ".join(_spec.csv_header.strip().lower().split())
    _HEADER_KEY_BY_NORM[_norm_header] = _spec.key
    _HEADER_KEY_BY_NORM[_spec.key] = _spec.key

SMG_CDR_COPY_COLUMNS: tuple[str, ...] = (
    "file_id",
    "source_marker",
    "source_node_name",
    "source_address",
    "source_timezone",
    "call_time",
    "record_uid",
    "source_file",
    "line_no",
    *SMG_CDR_FIELD_KEYS,
    "extra_fields",
)


_MIN_CDR_YEAR = 2000
_MAX_CDR_YEAR = 2100


def _checked_wall_clock(
    year: int,
    month: int,
    day: int,
    hour: int = 0,
    minute: int = 0,
    second: int = 0,
) -> datetime | None:
    if year < _MIN_CDR_YEAR or year > _MAX_CDR_YEAR:
        return None
    try:
        return datetime(year, month, day, hour, minute, second)
    except ValueError:
        return None


def parse_unmodified_wall_clock(raw: str | None) -> datetime | None:
    """Parse an SMG CDR date/time string strictly into a naive `datetime` without any timezone shift."""
    if raw is None:
        return None
    s = raw.strip()
    if not s or s.lower() in _ZERO_TIMESTAMPS:
        return None

    m = _DT_YMD_HMS_RE.match(s)
    if m:
        return _checked_wall_clock(
            int(m.group(1)),
            int(m.group(2)),
            int(m.group(3)),
            int(m.group(4)),
            int(m.group(5)),
            int(m.group(6)),
        )

    m = _DT_DMY_HMS_RE.match(s)
    if m:
        return _checked_wall_clock(
            int(m.group(3)),
            int(m.group(2)),
            int(m.group(1)),
            int(m.group(4)),
            int(m.group(5)),
            int(m.group(6)),
        )

    m = _DT_COMPACT_14_RE.match(s)
    if m:
        return _checked_wall_clock(
            int(m.group(1)),
            int(m.group(2)),
            int(m.group(3)),
            int(m.group(4)),
            int(m.group(5)),
            int(m.group(6)),
        )

    m = _DT_YMD_ONLY_RE.match(s)
    if m:
        return _checked_wall_clock(int(m.group(1)), int(m.group(2)), int(m.group(3)))

    m = _DT_DMY_ONLY_RE.match(s)
    if m:
        return _checked_wall_clock(int(m.group(3)), int(m.group(2)), int(m.group(1)))

    return None


def parse_smg_cdr_int(raw: str | None, *, field: str, min_val: int, max_val: int) -> int | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text or text == "-":
        return None
    try:
        val = int(text)
    except ValueError as exc:
        raise ValueError(f"Поле SMG {field!r} ожидает целое число, получено {raw!r}") from exc
    if val < min_val or val > max_val:
        raise ValueError(f"Поле SMG {field!r}: значение {val} вне диапазона [{min_val}, {max_val}]")
    return val


def fallback_smg_timestamp(
    *,
    file_header_line: str | None,
    filename: str,
    received_naive: datetime,
) -> datetime:
    """Derive a fallback wall-clock naive timestamp from the SMG file banner or filename."""
    if file_header_line:
        m = _BANNER_TS_RE.search(file_header_line)
        if m:
            parsed = parse_unmodified_wall_clock(m.group(1))
            if parsed is not None:
                return parsed
    m = _FILENAME_TS_RE.search(filename)
    if m:
        parsed = _checked_wall_clock(
            int(m.group(1)),
            int(m.group(2)),
            int(m.group(3)),
            int(m.group(4)),
            int(m.group(5)),
            int(m.group(6)),
        )
        if parsed is not None:
            return parsed
    naive = received_naive.replace(tzinfo=None)
    if _MIN_CDR_YEAR <= naive.year <= _MAX_CDR_YEAR:
        return naive
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def map_smg_csv_headers_to_schema(
    headers: Sequence[str],
) -> tuple[dict[int, str], list[tuple[int, str]]]:
    """Partition SMG CSV headers into canonical column indices and extra overflow headers."""
    header_to_canonical: dict[int, str] = {}
    extra_indices: list[tuple[int, str]] = []
    seen_canonical: set[str] = set()
    for idx, hdr in enumerate(headers):
        norm = " ".join(hdr.strip().lower().split())
        canonical = _HEADER_KEY_BY_NORM.get(norm)
        if canonical is not None and canonical not in seen_canonical:
            header_to_canonical[idx] = canonical
            seen_canonical.add(canonical)
        else:
            extra_indices.append((idx, hdr))
    return header_to_canonical, extra_indices


def build_smg_record_uid(
    *,
    sequence_number: str | None,
    unique_tag_id: str | None,
    filename: str,
    line_no: int,
) -> str:
    """Build a deterministic per-gateway deduplication key for an SMG CDR row."""
    seq = (sequence_number or "").strip()
    tag = (unique_tag_id or "").strip()
    if seq and tag:
        return f"{seq}|{tag}"
    if seq:
        return f"seq:{seq}"
    if tag:
        return f"tag:{tag}"
    return f"file:{filename}:{line_no}"


def coerce_smg_cdr_row(
    *,
    file_id: int,
    source_marker: str,
    source_node_name: str,
    source_address: str,
    source_timezone: str,
    filename: str,
    line_no: int,
    cells: Sequence[str | None],
    header_to_canonical: Mapping[int, str],
    extra_indices: Sequence[tuple[int, str]],
    fallback_dt: datetime,
) -> tuple[datetime, tuple[Any, ...]]:
    """Coerce one raw SMG CSV row into a typed tuple matching `SMG_CDR_COPY_COLUMNS`."""
    present_by_key: dict[str, str | None] = {}
    for col_idx, canonical_key in header_to_canonical.items():
        present_by_key[canonical_key] = cells[col_idx] if col_idx < len(cells) else None

    typed_values: dict[str, Any] = {}
    for spec in SMG_CDR_FIELDS:
        raw_val = present_by_key.get(spec.key)
        if spec.parser == "text":
            typed_values[spec.key] = raw_val
        elif spec.parser == "timestamp":
            typed_values[spec.key] = parse_unmodified_wall_clock(raw_val)
        elif spec.parser == "smallint":
            typed_values[spec.key] = parse_smg_cdr_int(
                raw_val, field=spec.key, min_val=_SMALLINT_MIN, max_val=_SMALLINT_MAX
            )
        elif spec.parser == "int":
            typed_values[spec.key] = parse_smg_cdr_int(
                raw_val, field=spec.key, min_val=_INT_MIN, max_val=_INT_MAX
            )

    if not typed_values.get("device_sign"):
        typed_values["device_sign"] = source_marker

    # Strictly unmodified gateway wall-clock time for partitioning & month scope
    call_time: datetime = (
        typed_values.get("setup_time")
        or typed_values.get("connect_time")
        or typed_values.get("disconnect_time")
        or fallback_dt
    )

    record_uid = build_smg_record_uid(
        sequence_number=typed_values.get("sequence_number"),
        unique_tag_id=typed_values.get("unique_tag_id"),
        filename=filename,
        line_no=line_no,
    )

    extra_dict: dict[str, str] = {}
    for col_idx, header_name in extra_indices:
        val = cells[col_idx] if col_idx < len(cells) else None
        if val is not None:
            extra_dict[header_name] = val
    extra_json = json.dumps(extra_dict, ensure_ascii=False) if extra_dict else None

    record = (
        file_id,
        source_marker,
        source_node_name,
        source_address,
        source_timezone,
        call_time,
        record_uid,
        filename,
        line_no,
        *(typed_values[k] for k in SMG_CDR_FIELD_KEYS),
        extra_json,
    )
    return call_time, record
