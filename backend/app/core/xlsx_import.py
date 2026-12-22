from __future__ import annotations

import io
import math
import zipfile
from decimal import Decimal, InvalidOperation
from typing import Any, Sequence

from openpyxl import load_workbook

MAX_XLSX_IMPORT_BYTES = 25 * 1024 * 1024  # 25 MiB
MAX_XLSX_IMPORT_ROWS = 200_000
MAX_XLSX_ZIP_ENTRIES = 200
MAX_XLSX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024  # 200 MiB
MAX_XLSX_COMPRESSION_RATIO = 150.0
_XLSX_RATIO_CHECK_THRESHOLD_BYTES = 10 * 1024 * 1024  # enforce ratio limit above 10 MiB uncompressed
_ZIP_MAGIC = b"PK\x03\x04"


class XlsxImportError(ValueError):
    """Raised when an uploaded XLSX file fails format, header, or row validation."""


def normalize_header_label(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).strip().split()).lower().replace("ё", "е")


def clean_xlsx_text(value: Any) -> str | None:
    """Convert an Excel cell value to trimmed text, stripping trailing `.0` from whole-number floats."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "Да" if value else "Нет"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return format(value, "g")
    if isinstance(value, Decimal):
        if value == value.to_integral_value():
            return str(int(value))
        return format(value.normalize(), "f")
    text = str(value).strip()
    return text if text else None


def clean_xlsx_int(value: Any, *, field_label: str, row_num: int) -> int | None:
    """Parse an optional integer cell from Excel (supports ints, whole floats, spaces)."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise XlsxImportError(f"Строка {row_num}: столбец «{field_label}» должен содержать целое число.")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise XlsxImportError(
                f"Строка {row_num}: столбец «{field_label}» должен содержать целое число, получено {value!r}."
            )
        return int(value)
    text = str(value).strip().replace("\u00a0", "").replace(" ", "")
    if not text:
        return None
    try:
        dec = Decimal(text.replace(",", "."))
    except InvalidOperation as exc:
        raise XlsxImportError(
            f"Строка {row_num}: столбец «{field_label}» должен содержать целое число, получено {value!r}."
        ) from exc
    if dec != dec.to_integral_value():
        raise XlsxImportError(
            f"Строка {row_num}: столбец «{field_label}» должен содержать целое число, получено {value!r}."
        )
    return int(dec)


def clean_xlsx_decimal(value: Any, *, field_label: str, row_num: int) -> Decimal | None:
    """Parse an optional decimal number from Excel (supports dot or comma decimal separators)."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise XlsxImportError(f"Строка {row_num}: столбец «{field_label}» должен содержать число.")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise XlsxImportError(
                f"Строка {row_num}: столбец «{field_label}» должен содержать конечное число, получено {value!r}."
            )
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise XlsxImportError(
                f"Строка {row_num}: столбец «{field_label}» должен содержать конечное число, получено {value!r}."
            )
        return Decimal(str(value))
    text = str(value).strip().replace("\u00a0", "").replace(" ", "").replace(",", ".")
    if not text:
        return None
    try:
        dec = Decimal(text)
    except InvalidOperation as exc:
        raise XlsxImportError(
            f"Строка {row_num}: столбец «{field_label}» должен содержать число, получено {value!r}."
        ) from exc
    if not dec.is_finite():
        raise XlsxImportError(
            f"Строка {row_num}: столбец «{field_label}» должен содержать конечное число, получено {value!r}."
        )
    return dec


def _validate_xlsx_zip_safety(raw_bytes: bytes) -> None:
    """Inspect ZIP central directory before openpyxl unpacks it (defends against zip bombs)."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_XLSX_ZIP_ENTRIES:
                raise XlsxImportError(
                    f"Архив XLSX содержит слишком много файлов ({len(infos)}, максимум {MAX_XLSX_ZIP_ENTRIES})."
                )
            total_uncompressed = 0
            for info in infos:
                if info.file_size < 0 or info.file_size > MAX_XLSX_UNCOMPRESSED_BYTES:
                    raise XlsxImportError(
                        "Распакованный размер файла XLSX превышает допустимый лимит (200 МБ)."
                    )
                total_uncompressed += info.file_size
                if total_uncompressed > MAX_XLSX_UNCOMPRESSED_BYTES:
                    raise XlsxImportError(
                        "Суммарный распакованный размер файла XLSX превышает допустимый лимит (200 МБ)."
                    )
            if (
                total_uncompressed > _XLSX_RATIO_CHECK_THRESHOLD_BYTES
                and total_uncompressed > max(len(raw_bytes), 1) * MAX_XLSX_COMPRESSION_RATIO
            ):
                raise XlsxImportError(
                    "Подозрительно высокий коэффициент сжатия архива XLSX (файл отклонён политикой безопасности)."
                )
    except zipfile.BadZipFile as exc:
        raise XlsxImportError(f"Не удалось прочитать файл XLSX: {exc}") from exc


