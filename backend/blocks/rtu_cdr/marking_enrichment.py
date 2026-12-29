from __future__ import annotations

import bisect
import heapq
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

import asyncpg

from blocks.rtu.calls_collector import CALL_CATEGORY_OUTGOING

MISSING_MINTSIFRY_LABEL = "Нет в реестре МинЦифры"
EXTERNAL_NETWORK_LABEL = "Внешние сети"
CALL_TYPE_MOBILE = "Мобильный"
MARKING_ELIGIBLE_STATUSES: frozenset[str] = frozenset({"Успешный", "Неуспешный"})

_RU_11_RE = re.compile(r"^7\d{10}$")
_BULK_IN_MEMORY_THRESHOLD = 500

# Canonical OPRS network name (case-insensitive) -> column suffix in `block_variables.marking`
_NETWORK_NAME_TO_SLOT: dict[str, str] = {
    "мтс": "mts",
    "мегафон": "megafon",
    "билайн": "beeline",
    "т2": "t2",
    "t2": "t2",
}


def is_marking_eligible(
    category: str | None,
    call_type: str | None,
    call_status: str | None,
) -> bool:
    """Return True if a CDR row belongs to `Трафик РТУ -> Маркировка`."""
    return (
        category == CALL_CATEGORY_OUTGOING
        and call_type == CALL_TYPE_MOBILE
        and call_status in MARKING_ELIGIBLE_STATUSES
    )


def normalize_marking_network_slot(network: str | None) -> str | None:
    """Map an OPRS network name (`МТС`, `МегаФон`, `Билайн`, `Т2`/`T2`) to its marking column slot."""
    if not network:
        return None
    return _NETWORK_NAME_TO_SLOT.get(network.strip().lower())


def extract_ru_n10(phone: str | None) -> str | None:
    """Extract 10-digit national number (`9XXXXXXXXX`) from an 11-digit `7XXXXXXXXXX` phone."""
    if not phone:
        return None
    s = phone.strip()
    if _RU_11_RE.match(s):
        return s[1:]
    return None


@dataclass(slots=True)
class _CodeBucket:
    starts: list[int]
    ends: list[int]
    operators: list[str]
    inns: list[str | None]


class MintsifryRangeIndex:
    """Exact O(log N) disjoint-segment lookup matching `ORDER BY (full_to - full_from) ASC, id ASC LIMIT 1`."""

    def __init__(self, buckets: dict[str, _CodeBucket]) -> None:
        self._buckets = buckets

    def merge(self, other: "MintsifryRangeIndex") -> None:
        """Merge pre-built code buckets from another index instance."""
        self._buckets.update(other._buckets)

    @classmethod
    def from_rows(cls, rows: Sequence[Mapping[str, Any]]) -> "MintsifryRangeIndex":
        grouped: dict[str, list[tuple[int, int, int, str, str | None]]] = {}
        for row in rows:
            code = str(row["code"] or "").strip()
            op = str(row["operator"] or "").strip()
            if not code or not op:
                continue
            full_from = int(row["full_from"])
            full_to = int(row["full_to"])
            if full_to < full_from:
                continue
            row_id = int(row["id"])
            inn_clean = str(row["inn"] or "").strip() or None
            grouped.setdefault(code, []).append((full_from, full_to, row_id, op, inn_clean))

        buckets: dict[str, _CodeBucket] = {}
        for code, items in grouped.items():
            # Flatten overlapping/nested intervals into disjoint elementary segments via a min-heap
            # sweep-line keyed by `(span, id)` so every lookup is strictly O(log N) with zero
            # worst-case linear scan even when wide parent ranges enclose narrow MVNO ranges.
            starts_by_pos: dict[int, list[tuple[int, int, int, str, str | None]]] = {}
            coords_set: set[int] = set()
            for full_from, full_to, row_id, op, inn_clean in items:
                span = full_to - full_from
                starts_by_pos.setdefault(full_from, []).append(
                    (span, row_id, full_to, op, inn_clean)
                )
                coords_set.add(full_from)
                coords_set.add(full_to + 1)

            if not coords_set:
                continue

            coords = sorted(coords_set)
            seg_starts: list[int] = []
            seg_ends: list[int] = []
            seg_operators: list[str] = []
            seg_inns: list[str | None] = []
            heap: list[tuple[int, int, int, str, str | None]] = []

            for k in range(len(coords) - 1):
                x = coords[k]
                next_x = coords[k + 1]
                for entry in starts_by_pos.get(x, ()):
                    heapq.heappush(heap, entry)
                while heap and heap[0][2] < x:
                    heapq.heappop(heap)
                if not heap:
                    continue
                seg_end = next_x - 1
                _span, _rid, _to, op, inn_clean = heap[0]
                if (
                    seg_starts
                    and seg_ends[-1] + 1 == x
                    and seg_operators[-1] == op
                    and seg_inns[-1] == inn_clean
                ):
                    seg_ends[-1] = seg_end
                else:
                    seg_starts.append(x)
                    seg_ends.append(seg_end)
                    seg_operators.append(op)
                    seg_inns.append(inn_clean)

            if seg_starts:
                buckets[code] = _CodeBucket(
                    starts=seg_starts,
                    ends=seg_ends,
                    operators=seg_operators,
                    inns=seg_inns,
                )
        return cls(buckets)

    def has_code(self, code: str) -> bool:
        return code in self._buckets

    def lookup(self, n10: str) -> tuple[str, str | None] | None:
        if len(n10) != 10 or not n10.isdigit():
            return None
        bucket = self._buckets.get(n10[:3])
        if bucket is None:
            return None
        num = int(n10)
        idx = bisect.bisect_right(bucket.starts, num) - 1
        if idx < 0 or bucket.ends[idx] < num:
            return None
        return (bucket.operators[idx], bucket.inns[idx])


