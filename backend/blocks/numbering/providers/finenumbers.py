from __future__ import annotations

import asyncio
import bisect
import logging
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping, Sequence

import asyncpg

from app.core.block_contract import ConnectionTestResult
from blocks.numbering.providers.base import (
    ProgressCallback,
    ProviderFetchResult,
    RawNumberItem,
)

logger = logging.getLogger("oss.numbering.finenumbers")

FINENUMBERS_PROVIDER_ID = "finenumbers"
FINENUMBERS_PROVIDER_LABEL = "Finenumbers"
FINENUMBERS_MAX_EXPANDED_NUMBERS = 1_000_000

_ZERO_PRICE = Decimal("0.00")
_INN_SPLIT_RE = re.compile(r"[\s,;]+")
_INN_VALID_RE = re.compile(r"^(?:\d{10}|\d{12})$")
_RU_11_RE = re.compile(r"^7\d{10}$")
_EXPAND_YIELD_BATCH = 50_000


class FinenumbersConfigError(ValueError):
    """Raised when Finenumbers provider settings (e.g. INN) are invalid or missing."""


class FinenumbersSyncError(RuntimeError):
    """Raised when local DB sources (Mintsifry / RTU) are unavailable or exceed safety limits."""


def parse_finenumbers_inns(raw_inn: str | None) -> tuple[str, ...]:
    """Parse one or more 10/12-digit Russian INNs separated by comma, semicolon, or whitespace."""
    cleaned = (raw_inn or "").strip()
    if not cleaned:
        return ()

    inns: list[str] = []
    seen: set[str] = set()
    invalid: list[str] = []
    for token in _INN_SPLIT_RE.split(cleaned):
        if not token:
            continue
        if not _INN_VALID_RE.match(token):
            invalid.append(token)
            continue
        if token not in seen:
            seen.add(token)
            inns.append(token)

    if invalid:
        bad = ", ".join(invalid[:5])
        raise FinenumbersConfigError(
            f"Некорректный формат ИНН ({bad}): ожидается 10 или 12 цифр "
            "(можно указать несколько ИНН через запятую)."
        )
    return tuple(inns)


