from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Awaitable, Callable, Mapping, Protocol

_NON_DIGITS_RE = re.compile(r"\D+")
_DECIMAL_QUANT = Decimal("0.01")

ProgressCallback = Callable[[str, int | None, str | None], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class RawNumberItem:
    """Provider-agnostic phone number record before enrichment against Tariffs/Masks/Mintsifry."""

    full_number: str
    purchase_price: Decimal | None = None
    monthly_fee: Decimal | None = None


@dataclass(frozen=True, slots=True)
class ProviderFetchResult:
    """Result returned by a numbering provider for a free or purchased batch."""

    items: list[RawNumberItem]
    details: str


class NumberingProvider(Protocol):
    """Common adapter interface implemented by every external numbering API source."""

    id: str
    label: str

    def is_configured(self, raw_settings: Mapping[str, str]) -> tuple[bool, str]:
        """Return `(ready, reason)` indicating whether the source is enabled and has credentials."""
        ...

    async def open_session(
        self,
        raw_settings: Mapping[str, str],
        on_progress: ProgressCallback,
    ) -> tuple[Any, str]:
        """Authenticate and load reference data (projects/tariffs). Returns `(session, details)`."""
        ...

    async def fetch_free_numbers(
        self,
        session: Any,
        on_progress: ProgressCallback,
    ) -> ProviderFetchResult:
        """Fetch all available-to-purchase numbers with purchase and recurring prices."""
        ...

    async def fetch_purchased_numbers(
        self,
        session: Any,
        on_progress: ProgressCallback,
    ) -> ProviderFetchResult:
        """Fetch all purchased/routed numbers with purchase and recurring prices."""
        ...

    async def close_session(self, session: Any) -> None:
        """Release underlying HTTP client resources."""
        ...


def normalize_ru_phone(raw_code: Any = None, raw_number: Any = None) -> str | None:
    """Normalize provider code+number or full number into canonical 11-digit `7XXXXXXXXXX` when Russian."""
    code_digits = _NON_DIGITS_RE.sub("", str(raw_code or "").strip())
    num_digits = _NON_DIGITS_RE.sub("", str(raw_number or "").strip())

    if code_digits and num_digits:
        # Handle cases where `number` already includes full 10/11-digit phone number
        if len(num_digits) == 11 and num_digits[0] in ("7", "8"):
            combined = num_digits
        elif len(num_digits) == 10 and num_digits.startswith(code_digits):
            combined = num_digits
        else:
            if len(code_digits) == 4 and code_digits[0] in ("7", "8"):
                code_digits = code_digits[1:]
            combined = f"{code_digits}{num_digits}"
    else:
        combined = num_digits or code_digits

    if not combined:
        return None
    if len(combined) == 10:
        return f"7{combined}"
    if len(combined) == 11 and combined.startswith("8"):
        return f"7{combined[1:]}"
    if len(combined) == 11 and combined.startswith("7"):
        return combined
    return combined


def to_decimal_price(value: Any) -> Decimal | None:
    """Parse numeric or string price into Decimal quantized to 0.01, returning None if empty/invalid."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        return value.quantize(_DECIMAL_QUANT, rounding=ROUND_HALF_UP)
    if isinstance(value, (int, float)):
        try:
            dec = Decimal(str(value))
            if not dec.is_finite():
                return None
            return dec.quantize(_DECIMAL_QUANT, rounding=ROUND_HALF_UP)
        except InvalidOperation:
            return None
    text = str(value).strip()
    if not text:
        return None
    cleaned = text.replace("\u00a0", "").replace(" ", "").replace(",", ".")
    # Strip trailing currency symbols/words (e.g. "1000 RUB", "500₽", "100 руб.")
    m = re.match(r"^[+-]?\d+(?:\.\d+)?", cleaned)
    if not m:
        return None
    try:
        dec = Decimal(m.group(0))
        if not dec.is_finite():
            return None
        return dec.quantize(_DECIMAL_QUANT, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None
