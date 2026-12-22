from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, Mapping, Sequence

from app.core.block_contract import ColumnSpec, ColumnType

ParserKind = Literal["text", "timestamp", "smallint", "int", "bigint", "bool", "bool_flag"]

_SMALLINT_MIN = -32_768
_SMALLINT_MAX = 32_767
_INT_MIN = -2_147_483_648
_INT_MAX = 2_147_483_647
_BIGINT_MIN = -(1 << 63)
_BIGINT_MAX = (1 << 63) - 1

_ZERO_TIMESTAMPS: frozenset[str] = frozenset(
    {
        "00:00:00",
        "00.00.00 00:00:00",
        "00.00.0000 00:00:00",
        "0000-00-00 00:00:00",
        "0000-00-00t00:00:00",
        "null",
        "none",
    }
)

_TIMESTAMP_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%d.%m.%Y %H:%M:%S",
)

_FILENAME_TS_RE = re.compile(r"(\d{8})_(\d{6})")


@dataclass(frozen=True, slots=True)
class CdrFieldSpec:
    key: str
    parser: ParserKind
    col_type: ColumnType
    width: int
    min_width: int = 85
    format: str | None = None

    def to_column_spec(self) -> ColumnSpec:
        align = "right" if self.col_type == "integer" else ("center" if self.col_type == "boolean" else None)
        return ColumnSpec(
            key=self.key,
            label=self.key,
            type=self.col_type,
            width=self.width,
            min_width=self.min_width,
            align=align,
            format=self.format,
        )


