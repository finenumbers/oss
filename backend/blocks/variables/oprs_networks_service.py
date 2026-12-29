from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Mapping, Sequence

import asyncpg
import httpx

from app.core.block_contract import BlockDefinition
from app.core.settings_store import get_group_settings_raw
from app.core.xlsx_import import XlsxImportError, clean_xlsx_text, parse_xlsx_table

logger = logging.getLogger("oss.variables.oprs_networks")

DIRECTORIES_GROUP_ID = "directories"
DADATA_FIND_PARTY_URL = "https://suggestions.dadata.ru/suggestions/api/4_1/rs/findById/party"
DADATA_NOT_FOUND_LABEL = "Не найден в DaData"

_OPRS_NETWORKS_LOCK_KEY = "block_variables.oprs_networks"
_INN_VALID_RE = re.compile(r"^(?:\d{10}|\d{12})$")
_WHITESPACE_RE = re.compile(r"[\s\u00a0]+")
_DADATA_CONCURRENCY = 5
_DADATA_MAX_RETRIES = 3


def _is_valid_ascii_header_token(value: str) -> bool:
    if not value:
        return False
    return all(33 <= ord(ch) <= 126 for ch in value)


def _default_dadata_transport() -> httpx.AsyncBaseTransport | None:
    return None


def parse_oprs_networks_xlsx_rows(raw_bytes: bytes) -> list[tuple[str, str]]:
    """Parse and validate strictly `Сеть` and `ИНН` columns from an uploaded XLSX file.

    Any other columns (including `Оператор связи`) are intentionally ignored so the operator
    name is always resolved via DaData API on import.
    """
    parsed_rows = parse_xlsx_table(
        raw_bytes,
        required_columns=("Сеть", "ИНН"),
        optional_columns=(),
    )
    if not parsed_rows:
        raise XlsxImportError("В файле XLSX нет строк с данными для загрузки.")

    rows: list[tuple[str, str]] = []
    for row_num, row_dict in parsed_rows:
        network = clean_xlsx_text(row_dict.get("Сеть"))
        if not network:
            raise XlsxImportError(f"Строка {row_num}: не заполнено обязательное поле «Сеть».")

        raw_inn = clean_xlsx_text(row_dict.get("ИНН"))
        if not raw_inn:
            raise XlsxImportError(f"Строка {row_num}: не заполнено обязательное поле «ИНН».")

        inn = _WHITESPACE_RE.sub("", raw_inn)
        if not _INN_VALID_RE.match(inn):
            if inn.isdigit() and len(inn) in (9, 11):
                raise XlsxImportError(
                    f"Строка {row_num}: некорректный ИНН {raw_inn!r} ({len(inn)} цифр; ожидается 10 или 12 цифр — "
                    "проверьте, что Excel не удалил ведущий ноль, и задайте текстовый формат ячейки)."
                )
            raise XlsxImportError(
                f"Строка {row_num}: некорректный ИНН {raw_inn!r} (ожидается 10 цифр для юрлица или 12 цифр для ИП)."
            )

        rows.append((network, inn))

    return rows


def extract_dadata_short_name(payload: Mapping[str, Any]) -> str | None:
    """Extract concise legal-entity name with OPF from a DaData `findById/party` response.

    Prefers `ACTIVE` + `MAIN` records and extracts `data.name.short_with_opf` (falling back
    to `suggestion.value` for ИП where `short_with_opf` is null, then `full_with_opf`).
    """
    raw_suggestions = payload.get("suggestions")
    if not isinstance(raw_suggestions, list) or not raw_suggestions:
        return None

    candidates = [item for item in raw_suggestions if isinstance(item, Mapping)]
    if not candidates:
        return None

    def _priority(item: Mapping[str, Any]) -> tuple[int, int]:
        data = item.get("data") if isinstance(item.get("data"), Mapping) else {}
        state = data.get("state") if isinstance(data.get("state"), Mapping) else {}
        status = str(state.get("status") or "").strip().upper()
        branch_type = str(data.get("branch_type") or "").strip().upper()
        return (
            0 if status == "ACTIVE" else 1,
            0 if branch_type == "MAIN" else 1,
        )

    candidates.sort(key=_priority)

    for chosen in candidates:
        data = chosen.get("data") if isinstance(chosen.get("data"), Mapping) else {}
        name_obj = data.get("name") if isinstance(data.get("name"), Mapping) else {}
        for raw_val in (
            name_obj.get("short_with_opf"),
            chosen.get("value"),
            name_obj.get("full_with_opf"),
            name_obj.get("short"),
            name_obj.get("full"),
        ):
            if isinstance(raw_val, str):
                cleaned = raw_val.strip()
                if cleaned:
                    return cleaned
    return None