@dataclass(slots=True)
class MarkingEnrichmentContext:
    """Reusable lookup snapshot for enriching RTU CDR details with Mintsifry/OPRS/Marking fields."""

    mintsifry_has_rows: bool = False
    network_by_inn: dict[str, str] = field(default_factory=dict)
    marking_by_phone: dict[str, dict[str, tuple[str | None, str | None]]] = field(
        default_factory=dict
    )
    mintsifry_index: MintsifryRangeIndex | None = None
    _loaded_codes: set[str] = field(default_factory=set)

    async def ensure_codes_loaded(
        self,
        conn: asyncpg.Connection,
        codes: set[str],
    ) -> None:
        """Lazily load Mintsifry ranges for the requested 3-digit codes into `mintsifry_index`."""
        if not self.mintsifry_has_rows or not codes:
            return
        missing = sorted(c for c in codes if c not in self._loaded_codes)
        if not missing:
            return
        rows = await conn.fetch(
            """
            SELECT id, code, full_from, full_to, operator, inn
            FROM block_directories.numbering_resource
            WHERE code = ANY($1::text[])
              AND NULLIF(BTRIM(operator), '') IS NOT NULL
            """,
            missing,
        )
        new_idx = MintsifryRangeIndex.from_rows(rows)
        if self.mintsifry_index is None:
            self.mintsifry_index = new_idx
        else:
            self.mintsifry_index.merge(new_idx)
        self._loaded_codes.update(missing)


async def fetch_marking_enrichment_context(
    pool_or_conn: asyncpg.Pool | asyncpg.Connection,
) -> MarkingEnrichmentContext:
    """Load `oprs_networks`, `marking`, and Mintsifry non-empty flag once before batch enrichment."""
    if isinstance(pool_or_conn, asyncpg.Pool):
        async with pool_or_conn.acquire() as conn:
            return await _load_context_from_conn(conn)
    return await _load_context_from_conn(pool_or_conn)