def merge_intervals(intervals: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge overlapping or adjacent closed integer intervals `[lo, hi]` into sorted disjoint form."""
    valid = sorted((lo, hi) for lo, hi in intervals if lo <= hi)
    if not valid:
        return []
    merged: list[tuple[int, int]] = [valid[0]]
    for lo, hi in valid[1:]:
        prev_lo, prev_hi = merged[-1]
        if lo <= prev_hi + 1:
            if hi > prev_hi:
                merged[-1] = (prev_lo, hi)
        else:
            merged.append((lo, hi))
    return merged


def subtract_intervals(
    base_lo: int,
    base_hi: int,
    cuts: Sequence[tuple[int, int]],
) -> list[tuple[int, int]]:
    """Subtract closed intervals `cuts` from closed interval `[base_lo, base_hi]`."""
    if base_lo > base_hi:
        return []
    if not cuts:
        return [(base_lo, base_hi)]

    merged_cuts = merge_intervals(
        [(max(base_lo, c_lo), min(base_hi, c_hi)) for c_lo, c_hi in cuts if c_lo <= base_hi and c_hi >= base_lo]
    )
    if not merged_cuts:
        return [(base_lo, base_hi)]

    out: list[tuple[int, int]] = []
    cursor = base_lo
    for c_lo, c_hi in merged_cuts:
        if cursor < c_lo:
            out.append((cursor, c_lo - 1))
        if c_hi + 1 > cursor:
            cursor = c_hi + 1
    if cursor <= base_hi:
        out.append((cursor, base_hi))
    return out


def compute_effective_own_intervals(
    own_ranges: Sequence[tuple[int, int, int]],
    other_cuts_by_own_id: Mapping[int, Sequence[tuple[int, int]]],
) -> list[tuple[int, int]]:
    """Compute exact disjoint 10-digit intervals belonging to target INNs under Mintsifry winner rules.

    Each own range is `(range_id, full_from, full_to)`. `other_cuts_by_own_id[range_id]` holds
    intervals of non-target-INN ranges that strictly beat `range_id` (narrower span, or equal span
    with smaller `id`). Taking the union of surviving sub-intervals across all own ranges is exact
    for arbitrary nesting depths.
    """
    surviving: list[tuple[int, int]] = []
    for range_id, lo, hi in own_ranges:
        cuts = other_cuts_by_own_id.get(range_id)
        if cuts:
            surviving.extend(subtract_intervals(lo, hi, cuts))
        elif lo <= hi:
            surviving.append((lo, hi))
    return merge_intervals(surviving)


def _contains_in_disjoint_intervals(
    value: int,
    intervals: Sequence[tuple[int, int]],
    starts: Sequence[int],
) -> bool:
    idx = bisect.bisect_right(starts, value) - 1
    if idx < 0:
        return False
    lo, hi = intervals[idx]
    return lo <= value <= hi


@dataclass(frozen=True, slots=True)
class _FinenumbersSnapshot:
    inns: tuple[str, ...]
    operators: tuple[str, ...]
    own_ranges_count: int
    effective_intervals: tuple[tuple[int, int], ...]
    effective_capacity: int
    rtu_total_numbers: int
    purchased_n10s: tuple[int, ...]
    purchased_set: frozenset[int]
    free_count: int


async def _load_finenumbers_snapshot(
    pool: asyncpg.Pool,
    inns: tuple[str, ...],
    *,
    max_expanded_numbers: int = FINENUMBERS_MAX_EXPANDED_NUMBERS,
) -> _FinenumbersSnapshot:
    """Read a consistent snapshot of Mintsifry ranges for `inns` and RTU terminal numbers."""
    async with pool.acquire() as conn:
        async with conn.transaction(readonly=True):
            has_nr = await conn.fetchval(
                "SELECT to_regclass('block_directories.numbering_resource') IS NOT NULL"
            )
            if not has_nr:
                raise FinenumbersSyncError(
                    "Таблица реестра нумерации Минцифры (block_directories.numbering_resource) не найдена."
                )

            nr_has_rows = bool(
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
            if not nr_has_rows:
                raise FinenumbersSyncError(
                    "Реестр нумерации Минцифры (Справочники → Нумерация) пуст — сначала загрузите справочник."
                )

            has_rtu = await conn.fetchval(
                "SELECT to_regclass('block_rtu.equipment') IS NOT NULL"
            )
            if not has_rtu:
                raise FinenumbersSyncError(
                    "Таблица Оборудования РТУ (block_rtu.equipment) не найдена."
                )

            rtu_rows = await conn.fetch(
                """
                SELECT DISTINCT BTRIM(endpoint_number) AS full_number
                FROM block_rtu.equipment
                WHERE equipment_type_code = 6
                  AND endpoint_number IS NOT NULL
                  AND BTRIM(endpoint_number) <> ''
                ORDER BY full_number ASC
                """
            )
            if not rtu_rows:
                raise FinenumbersSyncError(
                    "В Оборудовании РТУ нет оконечных номеров — синхронизация Finenumbers отменена, "
                    "чтобы занятые номера не попали в «Свободные»."
                )

            own_rows = await conn.fetch(
                """
                SELECT id, full_from, full_to, BTRIM(operator) AS operator
                FROM block_directories.numbering_resource
                WHERE BTRIM(inn) = ANY($1::text[])
                  AND NULLIF(BTRIM(operator), '') IS NOT NULL
                ORDER BY full_from ASC, full_to ASC, id ASC
                """,
                list(inns),
            )
            if not own_rows:
                raise FinenumbersSyncError(
                    f"В реестре Минцифры не найдено диапазонов с ИНН {', '.join(inns)}."
                )

            cut_rows = await conn.fetch(
                """
                WITH own AS (
                    SELECT id, code, full_from, full_to, (full_to - full_from) AS span
                    FROM block_directories.numbering_resource
                    WHERE BTRIM(inn) = ANY($1::text[])
                      AND NULLIF(BTRIM(operator), '') IS NOT NULL
                )
                SELECT
                    own.id AS own_id,
                    GREATEST(other.full_from, own.full_from) AS cut_from,
                    LEAST(other.full_to, own.full_to) AS cut_to
                FROM own
                JOIN block_directories.numbering_resource AS other
                  ON other.code = own.code
                 AND other.full_from <= own.full_to
                 AND other.full_to >= own.full_from
                 AND NOT (BTRIM(other.inn) = ANY($1::text[]))
                 AND NULLIF(BTRIM(other.operator), '') IS NOT NULL
                 AND (
                     (other.full_to - other.full_from) < own.span
                     OR ((other.full_to - other.full_from) = own.span AND other.id < own.id)
                 )
                """,
                list(inns),
            )

    own_ranges: list[tuple[int, int, int]] = []
    operators_seen: list[str] = []
    operators_set: set[str] = set()
    for r in own_rows:
        own_ranges.append((int(r["id"]), int(r["full_from"]), int(r["full_to"])))
        op = str(r["operator"] or "").strip()
        if op and op not in operators_set:
            operators_set.add(op)
            operators_seen.append(op)

    other_cuts_by_own_id: dict[int, list[tuple[int, int]]] = {}
    for r in cut_rows:
        own_id = int(r["own_id"])
        other_cuts_by_own_id.setdefault(own_id, []).append(
            (int(r["cut_from"]), int(r["cut_to"]))
        )

    effective_intervals = compute_effective_own_intervals(own_ranges, other_cuts_by_own_id)
    effective_capacity = sum(hi - lo + 1 for lo, hi in effective_intervals)
    if effective_capacity <= 0:
        raise FinenumbersSyncError(
            f"Все диапазоны ИНН {', '.join(inns)} в реестре Минцифры полностью перекрыты "
            "более узкими диапазонами других операторов."
        )
    if effective_capacity > max_expanded_numbers:
        raise FinenumbersSyncError(
            f"Суммарная ёмкость диапазонов по ИНН {', '.join(inns)} ({effective_capacity}) "
            f"превышает защитный лимит {max_expanded_numbers} номеров."
        )

    starts = [lo for lo, _hi in effective_intervals]
    purchased_n10s: list[int] = []
    for r in rtu_rows:
        num = str(r["full_number"])
        if not _RU_11_RE.match(num):
            continue
        n10 = int(num[1:])
        if _contains_in_disjoint_intervals(n10, effective_intervals, starts):
            purchased_n10s.append(n10)
    purchased_n10s.sort()
    purchased_set = frozenset(purchased_n10s)
    free_count = effective_capacity - len(purchased_set)

    return _FinenumbersSnapshot(
        inns=inns,
        operators=tuple(operators_seen),
        own_ranges_count=len(own_ranges),
        effective_intervals=tuple(effective_intervals),
        effective_capacity=effective_capacity,
        rtu_total_numbers=len(rtu_rows),
        purchased_n10s=tuple(purchased_n10s),
        purchased_set=purchased_set,
        free_count=free_count,
    )


async def check_finenumbers_connection(
    raw_settings: Mapping[str, str],
    pool: asyncpg.Pool | None = None,
    *,
    max_expanded_numbers: int = FINENUMBERS_MAX_EXPANDED_NUMBERS,
) -> ConnectionTestResult:
    """Read-only check verifying Finenumbers INN settings against local Mintsifry and RTU tables."""
    try:
        inns = parse_finenumbers_inns(raw_settings.get("finenumbers_inn"))
    except FinenumbersConfigError as exc:
        return ConnectionTestResult(ok=False, message=str(exc))

    if not inns:
        return ConnectionTestResult(
            ok=False,
            message="Укажите ИНН оператора связи в поле «ИНН оператора связи (Минцифры)».",
        )

    if pool is None:
        return ConnectionTestResult(
            ok=False,
            message="Нет подключения к базе данных для проверки реестра Минцифры и РТУ.",
        )

    try:
        snap = await _load_finenumbers_snapshot(
            pool,
            inns,
            max_expanded_numbers=max_expanded_numbers,
        )
    except FinenumbersSyncError as exc:
        return ConnectionTestResult(ok=False, message=str(exc))

    ops_label = ", ".join(snap.operators[:3])
    if len(snap.operators) > 3:
        ops_label = f"{ops_label} (+{len(snap.operators) - 3})"

    return ConnectionTestResult(
        ok=True,
        message=(
            f"Данные готовы ({ops_label}): диапазонов Минцифры — {snap.own_ranges_count} "
            f"(ёмкость {snap.effective_capacity}), в РТУ («Купленные») — {len(snap.purchased_n10s)}, "
            f"«Свободные» — {snap.free_count}."
        ),
        details={
            "inns": list(snap.inns),
            "operators": list(snap.operators),
            "ranges_count": snap.own_ranges_count,
            "effective_capacity": snap.effective_capacity,
            "rtu_total_numbers": snap.rtu_total_numbers,
            "purchased_count": len(snap.purchased_n10s),
            "free_count": snap.free_count,
        },
    )


class FinenumbersProvider:
    """Local DB-backed numbering provider deriving free/purchased pools from Mintsifry + RTU."""

    id: str = FINENUMBERS_PROVIDER_ID
    label: str = FINENUMBERS_PROVIDER_LABEL

    def __init__(self, *, max_expanded_numbers: int = FINENUMBERS_MAX_EXPANDED_NUMBERS) -> None:
        self._max_expanded_numbers = max_expanded_numbers

    def is_configured(self, raw_settings: Mapping[str, str]) -> tuple[bool, str]:
        enabled_raw = (raw_settings.get("finenumbers_enabled") or "true").strip().lower()
        if enabled_raw in ("0", "false", "no", "off"):
            return False, "Загрузка Finenumbers отключена в настройках блока «Нумерация»"
        inn_raw = (raw_settings.get("finenumbers_inn") or "").strip()
        if not inn_raw:
            return False, "Не указан ИНН оператора связи в настройках блока «Нумерация»"
        return True, "OK"

    async def open_session(
        self,
        raw_settings: Mapping[str, str],
        on_progress: ProgressCallback,
        *,
        pool: asyncpg.Pool | None = None,
    ) -> tuple[_FinenumbersSnapshot, str]:
        inns = parse_finenumbers_inns(raw_settings.get("finenumbers_inn"))
        if not inns:
            raise FinenumbersConfigError(
                "Не указан ИНН оператора связи в настройках блока «Нумерация»."
            )
        if pool is None:
            raise FinenumbersSyncError(
                "Внутренняя ошибка: не передан пул БД для локального источника Finenumbers."
            )

        await on_progress("30%", None, "Чтение реестра Минцифры и Оборудования РТУ…")
        snap = await _load_finenumbers_snapshot(
            pool,
            inns,
            max_expanded_numbers=self._max_expanded_numbers,
        )
        details = (
            f"ИНН {', '.join(snap.inns)}: диапазонов Минцифры — {snap.own_ranges_count} "
            f"(ёмкость {snap.effective_capacity}), в РТУ — {len(snap.purchased_n10s)}, "
            f"свободных — {snap.free_count}"
        )
        return snap, details

    async def fetch_free_numbers(
        self,
        session: _FinenumbersSnapshot,
        on_progress: ProgressCallback,
    ) -> ProviderFetchResult:
        items: list[RawNumberItem] = []
        purchased_set = session.purchased_set
        expected_free = session.free_count
        processed_since_yield = 0

        for lo, hi in session.effective_intervals:
            for n in range(lo, hi + 1):
                if n not in purchased_set:
                    items.append(
                        RawNumberItem(
                            full_number=f"7{n:010d}",
                            purchase_price=_ZERO_PRICE,
                            monthly_fee=_ZERO_PRICE,
                        )
                    )
                processed_since_yield += 1
                if processed_since_yield >= _EXPAND_YIELD_BATCH:
                    processed_since_yield = 0
                    pct = int(round((len(items) / max(1, expected_free)) * 100))
                    await on_progress(
                        f"{min(99, pct)}%",
                        len(items),
                        f"Сформировано свободных номеров: {len(items)} из {expected_free}",
                    )
                    await asyncio.sleep(0)

        details = (
            f"Сформировано из реестра Минцифры за вычетом РТУ: {len(items)} "
            f"(ёмкость по ИНН: {session.effective_capacity}, исключено РТУ: {len(purchased_set)})"
        )
        return ProviderFetchResult(items=items, details=details)

    async def fetch_purchased_numbers(
        self,
        session: _FinenumbersSnapshot,
        on_progress: ProgressCallback,
    ) -> ProviderFetchResult:
        items = [
            RawNumberItem(
                full_number=f"7{n:010d}",
                purchase_price=_ZERO_PRICE,
                monthly_fee=_ZERO_PRICE,
            )
            for n in session.purchased_n10s
        ]
        if items:
            await on_progress("100%", len(items), f"Найдено номеров в РТУ: {len(items)}")
        details = (
            f"Определено по Оборудованию РТУ и реестру Минцифры "
            f"(ИНН {', '.join(session.inns)}): {len(items)}"
        )
        return ProviderFetchResult(items=items, details=details)

    async def close_session(self, session: Any) -> None:
        return None
