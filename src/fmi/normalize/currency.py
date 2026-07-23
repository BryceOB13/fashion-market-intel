"""Currency validation, price text parsing and point-in-time conversion.

Implements the pricing rules of the Unified Schema sheet: currency is ISO
4217 and required whenever a price is populated, amounts are exact decimals,
and any conversion performed "as of" a date may only use rates dated no
later than that date (Metrics sheet point-in-time rule: no lookahead, ever).
Raw price strings are parsed for the normalized fields but are preserved
verbatim by the caller.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Iterable

# Active ISO 4217 alpha-3 currency codes.
ISO_4217_CODES: frozenset[str] = frozenset(
    """
    AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND
    BOB BRL BSD BTN BWP BYN BZD CAD CDF CHF CLP CNY COP CRC CUP CVE CZK DJF
    DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD GNF GTQ GYD HKD
    HNL HTG HUF IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW
    KWD KYD KZT LAK LBP LKR LRD LSL LYD MAD MDL MGA MKD MMK MNT MOP MRU MUR
    MVR MWK MXN MYR MZN NAD NGN NIO NOK NPR NZD OMR PAB PEN PGK PHP PKR PLN
    PYG QAR RON RSD RUB RWF SAR SBD SCR SDG SEK SGD SHP SLE SOS SRD SSP STN
    SVC SYP SZL THB TJS TMT TND TOP TRY TTD TWD TZS UAH UGX USD UYU UZS VES
    VND VUV WST XAF XCD XOF XPF YER ZAR ZMW ZWG
    """.split()
)

# Multi-character symbols must be checked before the bare dollar sign.
_SYMBOL_MAP: tuple[tuple[str, str], ...] = (
    ("US$", "USD"),
    ("CA$", "CAD"),
    ("C$", "CAD"),
    ("AU$", "AUD"),
    ("A$", "AUD"),
    ("NZ$", "NZD"),
    ("HK$", "HKD"),
    ("S$", "SGD"),
    ("NT$", "TWD"),
    ("R$", "BRL"),
    ("MX$", "MXN"),
    ("$", "USD"),
    ("£", "GBP"),
    ("€", "EUR"),
    ("¥", "JPY"),
    ("₩", "KRW"),
    ("₹", "INR"),
    ("₺", "TRY"),
    ("₽", "RUB"),
)

# Space-like characters that appear as digit-group separators in displayed
# prices: regular space, no-break space, thin space, narrow no-break space.
# Line breaks are excluded on purpose so one match never spans two prices.
_SPACE_CHARS = " \u00a0\u2009\u202f"
_AMOUNT_RE = re.compile(rf"\d(?:[\d.,'{_SPACE_CHARS}]*\d)?")
_CODE_RE = re.compile(r"\b([A-Za-z]{3})\b")


class LookaheadError(ValueError):
    """Raised when a conversion would use a rate dated after as_of."""


def validate_currency(code: str) -> str:
    """Return the uppercased ISO 4217 code or raise ValueError."""
    if not isinstance(code, str):
        raise ValueError(f"currency code must be a string, got {type(code).__name__}")
    normalized = code.strip().upper()
    if normalized not in ISO_4217_CODES:
        raise ValueError(f"{code!r} is not a known ISO 4217 currency code")
    return normalized


def is_valid_currency(code: str) -> bool:
    """True when code is a known ISO 4217 alpha-3 code."""
    return isinstance(code, str) and code.strip().upper() in ISO_4217_CODES


@dataclass(frozen=True)
class ParsedMoney:
    """A parsed price: exact decimal amount plus detected currency."""

    amount: Decimal
    currency: str | None
    raw: str


def _digits_to_decimal(num: str) -> Decimal:
    """Resolve locale separators in a digit string to a Decimal.

    When both separators appear, the rightmost one is the decimal mark.
    A single separator followed by exactly three digits in a grouped
    pattern is treated as a thousands separator; otherwise it is treated
    as the decimal mark.
    """
    for spacer in _SPACE_CHARS + "'":
        num = num.replace(spacer, "")
    if "." in num and "," in num:
        if num.rfind(",") > num.rfind("."):
            num = num.replace(".", "").replace(",", ".")
        else:
            num = num.replace(",", "")
    elif "," in num:
        parts = num.split(",")
        if len(parts) > 2 or (len(parts[-1]) == 3 and len(parts[0]) <= 3):
            num = num.replace(",", "")
        else:
            num = num.replace(",", ".")
    elif "." in num:
        parts = num.split(".")
        if len(parts) > 2 or (len(parts[-1]) == 3 and len(parts[0]) <= 3):
            num = num.replace(".", "")
    return Decimal(num)


def _detect_currency(text: str) -> str | None:
    for match in _CODE_RE.finditer(text):
        token = match.group(1)
        if token != token.upper() and token != token.lower():
            # Mixed-case three-letter words such as "Try" or "Top" are
            # prose, not displayed ISO 4217 codes, which sources render in
            # a single case ("EUR", "usd"). Skipping them prevents false
            # currency detection from listing titles.
            continue
        candidate = token.upper()
        if candidate in ISO_4217_CODES:
            return candidate
    for symbol, code in _SYMBOL_MAP:
        if symbol in text:
            return code
    return None


def parse_money(text: str | None) -> ParsedMoney | None:
    """Parse a displayed price string such as "$1,200" or "1.200,00 EUR".

    Returns None when no numeric amount is present. The currency is None
    when neither an ISO code nor a known symbol appears; it is never
    guessed from context.
    """
    if text is None:
        return None
    raw = str(text)
    match = _AMOUNT_RE.search(raw)
    if match is None:
        return None
    try:
        amount = _digits_to_decimal(match.group(0))
    except InvalidOperation:
        return None
    return ParsedMoney(amount=amount, currency=_detect_currency(raw), raw=raw)


@dataclass(frozen=True)
class FxRate:
    """One dated exchange rate: 1 unit of currency equals rate units of base."""

    currency: str
    base: str
    rate: Decimal
    as_of: date


def _as_date(value: date | datetime) -> date:
    if isinstance(value, datetime):
        return value.date()
    return value


def convert(
    amount: Decimal | int | str,
    ccy: str,
    base: str,
    rates: Iterable[FxRate],
    as_of: date | datetime,
) -> Decimal:
    """Convert amount from ccy to base using the latest rate dated <= as_of.

    Point-in-time rule: a value computed as of a date may only use rates
    available by that date. If rates exist for the pair but every one is
    dated after as_of, LookaheadError is raised rather than silently using
    future information.
    """
    ccy = validate_currency(ccy)
    base = validate_currency(base)
    value = Decimal(str(amount))
    if ccy == base:
        return value

    cutoff = _as_date(as_of)
    pair = [r for r in rates if r.currency.upper() == ccy and r.base.upper() == base]
    if not pair:
        raise ValueError(f"no exchange rates supplied for {ccy}->{base}")

    usable = [r for r in pair if _as_date(r.as_of) <= cutoff]
    if not usable:
        raise LookaheadError(
            f"all {ccy}->{base} rates are dated after {cutoff.isoformat()}; "
            "refusing to look ahead"
        )

    best = max(usable, key=lambda r: _as_date(r.as_of))
    return value * Decimal(str(best.rate))
