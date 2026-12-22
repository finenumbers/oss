from __future__ import annotations

import itertools
import re
from pathlib import Path
from typing import Any

import asyncpg

from app.core.block_contract import (
    ActionSpec,
    AddParamFn,
    BlockDefinition,
    CollectorSpec,
    ColumnSpec,
    RowGapSpec,
    ToolbarControlSpec,
)
from app.core.query_engine import QueryValidationError
from blocks.directories.numbering_collector import collect_numbering_resource

PHONE_MASK_RE = re.compile(r"^[0-9_]{10}$")
SINGLE_WILD_RUN_RE = re.compile(r"^([0-9]*)(_+)([0-9]+)$")
LOCAL_FROM_SQL = "(full_from % 10000000)::integer"
LOCAL_TO_SQL = "(full_to % 10000000)::integer"
LOCAL_RANGE_SQL = f"int4range({LOCAL_FROM_SQL}, {LOCAL_TO_SQL}, '[]')"


def _expand_wildcards(pattern: str) -> list[str]:
    """Expand '_' wildcards in a short digit pattern in ascending lexical/numeric order."""
    parts = ["0123456789" if ch == "_" else ch for ch in pattern]
    return ["".join(combo) for combo in itertools.product(*parts)]


def _modular_clause(
    from_expr: str,
    to_expr: str,
    scale: int,
    mod_val: int,
    target_val: int,
    add_param: AddParamFn,
) -> str:
    """Exact O(1) pure-SQL check: does [from/scale, to/scale] contain a value == target (mod M)?"""
    sf = from_expr if scale == 1 else f"({from_expr} / {scale})"
    st = to_expr if scale == 1 else f"({to_expr} / {scale})"
    p_t = add_param(target_val)
    p_m = add_param(mod_val)
    return f"(({p_t}::integer - ({sf} % {p_m}::integer) + {p_m}::integer) % {p_m}::integer) <= ({st} - {sf})"


def build_phone_mask_where(
    custom_filters: dict[str, Any],
    add_param: AddParamFn,
) -> list[str]:
    """Translate arbitrary 10-char phone mask (e.g. '___77777__') into exact indexed SQL."""
    raw = custom_filters.get("phone_mask")
    if raw is None or raw == "":
        return []

    mask = str(raw).strip()
    if not PHONE_MASK_RE.match(mask):
        raise QueryValidationError(
            "phone_mask must be exactly 10 characters consisting of digits '0'-'9' or '_'"
        )

    if mask == "__________":
        return []

    clauses: list[str] = []

    # 1. 3-digit ABC/DEF code filter (positions 0..2) — always B-tree indexed on "code"
    code_mask = mask[:3]
    code_exact = "_" not in code_mask
    if code_mask != "___":
        if code_exact:
            p_code = add_param(code_mask)
            clauses.append(f'"code" = {p_code}')
        elif code_mask[0] != "_" and code_mask[1:] == "__":
            p_lo = add_param(f"{code_mask[0]}00")
            p_hi = add_param(f"{code_mask[0]}99")
            clauses.append(f'"code" >= {p_lo} AND "code" <= {p_hi}')
        elif code_mask[:2].isdigit() and code_mask[2] == "_":
            p_lo = add_param(f"{code_mask[:2]}0")
            p_hi = add_param(f"{code_mask[:2]}9")
            clauses.append(f'"code" >= {p_lo} AND "code" <= {p_hi}')
        else:
            p_codes = add_param(_expand_wildcards(code_mask))
            clauses.append(f'"code" = ANY({p_codes}::varchar[])')

    # 2. 7-digit local number filter (positions 3..9) — independent of "code" within every row
    local_mask = mask[3:]
    core = local_mask.rstrip("_")
    if not core:
        return clauses

    tail_len = 7 - len(core)
    scale = 10**tail_len
    wild_count = core.count("_")
    fixed_count = len(core) - wild_count

    # Case A: contiguous local prefix (no '_' inside core), e.g. '77777__', '1234567'
    if wild_count == 0:
        if code_exact:
            # Full 10-digit mask is a contiguous prefix -> exact B-tree full_from/full_to check
            min_val = int(mask.replace("_", "0"))
            max_val = int(mask.replace("_", "9"))
            p_max = add_param(max_val)
            p_min = add_param(min_val)
            clauses.append(f'"full_from" <= {p_max} AND "full_to" >= {p_min}')
        else:
            v = int(core)
            p_lo = add_param(v * scale)
            p_hi = add_param((v + 1) * scale - 1)
            clauses.append(f"{LOCAL_RANGE_SQL} && int4range({p_lo}::integer, {p_hi}::integer, '[]')")
        return clauses

    # Case B: 1 or 2 wildcards inside core with >=2 fixed digits -> exact GiST int4multirange (10 or 100 ranges)
    if wild_count <= 2 and fixed_count >= 2:
        vals = [int(s) for s in _expand_wildcards(core)]
        ranges = [asyncpg.Range(v * scale, (v + 1) * scale - 1, upper_inc=True) for v in vals]
        p_mr = add_param(ranges)
        clauses.append(f"{LOCAL_RANGE_SQL} && {p_mr}::int4multirange")
        return clauses

    # Case C: single contiguous wildcard run inside core (<prefix><_+><suffix>), e.g. '___7777', '_____77', '1____77'
    single_run = SINGLE_WILD_RUN_RE.match(core)
    if single_run is not None:
        prefix_digits, _wilds, suffix_digits = single_run.groups()
        mod_val = 10 ** len(suffix_digits)
        target_val = int(suffix_digits)

        if not prefix_digits:
            clauses.append(
                _modular_clause(LOCAL_FROM_SQL, LOCAL_TO_SQL, scale, mod_val, target_val, add_param)
            )
        else:
            p_scale = 10 ** (7 - len(prefix_digits))
            p_lo = add_param(int(prefix_digits) * p_scale)
            p_hi = add_param((int(prefix_digits) + 1) * p_scale - 1)
            clauses.append(f"{LOCAL_RANGE_SQL} && int4range({p_lo}::integer, {p_hi}::integer, '[]')")
            clipped_from = f"GREATEST({LOCAL_FROM_SQL}, {p_lo}::integer)"
            clipped_to = f"LEAST({LOCAL_TO_SQL}, {p_hi}::integer)"
            clauses.append(
                _modular_clause(clipped_from, clipped_to, scale, mod_val, target_val, add_param)
            )
        return clauses

    # Case D: scattered arbitrary holes with >=3 wildcards and >=2 runs (e.g. '_2___5_', '1_3_5_7')
    # 1) Add GiST prefix filter if local_mask starts with fixed digits
    lead_match = re.match(r"^([0-9]+)", core)
    if lead_match is not None:
        lead = lead_match.group(1)
        p_scale = 10 ** (7 - len(lead))
        p_lo = add_param(int(lead) * p_scale)
        p_hi = add_param((int(lead) + 1) * p_scale - 1)
        clauses.append(f"{LOCAL_RANGE_SQL} && int4range({p_lo}::integer, {p_hi}::integer, '[]')")

    # 2) Add pure-SQL O(1) modular necessary pre-filters for every non-leading digit block
    for m in re.finditer(r"[0-9]+", local_mask):
        if m.start() == 0:
            continue
        block_digits = m.group(0)
        block_scale = 10 ** (7 - m.end())
        clauses.append(
            _modular_clause(
                LOCAL_FROM_SQL,
                LOCAL_TO_SQL,
                block_scale,
                10 ** len(block_digits),
                int(block_digits),
                add_param,
            )
        )

    # 3) Exact integer-only check on the tiny surviving set
    fixed_bits = 0
    target_num = 0
    for pos, ch in enumerate(local_mask):
        target_num *= 10
        if ch != "_":
            fixed_bits |= 1 << (6 - pos)
            target_num += int(ch)

    p_fb = add_param(fixed_bits)
    p_tn = add_param(target_num)
    clauses.append(
        f"block_directories.range_matches_local_mask({LOCAL_FROM_SQL}, {LOCAL_TO_SQL}, {p_fb}::integer, {p_tn}::integer)"
    )

    return clauses


MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"

NUMBERING_RESOURCE_BLOCK = BlockDefinition(
    id="directories_numbering",
    title="Нумерация",
    group_id="directories",
    group="Справочники",
    group_order=30,
    order=10,
    icon="phone",
    description="Официальный реестр российской системы и плана нумерации (Минцифры: ABC-3xx, 4xx, 8xx, DEF-9xx)",
    schema_name="block_directories",
    table_name="numbering_resource",
    pk_column="id",
    default_sort_column="code",
    default_sort_dir="asc",
    page_size=100,
    global_search_enabled=False,
    export_xlsx_enabled=True,
    use_cached_total_count=True,
    columns=(
        ColumnSpec(
            key="code",
            label="Код",
            type="text",
            width=64,
            min_width=58,
            align="center",
            format="mono",
        ),
        ColumnSpec(
            key="range_from",
            label="Начало",
            type="text",
            width=96,
            min_width=88,
            align="center",
            format="phone_local_7_bold",
        ),
        ColumnSpec(
            key="range_to",
            label="Конец",
            type="text",
            width=96,
            min_width=88,
            align="center",
            format="phone_local_7_bold",
        ),
        ColumnSpec(
            key="capacity",
            label="Емкость",
            type="integer",
            width=92,
            min_width=80,
            align="right",
            format="thousands",
        ),
        ColumnSpec(
            key="operator",
            label="Оператор связи",
            type="text",
            min_width=220,
        ),
        ColumnSpec(
            key="gar_territory",
            label="Территория ГАР",
            type="text",
            min_width=220,
        ),
        ColumnSpec(
            key="inn",
            label="ИНН",
            type="text",
            width=112,
            min_width=102,
            format="mono",
            link_template="https://dadata.ru/find/party/{value}/",
        ),
    ),
    toolbar_controls=(
        ToolbarControlSpec(
            id="phone_mask",
            kind="phone_mask_10",
            label="Номер",
        ),
    ),
    row_gap=RowGapSpec(
        kind="numeric_range",
        prefix_column="code",
        from_column="range_from",
        to_column="range_to",
        label="Разрыв нумерации",
    ),
    extra_where_builder=build_phone_mask_where,
    actions=(
        ActionSpec(
            id="sync_now",
            label="Обновить данные",
            kind="button",
            description="Загрузить актуальные ABC-3xx, ABC-4xx, ABC-8xx, DEF-9xx с opendata.digital.gov.ru",
        ),
    ),
    collector=CollectorSpec(
        handler=collect_numbering_resource,
        interval_seconds=86_400.0,
        run_on_start=True,
    ),
    migrations_dir=MIGRATIONS_DIR,
    migrations_scope="block:directories",
)