def parse_xlsx_table(
    raw_bytes: bytes,
    *,
    required_columns: Sequence[str],
    optional_columns: Sequence[str] = (),
    column_aliases: dict[str, Sequence[str]] | None = None,
) -> list[tuple[int, dict[str, Any]]]:
    """Stream-read the first worksheet of an XLSX file and map rows by Russian header labels.

    Returns a list of `(excel_row_number, {canonical_label: raw_cell_value})` skipping completely empty rows.
    """
    if not raw_bytes:
        raise XlsxImportError("Загруженный файл пуст.")
    if len(raw_bytes) > MAX_XLSX_IMPORT_BYTES:
        raise XlsxImportError("Файл слишком большой (максимум 25 МБ).")
    if not raw_bytes.startswith(_ZIP_MAGIC):
        raise XlsxImportError("Ожидается файл в формате Excel (.xlsx).")

    _validate_xlsx_zip_safety(raw_bytes)

    try:
        wb = load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
    except (zipfile.BadZipFile, KeyError, ValueError, OSError) as exc:
        raise XlsxImportError(f"Не удалось прочитать файл XLSX: {exc}") from exc

    try:
        if not wb.sheetnames:
            raise XlsxImportError("В файле XLSX отсутствуют листы.")
        ws = wb[wb.sheetnames[0]]

        alias_to_canonical: dict[str, str] = {}
        for col in (*required_columns, *optional_columns):
            alias_to_canonical[normalize_header_label(col)] = col
        if column_aliases:
            for canonical, aliases in column_aliases.items():
                for alias in aliases:
                    alias_to_canonical[normalize_header_label(alias)] = canonical

        row_iter = ws.iter_rows(values_only=True)
        header_row: tuple[Any, ...] | None = None
        header_row_idx = 0
        for idx, row in enumerate(row_iter, start=1):
            if row and any(cell is not None and str(cell).strip() != "" for cell in row):
                header_row = row
                header_row_idx = idx
                break

        if header_row is None:
            raise XlsxImportError("Лист XLSX не содержит строки заголовков.")

        col_indices: dict[str, int] = {}
        for col_idx, raw_header in enumerate(header_row):
            norm = normalize_header_label(raw_header)
            if not norm:
                continue
            canonical = alias_to_canonical.get(norm)
            if canonical is not None and canonical not in col_indices:
                col_indices[canonical] = col_idx

        missing = [col for col in required_columns if col not in col_indices]
        if missing:
            raise XlsxImportError(
                f"В файле XLSX отсутствуют обязательные столбцы: {', '.join(missing)}."
            )

        parsed_rows: list[tuple[int, dict[str, Any]]] = []
        for row_num, raw_row in enumerate(row_iter, start=header_row_idx + 1):
            if not raw_row:
                continue
            row_dict: dict[str, Any] = {}
            has_any_value = False
            row_len = len(raw_row)
            for canonical, col_idx in col_indices.items():
                val = raw_row[col_idx] if col_idx < row_len else None
                if val is not None and (not isinstance(val, str) or val.strip() != ""):
                    has_any_value = True
                row_dict[canonical] = val
            if not has_any_value:
                continue
            parsed_rows.append((row_num, row_dict))
            if len(parsed_rows) > MAX_XLSX_IMPORT_ROWS:
                raise XlsxImportError(
                    f"Превышен лимит строк для импорта XLSX (максимум {MAX_XLSX_IMPORT_ROWS})."
                )

        return parsed_rows
    finally:
        wb.close()