# Exact 120 canonical columns exported by Satel RTU MTT 2.2 (order 1..120).
RTU_CDR_FIELDS: tuple[CdrFieldSpec, ...] = (
    CdrFieldSpec("cdr_id", "text", "text", 165, 145, "mono_bold"),
    CdrFieldSpec("cdr_date", "timestamp", "datetime", 150, 140, "mono"),
    CdrFieldSpec("in_ani", "text", "text", 125, 100, "mono"),
    CdrFieldSpec("in_dnis", "text", "text", 125, 100, "mono"),
    CdrFieldSpec("out_ani", "text", "text", 125, 100, "mono"),
    CdrFieldSpec("out_dnis", "text", "text", 125, 100, "mono"),
    CdrFieldSpec("bill_ani", "text", "text", 125, 100, "mono_bold"),
    CdrFieldSpec("bill_dnis", "text", "text", 125, 100, "mono_bold"),
    CdrFieldSpec("sig_node_name", "text", "enum", 120, 100),
    CdrFieldSpec("src_gatekeeper_address", "text", "text", 175, 130, "mono"),
    CdrFieldSpec("remote_src_sig_address", "text", "text", 175, 140, "mono"),
    CdrFieldSpec("remote_dst_sig_address", "text", "text", 175, 140, "mono"),
    CdrFieldSpec("remote_src_media_address", "text", "text", 180, 140, "mono"),
    CdrFieldSpec("remote_dst_media_address", "text", "text", 180, 140, "mono"),
    CdrFieldSpec("local_src_sig_address", "text", "text", 165, 135, "mono"),
    CdrFieldSpec("local_dst_sig_address", "text", "text", 165, 135, "mono"),
    CdrFieldSpec("local_src_media_address", "text", "text", 175, 140, "mono"),
    CdrFieldSpec("local_dst_media_address", "text", "text", 175, 140, "mono"),
    CdrFieldSpec("in_leg_proto", "text", "enum", 105, 85),
    CdrFieldSpec("out_leg_proto", "text", "enum", 110, 85),
    CdrFieldSpec("conf_id", "text", "text", 250, 180, "mono"),
    CdrFieldSpec("in_leg_call_id", "text", "text", 250, 180, "mono"),
    CdrFieldSpec("out_leg_call_id", "text", "text", 250, 180, "mono"),
    CdrFieldSpec("src_user", "text", "text", 125, 100, "mono"),
    CdrFieldSpec("dst_user", "text", "text", 125, 100, "mono"),
    CdrFieldSpec("radius_user", "text", "text", 125, 100, "mono"),
    CdrFieldSpec("src_name", "text", "text", 220, 140),
    CdrFieldSpec("dst_name", "text", "text", 220, 140),
    CdrFieldSpec("dp_name", "text", "text", 220, 140),
    CdrFieldSpec("elapsed_time", "int", "integer", 110, 90),
    CdrFieldSpec("setup_time", "timestamp", "datetime", 150, 140, "mono"),
    CdrFieldSpec("connect_time", "timestamp", "datetime", 150, 140, "mono"),
    CdrFieldSpec("disconnect_time", "timestamp", "datetime", 150, 140, "mono"),
    CdrFieldSpec("in_leg_codecs", "text", "text", 240, 140),
    CdrFieldSpec("out_leg_codecs", "text", "text", 240, 140),
    CdrFieldSpec("src_faststart_present", "bool", "boolean", 150, 100),
    CdrFieldSpec("dst_faststart_present", "bool", "boolean", 150, 100),
    CdrFieldSpec("src_tunneling_present", "bool", "boolean", 150, 100),
    CdrFieldSpec("dst_tunneling_present", "bool", "boolean", 150, 100),
    CdrFieldSpec("proxy_mode", "smallint", "integer", 105, 85),
    CdrFieldSpec("lar_fault_reason", "int", "integer", 130, 95),
    CdrFieldSpec("route_retries", "smallint", "integer", 110, 90),
    CdrFieldSpec("scd", "int", "integer", 85, 75),
    CdrFieldSpec("pdd", "int", "integer", 85, 75),
    CdrFieldSpec("media_group", "text", "text", 125, 95),
    CdrFieldSpec("src_media_bytes_in", "bigint", "integer", 145, 110),
    CdrFieldSpec("src_media_bytes_out", "bigint", "integer", 150, 110),
    CdrFieldSpec("dst_media_bytes_in", "bigint", "integer", 145, 110),
    CdrFieldSpec("dst_media_bytes_out", "bigint", "integer", 150, 110),
    CdrFieldSpec("src_media_packets", "int", "integer", 140, 105),
    CdrFieldSpec("dst_media_packets", "int", "integer", 140, 105),
    CdrFieldSpec("src_media_packets_late", "int", "integer", 160, 110),
    CdrFieldSpec("dst_media_packets_late", "int", "integer", 160, 110),
    CdrFieldSpec("src_media_packets_lost", "int", "integer", 160, 110),
    CdrFieldSpec("dst_media_packets_lost", "int", "integer", 160, 110),
    CdrFieldSpec("src_min_jitter_size", "int", "integer", 145, 105),
    CdrFieldSpec("src_max_jitter_size", "int", "integer", 145, 105),
    CdrFieldSpec("dst_min_jitter_size", "int", "integer", 145, 105),
    CdrFieldSpec("dst_max_jitter_size", "int", "integer", 145, 105),
    CdrFieldSpec("last_cdr", "bool_flag", "boolean", 95, 80),
    CdrFieldSpec("in_cpc", "int", "integer", 90, 75),
    CdrFieldSpec("out_cpc", "int", "integer", 90, 75),
    CdrFieldSpec("in_zone", "text", "enum", 100, 85),
    CdrFieldSpec("out_zone", "text", "enum", 100, 85),
    CdrFieldSpec("disconnect_initiator", "smallint", "integer", 145, 100),
    CdrFieldSpec("in_ani_type_of_number", "smallint", "integer", 160, 105),
    CdrFieldSpec("in_dnis_type_of_number", "smallint", "integer", 165, 105),
    CdrFieldSpec("out_ani_type_of_number", "smallint", "integer", 165, 105),
    CdrFieldSpec("out_dnis_type_of_number", "smallint", "integer", 170, 105),
    CdrFieldSpec("src_in_leg_conf_id", "text", "text", 250, 160, "mono"),
    CdrFieldSpec("src_in_leg_call_id", "text", "text", 280, 160, "mono"),
    CdrFieldSpec("src_out_leg_call_id", "text", "text", 250, 160, "mono"),
    CdrFieldSpec("in_orig_dnis", "text", "text", 125, 100, "mono"),
    CdrFieldSpec("out_orig_dnis", "text", "text", 130, 100, "mono"),
    CdrFieldSpec("record_type", "text", "enum", 110, 90),
    CdrFieldSpec("extradata", "text", "text", 150, 100),
    CdrFieldSpec("term_elapsed_time", "int", "integer", 140, 105),
    CdrFieldSpec("term_setup_time", "timestamp", "datetime", 150, 140, "mono"),
    CdrFieldSpec("term_connect_time", "timestamp", "datetime", 150, 140, "mono"),
    CdrFieldSpec("term_disconnect_time", "timestamp", "datetime", 155, 140, "mono"),
    CdrFieldSpec("term_scd", "int", "integer", 100, 80),
    CdrFieldSpec("term_pdd", "int", "integer", 100, 80),
    CdrFieldSpec("external_router", "text", "text", 140, 100),
    CdrFieldSpec("radius_group", "text", "text", 125, 95),
    CdrFieldSpec("in_ani_screening", "smallint", "integer", 135, 95),
    CdrFieldSpec("in_ani_presentation", "smallint", "integer", 150, 100),
    CdrFieldSpec("out_ani_screening", "smallint", "integer", 140, 95),
    CdrFieldSpec("out_ani_presentation", "smallint", "integer", 155, 100),
    CdrFieldSpec("outgoing_pulses", "int", "integer", 130, 95),
    CdrFieldSpec("incoming_pulses", "int", "integer", 130, 95),
    CdrFieldSpec("in_lrn", "text", "text", 120, 95, "mono"),
    CdrFieldSpec("retrieved_lrn", "text", "text", 125, 95, "mono"),
    CdrFieldSpec("lrn", "text", "text", 120, 95, "mono"),
    CdrFieldSpec("ext_lrn", "text", "text", 120, 95, "mono"),
    CdrFieldSpec("out_lrn", "text", "text", 120, 95, "mono"),
    CdrFieldSpec("lnp_server", "text", "text", 120, 95),
    CdrFieldSpec("in_leg_transport_proto", "smallint", "integer", 160, 105),
    CdrFieldSpec("out_leg_transport_proto", "smallint", "integer", 165, 105),
    CdrFieldSpec("sip_routing_group", "text", "text", 140, 100),
    CdrFieldSpec("looping_cycles", "smallint", "integer", 125, 95),
    CdrFieldSpec("auth_dnis", "text", "text", 120, 95, "mono"),
    CdrFieldSpec("ext_ani", "text", "text", 120, 95, "mono"),
    CdrFieldSpec("ext_dnis", "text", "text", 120, 95, "mono"),
    CdrFieldSpec("ext_sig_address", "text", "text", 165, 130, "mono"),
    CdrFieldSpec("in_partner_id", "text", "text", 120, 95, "mono"),
    CdrFieldSpec("out_partner_id", "text", "text", 125, 95, "mono"),
    CdrFieldSpec("disconnect_code_string", "text", "text", 230, 140),
    CdrFieldSpec("disconnect_code_success", "bool", "boolean", 170, 105),
    CdrFieldSpec("src_disconnect_codes_string", "text", "text", 240, 140),
    CdrFieldSpec("dst_disconnect_codes_string", "text", "text", 240, 140),
    CdrFieldSpec("in_orig_dnis_type_of_number", "smallint", "integer", 190, 110),
    CdrFieldSpec("out_orig_dnis_type_of_number", "smallint", "integer", 195, 110),
    CdrFieldSpec("in_encryption", "smallint", "integer", 115, 90),
    CdrFieldSpec("out_encryption", "smallint", "integer", 120, 90),
    CdrFieldSpec("ext_ani_type_of_number", "smallint", "integer", 165, 105),
    CdrFieldSpec("ext_dnis_type_of_number", "smallint", "integer", 170, 105),
    CdrFieldSpec("ext_orig_dnis_type_of_number", "smallint", "integer", 195, 110),
    CdrFieldSpec("src_disconnect_codes", "text", "text", 155, 110, "mono"),
    CdrFieldSpec("dst_disconnect_codes", "text", "text", 155, 110, "mono"),
    CdrFieldSpec("disconnect_code", "int", "integer", 130, 100),
)