async def _load_context_from_conn(conn: asyncpg.Connection) -> MarkingEnrichmentContext:
    mintsifry_has_rows = False
    has_nr = await conn.fetchval(
        "SELECT to_regclass('block_directories.numbering_resource') IS NOT NULL"
    )
    if has_nr:
        mintsifry_has_rows = bool(
            await conn.fetchval(
                """
                SELECT EXISTS(
                    SELECT 1
                    FROM block_directories.numbering_resource
                    WHERE NULLIF(BTRIM(operator), '') IS NOT NULL
                    LIMIT 1
                )
                """
            )
        )

    network_by_inn: dict[str, str] = {}
    has_oprs = await conn.fetchval(
        "SELECT to_regclass('block_variables.oprs_networks') IS NOT NULL"
    )
    if has_oprs:
        oprs_rows = await conn.fetch(
            """
            SELECT BTRIM(inn) AS inn, BTRIM(network) AS network
            FROM block_variables.oprs_networks
            ORDER BY id DESC
            """
        )
        for r in oprs_rows:
            inn = str(r["inn"] or "").strip()
            net = str(r["network"] or "").strip()
            if inn and net and inn not in network_by_inn:
                network_by_inn[inn] = net

    marking_by_phone: dict[str, dict[str, tuple[str | None, str | None]]] = {}
    has_marking = await conn.fetchval(
        "SELECT to_regclass('block_variables.marking') IS NOT NULL"
    )
    if has_marking:
        m_rows = await conn.fetch(
            """
            SELECT
                BTRIM(phone_number) AS phone_number,
                NULLIF(BTRIM(marking_mts), '') AS marking_mts,
                NULLIF(BTRIM(marking_megafon), '') AS marking_megafon,
                NULLIF(BTRIM(marking_beeline), '') AS marking_beeline,
                NULLIF(BTRIM(marking_t2), '') AS marking_t2,
                NULLIF(BTRIM(mav_mts), '') AS mav_mts,
                NULLIF(BTRIM(mav_megafon), '') AS mav_megafon,
                NULLIF(BTRIM(mav_beeline), '') AS mav_beeline,
                NULLIF(BTRIM(mav_t2), '') AS mav_t2
            FROM block_variables.marking
            """
        )
        for r in m_rows:
            phone = str(r["phone_number"] or "").strip()
            if not phone:
                continue
            marking_by_phone[phone] = {
                "mts": (r["marking_mts"], r["mav_mts"]),
                "megafon": (r["marking_megafon"], r["mav_megafon"]),
                "beeline": (r["marking_beeline"], r["mav_beeline"]),
                "t2": (r["marking_t2"], r["mav_t2"]),
            }

    return MarkingEnrichmentContext(
        mintsifry_has_rows=mintsifry_has_rows,
        network_by_inn=network_by_inn,
        marking_by_phone=marking_by_phone,
    )


async def build_mintsifry_lookup_for_n10s(
    conn: asyncpg.Connection,
    unique_n10: Sequence[str],
    ctx: MarkingEnrichmentContext,
) -> Callable[[str], tuple[str, str | None] | None]:
    """Return a fast `n10 -> (operator, inn)` resolver for the given unique 10-digit numbers.

    Uses a single batched SQL `LATERAL` query for small batches (<= 500 unique numbers, e.g. FTP
    file ingest) and switches to an exact in-memory `MintsifryRangeIndex` per 3-digit code for
    large bulk batches (recalculate / backfill).
    """
    if not ctx.mintsifry_has_rows or not unique_n10:
        return lambda _n10: None

    if ctx.mintsifry_index is not None or len(unique_n10) > _BULK_IN_MEMORY_THRESHOLD:
        codes = {n[:3] for n in unique_n10 if len(n) == 10}
        await ctx.ensure_codes_loaded(conn, codes)
        idx = ctx.mintsifry_index
        if idx is None:
            return lambda _n10: None
        # Memoize unique 10-digit numbers once per batch so repeated B-numbers resolve in O(1)
        resolved_by_n10: dict[str, tuple[str, str | None]] = {}
        for n10 in unique_n10:
            hit = idx.lookup(n10)
            if hit is not None:
                resolved_by_n10[n10] = hit
        return resolved_by_n10.get

    rows = await conn.fetch(
        """
        SELECT u.n10, nr.operator, nr.inn
        FROM unnest($1::text[]) AS u(n10)
        LEFT JOIN LATERAL (
            SELECT BTRIM(operator) AS operator, NULLIF(BTRIM(inn), '') AS inn
            FROM block_directories.numbering_resource
            WHERE code = left(u.n10, 3)
              AND full_from <= u.n10::bigint
              AND full_to >= u.n10::bigint
              AND NULLIF(BTRIM(operator), '') IS NOT NULL
            ORDER BY (full_to - full_from) ASC, id ASC
            LIMIT 1
        ) AS nr ON TRUE
        """,
        list(unique_n10),
    )
    by_n10: dict[str, tuple[str, str | None]] = {}
    for r in rows:
        op = str(r["operator"] or "").strip()
        if op:
            inn = str(r["inn"] or "").strip() or None
            by_n10[str(r["n10"])] = (op, inn)
    return by_n10.get