async def lookup_operators_by_inns_dadata(
    inns: Sequence[str],
    api_key: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    concurrency: int = _DADATA_CONCURRENCY,
) -> dict[str, str]:
    """Resolve unique Russian INNs into short OPF legal names via DaData `findById/party`."""
    unique_inns = list(dict.fromkeys(inns))
    if not unique_inns:
        return {}

    cleaned_key = (api_key or "").strip()
    if not cleaned_key:
        raise XlsxImportError(
            "Не задан API-ключ DaData. Укажите API-ключ (Token) в настройках блока «Справочники» "
            "(секция «Авторизация в DaData API»)."
        )
    if not _is_valid_ascii_header_token(cleaned_key):
        raise XlsxImportError(
            "API-ключ (Token) DaData в настройках блока «Справочники» содержит недопустимые символы."
        )

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": f"Token {cleaned_key}",
        "User-Agent": "Finenumbers-OSS/0.1 (DaData-PartyLookup)",
    }
    timeout = httpx.Timeout(connect=10.0, read=15.0, write=10.0, pool=10.0)
    sem = asyncio.Semaphore(max(1, int(concurrency)))

    async with httpx.AsyncClient(
        headers=headers,
        timeout=timeout,
        follow_redirects=False,
        transport=transport,
    ) as client:

        async def _lookup_one(inn: str) -> tuple[str, str]:
            body: dict[str, Any] = {"query": inn, "count": 5}
            if len(inn) == 10:
                body["branch_type"] = "MAIN"

            async with sem:
                last_exc: Exception | None = None
                for attempt in range(_DADATA_MAX_RETRIES):
                    try:
                        resp = await client.post(DADATA_FIND_PARTY_URL, json=body)
                    except httpx.TimeoutException as exc:
                        last_exc = exc
                        if attempt + 1 < _DADATA_MAX_RETRIES:
                            await asyncio.sleep(0.35 * (2**attempt))
                            continue
                        raise XlsxImportError(
                            f"Таймаут обращения к DaData API при проверке ИНН {inn}. Повторите импорт позже."
                        ) from exc
                    except httpx.RequestError as exc:
                        last_exc = exc
                        if attempt + 1 < _DADATA_MAX_RETRIES:
                            await asyncio.sleep(0.35 * (2**attempt))
                            continue
                        raise XlsxImportError(
                            f"Не удалось подключиться к DaData API при проверке ИНН {inn} ({type(exc).__name__})."
                        ) from exc

                    if 300 <= resp.status_code < 400:
                        raise XlsxImportError(
                            f"DaData API вернул неожиданный редирект (HTTP {resp.status_code})."
                        )
                    if resp.status_code == 401:
                        raise XlsxImportError(
                            "API-ключ (Token) отклонён DaData (HTTP 401). Проверьте ключ в настройках блока «Справочники»."
                        )
                    if resp.status_code == 403:
                        raise XlsxImportError(
                            "Доступ к DaData API запрещён (HTTP 403 — неверный ключ, исчерпан лимит или ограничение тарифа). "
                            "Проверьте настройки блока «Справочники»."
                        )
                    if resp.status_code == 429 or 500 <= resp.status_code < 600:
                        if attempt + 1 < _DADATA_MAX_RETRIES:
                            await asyncio.sleep(0.35 * (2**attempt))
                            continue
                        raise XlsxImportError(
                            f"DaData API временно недоступен (HTTP {resp.status_code}). Повторите импорт позже."
                        )
                    if resp.status_code != 200:
                        raise XlsxImportError(
                            f"DaData API вернул неожиданный статус HTTP {resp.status_code} для ИНН {inn}."
                        )

                    try:
                        data = resp.json()
                    except ValueError as exc:
                        raise XlsxImportError(
                            f"DaData API вернул некорректный ответ (не JSON) для ИНН {inn}."
                        ) from exc
                    if not isinstance(data, Mapping):
                        raise XlsxImportError(
                            f"DaData API вернул некорректную структуру ответа для ИНН {inn}."
                        )

                    operator_name = extract_dadata_short_name(data)
                    return inn, operator_name or DADATA_NOT_FOUND_LABEL

                raise XlsxImportError(
                    f"Не удалось получить ответ DaData API для ИНН {inn}: {last_exc}"
                )

        pairs = await asyncio.gather(*(_lookup_one(inn) for inn in unique_inns))

    return dict(pairs)


