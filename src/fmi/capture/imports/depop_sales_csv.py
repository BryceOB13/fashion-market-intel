"""Authorized Depop seller sales export importer (Source Mappings sheet, Depop rows).

Maps the seller's own sales download CSV (availability E, owned sold) to
sale_events rows: sold_at with an explicit precision, sold_price,
currency and quantity. This is the only sanctioned route to Depop sold
events; platform-wide sales are never inferred from public asks.

Privacy rule (Source Mappings, Depop buyer_username row): buyer identity
is EXCLUDED by default. When a legitimate join requires it, the caller
can opt in to an irreversible SHA-256 hash of the username; the raw
username never appears in the output either way.

Every produced row carries evidence_observation_id lineage, a
placeholder UUID standing for the raw_observations record of the export
file itself. Registering that observation (source_record_type order,
content_sha256 of the CSV) is the caller's responsibility; the id here
guarantees the rows are born with the mandatory lineage slot filled.
"""

from __future__ import annotations

import csv
import hashlib
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timezone, tzinfo
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from fmi.vocab.controlled_values import SoldAtPrecision

DEFAULT_SOURCE = "Depop"

# Normalized header aliases seen across Depop sales download exports.
# Matching is case-insensitive on stripped headers; underscores and
# spaces are interchangeable. Extend here rather than guessing per file.
COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "sold_at": ("sold at", "date and time of sale", "sale datetime"),
    "sold_at_date": ("date of sale", "sale date", "sold date", "date"),
    "sold_at_time": ("time of sale", "sale time", "sold time", "time"),
    "sold_price": ("item price", "sold price", "price", "sale price"),
    "currency": ("currency", "currency code"),
    "quantity": ("quantity", "qty", "items sold"),
    "listing_id": ("listing id", "item id", "product id", "listing url", "item url"),
    "buyer_username": ("buyer", "buyer username", "username of buyer", "buyer name"),
}

# Currency symbols stripped from price text before Decimal parsing. The
# symbol is never used to infer the currency; currency comes only from
# the currency column or an explicit default_currency argument.
_PRICE_STRIP_CHARS = "$£€¥ ,"


class DepopImportError(ValueError):
    """A sales export row cannot be mapped without guessing."""


@dataclass
class DepopSalesReport:
    """Outcome of map_export_rows: mapped rows plus per-row errors."""

    rows: list[dict]
    errors: list[str]

    @property
    def ok(self) -> bool:
        return not self.errors


def _normalize_header(name: str) -> str:
    return " ".join(name.strip().lower().replace("_", " ").split())


def resolve_columns(fieldnames: list[str]) -> dict[str, str]:
    """Map canonical keys to the export's actual header names."""
    normalized = {_normalize_header(name): name for name in fieldnames if name}
    resolved: dict[str, str] = {}
    for canonical, aliases in COLUMN_ALIASES.items():
        candidates = (canonical.replace("_", " "),) + aliases
        for alias in candidates:
            actual = normalized.get(_normalize_header(alias))
            if actual is not None:
                resolved[canonical] = actual
                break
    return resolved