assert len(RTU_CDR_FIELDS) == 120

RTU_CDR_FIELD_KEYS: tuple[str, ...] = tuple(f.key for f in RTU_CDR_FIELDS)
RTU_CDR_FIELD_MAP: Mapping[str, CdrFieldSpec] = {f.key: f for f in RTU_CDR_FIELDS}
RTU_CDR_CANONICAL_COLUMNS: tuple[ColumnSpec, ...] = tuple(f.to_column_spec() for f in RTU_CDR_FIELDS)
RTU_CDR_COPY_COLUMNS: tuple[str, ...] = ("file_id", "source_file", "line_no", *RTU_CDR_FIELD_KEYS, "extra_fields")


_MIN_CDR_YEAR = 2000
_MAX_CDR_YEAR = 2100


def _validate_rtu_utc_dt(dt: datetime) -> datetime | None:
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    if dt.year < _MIN_CDR_YEAR or dt.year > _MAX_CDR_YEAR:
        return None
    return dt


def parse_rtu_cdr_timestamp(raw: str | None) -> datetime | None:
    """Parse an RTU UTC timestamp into a naive UTC datetime (converting any explicit offset to UTC)."""
    if raw is None:
        return None
    text = raw.strip()
    if not text or text.lower() in _ZERO_TIMESTAMPS:
        return None
    cleaned = text[:-1] if text.endswith(("Z", "z")) else text
    for fmt in _TIMESTAMP_FORMATS:
        try:
            return _validate_rtu_utc_dt(datetime.strptime(cleaned, fmt))
        except ValueError:
            continue
    try:
        iso_text = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
        dt = datetime.fromisoformat(iso_text)
        return _validate_rtu_utc_dt(dt)
    except ValueError as exc:
        raise ValueError(f"Некорректный формат даты/времени RTU CDR: {raw!r}") from exc