def _lookup_marking_phone_entry(
    a_number: str | None,
    marking_by_phone: Mapping[str, Mapping[str, tuple[str | None, str | None]]],
) -> Mapping[str, tuple[str | None, str | None]] | None:
    """Resolve `block_variables.marking` entry by `a_number` with `7 <-> 8` Russian fallback."""
    if not a_number or not marking_by_phone:
        return None
    clean = a_number.strip()
    if not clean:
        return None
    direct = marking_by_phone.get(clean)
    if direct is not None:
        return direct
    if len(clean) == 11 and clean.isdigit():
        if clean.startswith("7"):
            return marking_by_phone.get("8" + clean[1:])
        if clean.startswith("8"):
            return marking_by_phone.get("7" + clean[1:])
    return None


def resolve_call_marking_fields(
    *,
    category: str | None,
    call_type: str | None,
    call_status: str | None,
    a_number: str | None,
    b_number: str | None,
    mintsifry_has_rows: bool,
    mintsifry_lookup: Callable[[str], tuple[str, str | None] | None],
    network_by_inn: Mapping[str, str],
    marking_by_phone: Mapping[str, Mapping[str, tuple[str | None, str | None]]],
) -> tuple[str | None, str | None, str | None, str | None]:
    """Compute `(b_operator, oprs_network, marking_value, mav_value)` for one CDR row.

    - Non-eligible rows (not outgoing + mobile + successful/failed) always return 4x `None`.
    - When `numbering_resource` is empty, returns 4x `None` (never writes false missing-registry labels).
    - When `numbering_resource` is non-empty and `b_number` is not covered, `b_operator` becomes
      `'Нет в реестре МинЦифры'` (triggering critical red row highlight in UI).
    - `oprs_network` is resolved from `block_variables.oprs_networks` by the Mintsifry operator's INN;
      when the operator is present in Mintsifry but its INN is not mapped in `oprs_networks`,
      `oprs_network` defaults to `'Внешние сети'` (without row highlight or marking/MAV lookup).
    - `marking_value` and `mav_value` are resolved from `block_variables.marking` by `a_number`
      (supporting `7 <-> 8` equivalence like `lookup_party_description`) and normalized `oprs_network`.
    """
    if not is_marking_eligible(category, call_type, call_status):
        return None, None, None, None

    if not mintsifry_has_rows:
        return None, None, None, None

    n10 = extract_ru_n10(b_number)
    nr_match = mintsifry_lookup(n10) if n10 is not None else None
    if nr_match is None:
        return MISSING_MINTSIFRY_LABEL, None, None, None

    b_operator, b_inn = nr_match
    oprs_network = (network_by_inn.get(b_inn) if b_inn else None) or EXTERNAL_NETWORK_LABEL

    marking_val: str | None = None
    mav_val: str | None = None
    if oprs_network and a_number:
        slot = normalize_marking_network_slot(oprs_network)
        if slot is not None:
            phone_entry = _lookup_marking_phone_entry(a_number, marking_by_phone)
            if phone_entry is not None:
                marking_val, mav_val = phone_entry.get(slot, (None, None))

    return b_operator, oprs_network, marking_val, mav_val