def read_csv(path: str | Path) -> list[dict]:
    """Read the sales export into dicts, mapping empty strings to None."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        rows: list[dict] = []
        for raw in reader:
            row: dict[str, Any] = {}
            for key, value in raw.items():
                if key is None:
                    continue
                if isinstance(value, str):
                    value = value.strip()
                row[key] = value if value not in ("", None) else None
            rows.append(row)
    return rows


def hash_buyer_username(username: str) -> str:
    """Irreversible SHA-256 digest of a buyer username (privacy rule)."""
    return hashlib.sha256(username.strip().encode("utf-8")).hexdigest()


def _parse_price(value: str) -> Decimal:
    cleaned = str(value).strip()
    for ch in _PRICE_STRIP_CHARS:
        cleaned = cleaned.replace(ch, "")
    try:
        amount = Decimal(cleaned)
    except InvalidOperation as exc:
        raise DepopImportError(f"price {value!r} does not parse as a decimal") from exc
    if amount < 0:
        raise DepopImportError(f"price {value!r} is negative")
    return amount


def _parse_sold_at(
    combined: str | None,
    date_text: str | None,
    time_text: str | None,
    tz: tzinfo,
) -> tuple[datetime, str]:
    """Parse the export's sale time into (aware datetime, precision).

    Precision is exact only when the export supplies a time of day; a
    date-only export yields precision date anchored at midnight. Exact
    timestamps are never invented (Collection Standard step 10).
    """
    from dateutil import parser as date_parser

    if combined:
        try:
            parsed = date_parser.parse(combined)
        except (ValueError, OverflowError) as exc:
            raise DepopImportError(f"sold_at {combined!r} does not parse") from exc
        has_time = parsed.time() != time(0, 0) or (
            "T" in combined or ":" in combined
        )
        precision = SoldAtPrecision.EXACT.value if has_time else SoldAtPrecision.DATE.value
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=tz)
        return parsed, precision

    if not date_text:
        raise DepopImportError("row has no sale date")
    try:
        day: date = date_parser.parse(date_text).date()
    except (ValueError, OverflowError) as exc:
        raise DepopImportError(f"sale date {date_text!r} does not parse") from exc

    if time_text:
        try:
            moment = date_parser.parse(time_text).time()
        except (ValueError, OverflowError) as exc:
            raise DepopImportError(f"sale time {time_text!r} does not parse") from exc
        return datetime.combine(day, moment, tzinfo=tz), SoldAtPrecision.EXACT.value

    return datetime.combine(day, time(0, 0), tzinfo=tz), SoldAtPrecision.DATE.value


def map_export_rows(
    rows: list[dict],
    *,
    source: str = DEFAULT_SOURCE,
    include_buyer_hash: bool = False,
    default_currency: str | None = None,
    evidence_observation_id: str | None = None,
    export_timezone: tzinfo = timezone.utc,
) -> DepopSalesReport:
    """Map authorized sales export rows to sale_events-shaped dicts.

    Each output dict carries the sale_events fields from the Unified
    Schema: sale_event_id, source, listing_id, product_id, variant_id,
    sold_at, sold_at_precision, sold_price, currency, quantity and
    evidence_observation_id. quantity defaults to 1 because a Depop
    sales export line is a single item, which satisfies the schema rule
    that 1 is defaulted only when platform semantics guarantee one item.

    buyer_username is excluded by default. With include_buyer_hash=True
    an extra buyer_username_hash key (irreversible SHA-256) is added for
    legitimate joins; it is not a sale_events column and the raw
    username is never emitted.

    evidence_observation_id is the placeholder lineage id for the raw
    export observation; one is generated for the whole file when not
    supplied. export_timezone is applied to naive export timestamps
    because the CSV does not carry an offset; pass the shop's timezone
    when it is known.
    """
    resolved = resolve_columns(list(rows[0].keys())) if rows else {}
    evidence_id = evidence_observation_id or str(uuid.uuid4())

    report = DepopSalesReport(rows=[], errors=[])
    for index, raw in enumerate(rows):
        def col(name: str) -> Any:
            actual = resolved.get(name)
            return raw.get(actual) if actual else None

        try:
            sold_at, precision = _parse_sold_at(
                col("sold_at"), col("sold_at_date"), col("sold_at_time"), export_timezone
            )
            price_text = col("sold_price")
            if price_text is None:
                raise DepopImportError("row has no sold price")
            sold_price = _parse_price(price_text)
            currency = col("currency") or default_currency
            if currency is None:
                raise DepopImportError(
                    "currency is required: no currency column and no default_currency"
                )
            currency = str(currency).strip().upper()
            if not (len(currency) == 3 and currency.isalpha()):
                raise DepopImportError(f"currency {currency!r} is not a 3-letter ISO code")
            quantity_text = col("quantity")
            quantity = int(str(quantity_text)) if quantity_text is not None else 1
        except DepopImportError as exc:
            report.errors.append(f"row {index}: {exc}")
            continue

        row: dict[str, Any] = {
            "sale_event_id": str(uuid.uuid4()),
            "source": source,
            "listing_id": str(col("listing_id")) if col("listing_id") is not None else None,
            "product_id": None,
            "variant_id": None,
            "sold_at": sold_at,
            "sold_at_precision": precision,
            "sold_price": sold_price,
            "currency": currency,
            "quantity": quantity,
            "evidence_observation_id": evidence_id,
        }
        if include_buyer_hash:
            buyer = col("buyer_username")
            row["buyer_username_hash"] = (
                hash_buyer_username(str(buyer)) if buyer is not None else None
            )
        report.rows.append(row)
    return report


def import_sales_csv(
    path: str | Path,
    **kwargs: Any,
) -> DepopSalesReport:
    """Read and map an authorized Depop sales export in one call."""
    return map_export_rows(read_csv(path), **kwargs)