def parse_rtu_cdr_int(raw: str | None, *, field: str, min_val: int, max_val: int) -> int | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        val = int(text)
    except ValueError as exc:
        raise ValueError(f"Поле {field!r} ожидает целое число, получено {raw!r}") from exc
    if val < min_val or val > max_val:
        raise ValueError(f"Поле {field!r}: значение {val} вне диапазона [{min_val}, {max_val}]")
    return val


def parse_rtu_cdr_bool(raw: str | None, *, field: str, empty_is_false: bool = False) -> bool | None:
    if raw is None or raw.strip() == "":
        return False if empty_is_false else None
    low = raw.strip().lower()
    if low in ("1", "true", "t", "yes"):
        return True
    if low in ("0", "false", "f", "no"):
        return False
    raise ValueError(f"Поле {field!r} ожидает булево значение (0/1), получено {raw!r}")


def fallback_timestamp_from_filename(filename: str) -> datetime:
    match = _FILENAME_TS_RE.search(filename)
    if match:
        try:
            parsed = _validate_rtu_utc_dt(
                datetime.strptime(f"{match.group(1)}_{match.group(2)}", "%Y%m%d_%H%M%S")
            )
            if parsed is not None:
                return parsed
        except ValueError:
            pass
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def coerce_rtu_cdr_row(
    *,
    file_id: int,
    filename: str,
    line_no: int,
    headers: Sequence[str],
    cells: Sequence[str | None],
    header_to_canonical: Mapping[int, str],
    extra_indices: Sequence[tuple[int, str]],
) -> tuple[datetime, tuple[Any, ...]]:
    """Coerce one raw CSV row into a typed tuple matching `RTU_CDR_COPY_COLUMNS`."""
    present_by_key: dict[str, str | None] = {}
    for col_idx, canonical_key in header_to_canonical.items():
        present_by_key[canonical_key] = cells[col_idx] if col_idx < len(cells) else None

    typed_values: dict[str, Any] = {}
    for spec in RTU_CDR_FIELDS:
        is_present = spec.key in present_by_key
        raw_val = present_by_key.get(spec.key)
        if spec.parser == "text":
            typed_values[spec.key] = raw_val
        elif spec.parser == "timestamp":
            typed_values[spec.key] = parse_rtu_cdr_timestamp(raw_val)
        elif spec.parser == "smallint":
            typed_values[spec.key] = parse_rtu_cdr_int(
                raw_val, field=spec.key, min_val=_SMALLINT_MIN, max_val=_SMALLINT_MAX
            )
        elif spec.parser == "int":
            typed_values[spec.key] = parse_rtu_cdr_int(
                raw_val, field=spec.key, min_val=_INT_MIN, max_val=_INT_MAX
            )
        elif spec.parser == "bigint":
            typed_values[spec.key] = parse_rtu_cdr_int(
                raw_val, field=spec.key, min_val=_BIGINT_MIN, max_val=_BIGINT_MAX
            )
        elif spec.parser == "bool":
            typed_values[spec.key] = parse_rtu_cdr_bool(raw_val, field=spec.key, empty_is_false=False)
        elif spec.parser == "bool_flag":
            # In RTU 2.2, `last_cdr` is "1" on the final routing attempt and "" on intermediate attempts.
            typed_values[spec.key] = (
                parse_rtu_cdr_bool(raw_val, field=spec.key, empty_is_false=True)
                if is_present
                else None
            )

    # Guarantee NOT NULL partition key (`cdr_date`) and dedup key (`cdr_id`)
    cdr_date: datetime | None = typed_values.get("cdr_date")
    if cdr_date is None:
        cdr_date = (
            typed_values.get("setup_time")
            or typed_values.get("disconnect_time")
            or typed_values.get("term_setup_time")
            or fallback_timestamp_from_filename(filename)
        )
        typed_values["cdr_date"] = cdr_date

    if not typed_values.get("cdr_id"):
        typed_values["cdr_id"] = f"{filename}:{line_no}"

    extra_dict: dict[str, str] = {}
    for col_idx, header_name in extra_indices:
        val = cells[col_idx] if col_idx < len(cells) else None
        if val is not None:
            extra_dict[header_name] = val
    extra_json = json.dumps(extra_dict, ensure_ascii=False) if extra_dict else None

    record = (
        file_id,
        filename,
        line_no,
        *(typed_values[k] for k in RTU_CDR_FIELD_KEYS),
        extra_json,
    )
    return cdr_date, record