async def import_oprs_networks_xlsx(
    pool: asyncpg.Pool,
    _block: BlockDefinition,
    raw_bytes: bytes,
    mode: str,
    *,
    dadata_transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Import `Сеть` and `ИНН` from XLSX, resolving `Оператор связи` via DaData API."""
    parsed_rows = await asyncio.to_thread(parse_oprs_networks_xlsx_rows, raw_bytes)
    if not parsed_rows:
        raise XlsxImportError("В файле XLSX нет валидных строк для загрузки.")

    dir_settings = await get_group_settings_raw(pool, DIRECTORIES_GROUP_ID)
    api_key = (dir_settings.get("dadata_api_key") or "").strip()

    effective_transport = (
        dadata_transport if dadata_transport is not None else _default_dadata_transport()
    )
    unique_inns = list(dict.fromkeys(inn for _network, inn in parsed_rows))
    operators_by_inn = await lookup_operators_by_inns_dadata(
        unique_inns,
        api_key,
        transport=effective_transport,
    )

    records: list[tuple[str, str, str]] = [
        (network, inn, operators_by_inn[inn]) for network, inn in parsed_rows
    ]
    not_found_inns = [inn for inn in unique_inns if operators_by_inn[inn] == DADATA_NOT_FOUND_LABEL]
    not_found_rows = sum(1 for _net, _inn, op in records if op == DADATA_NOT_FOUND_LABEL)

    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", _OPRS_NETWORKS_LOCK_KEY)
            if mode == "replace":
                await conn.execute("DELETE FROM block_variables.oprs_networks")
                await conn.execute(
                    "ALTER SEQUENCE block_variables.oprs_networks_id_seq RESTART WITH 1"
                )
            await conn.copy_records_to_table(
                "oprs_networks",
                schema_name="block_variables",
                records=records,
                columns=("network", "inn", "operator"),
            )
            total = int(
                await conn.fetchval("SELECT COUNT(*) FROM block_variables.oprs_networks") or 0
            )
        await conn.execute("ANALYZE block_variables.oprs_networks")

    from blocks.rtu_cdr.details_service import enqueue_rtu_cdr_marking_current_month_recalc

    await enqueue_rtu_cdr_marking_current_month_recalc(pool, reason="OPRS networks XLSX import")

    if mode == "append":
        summary = f"Добавлено строк: {len(records)} (всего в таблице: {total})"
    else:
        summary = f"Таблица заменена: загружено {len(records)} строк"
    if not_found_rows:
        summary += f"; не найдено в DaData: {not_found_rows} (ИНН: {len(not_found_inns)})"

    logger.info(
        "Imported OPRS networks XLSX (mode=%s): imported=%d, unique_inns=%d, not_found_inns=%d, total=%d",
        mode,
        len(records),
        len(unique_inns),
        len(not_found_inns),
        total,
    )
    return {
        "row_count": total,
        "imported": len(records),
        "unique_inns": len(unique_inns),
        "not_found_inns": not_found_inns,
        "summary": summary,
    }
