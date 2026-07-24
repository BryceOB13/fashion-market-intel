"""Adapter base classes and HTML helpers (Source Mappings and Source Overview sheets).

A SourceAdapter turns one captured page (HTML plus the URL it was fetched
from and the observation time) into a flat intake row keyed by the Data
Intake sheet column contract, plus QA flags. Parsing uses only the standard
library: JSON-LD blocks are preferred, then labeled visible text, then
narrow class-based regexes. Selectors and regexes live in class-level
versioned constants and every adapter carries an ADAPTER_VERSION string so
selector changes go through change control (LLM and Exa sheet, step 17).

Hard rules enforced here for every adapter:
- Page adapters never emit sold_at. Asks and sales are separate facts, and
  a public page that shows a sold state without a source-supplied sale time
  must leave sold_at NULL (sold_at_precision may say "unknown").
- sold_price is only allowed together with an explicit sold status.
- Missing fields stay None. Raw source language is preserved beside any
  normalized value.
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from html import unescape
from html.parser import HTMLParser
from typing import Any, ClassVar

from fmi.spec import intake_columns, source_mappings
from fmi.vocab.controlled_values import (
    CaptureMethod,
    ListingStatus,
    SourceRecordType,
    TimestampPrecision,
)


class AdapterContractError(ValueError):
    """Raised when a parsed row violates the intake contract or a never-rule."""


@dataclass
class ParsedObservation:
    """One parsed page: a flat intake row plus QA flags.

    intake_row is keyed exactly by fmi.spec.intake_columns(), in sheet
    order. qa_flags carries adapter-detected quality conditions such as
    ISO/trade titles or aggregate product surfaces.
    """

    intake_row: dict[str, Any]
    qa_flags: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# stdlib HTML helpers (no bs4; html.parser and regex over structure only)
# ---------------------------------------------------------------------------


class _JsonLdCollector(HTMLParser):
    """Collect the raw text of every script type="application/ld+json" block."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[str] = []
        self._active = False
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "script":
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if attr_map.get("type", "").strip().lower() == "application/ld+json":
            self._active = True
            self._buf = []

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._active:
            self.blocks.append("".join(self._buf))
            self._active = False
            self._buf = []

    def handle_data(self, data: str) -> None:
        if self._active:
            self._buf.append(data)


def extract_json_ld(html: str) -> list[Any]:
    """Parse every JSON-LD block in the page; invalid JSON blocks are skipped."""
    collector = _JsonLdCollector()
    collector.feed(html)
    collector.close()
    docs: list[Any] = []
    for block in collector.blocks:
        try:
            doc = json.loads(block)
        except ValueError:
            continue
        if isinstance(doc, list):
            docs.extend(doc)
        else:
            docs.append(doc)
    return docs


def find_json_ld(html: str, type_name: str) -> dict | None:
    """Return the first JSON-LD document whose @type matches, or None."""
    for doc in extract_json_ld(html):
        if isinstance(doc, dict) and doc.get("@type") == type_name:
            return doc
    return None


_RX_NEXT_DATA = re.compile(
    r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S | re.I
)


def extract_next_data(html: str) -> dict | None:
    """Parse the Next.js __NEXT_DATA__ hydration payload, or None.

    Many production React sites (confirmed live for Grailed and GOAT
    during adapter calibration) embed their full server-rendered page
    state as this script tag so the client can hydrate without a second
    fetch. It is the same plaintext JSON the site sends to every visitor
    and is generally far more complete and precise than guessing at CSS
    class names, which are typically build-hashed and unstable across
    deploys. Prefer this payload over class-based extraction whenever it
    is present; invalid or missing JSON returns None so callers fall back
    to JSON-LD or labeled text.
    """
    match = _RX_NEXT_DATA.search(html)
    if not match:
        return None
    try:
        doc = json.loads(match.group(1))
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def dig(obj: Any, *path: str) -> Any:
    """Walk a chain of dict keys, returning None at the first miss."""
    current = obj
    for key in path:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


_BLOCK_TAGS = {
    "p", "div", "li", "ul", "ol", "table", "tr", "br", "hr", "title",
    "h1", "h2", "h3", "h4", "h5", "h6",
    "section", "article", "header", "footer", "nav", "blockquote", "time",
}


class _VisibleTextCollector(HTMLParser):
    """Collect visible text, skipping script and style content."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in ("script", "style"):
            self._skip_depth += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("script", "style"):
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.parts.append(data)


def visible_text(html: str) -> str:
    """Visible page text, one trimmed line per block element, blanks dropped."""
    collector = _VisibleTextCollector()
    collector.feed(html)
    collector.close()
    raw = "".join(collector.parts)
    lines = []
    for line in raw.split("\n"):
        line = re.sub(r"[ \t  ]+", " ", line).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def strip_tags(fragment: str) -> str:
    """Remove markup from an HTML fragment and collapse whitespace."""
    text = re.sub(r"<[^>]+>", " ", fragment)
    return re.sub(r"\s+", " ", unescape(text)).strip()


def _class_token_rx(class_name: str) -> re.Pattern[str]:
    """Regex for an element whose class attribute contains the whole token.

    Token matching is exact, so "price" does not match an element whose
    class is "sold-price" or "price-block".
    """
    return re.compile(
        rf"<([a-zA-Z][a-zA-Z0-9]*)[^>]*class=\"(?:[^\"]*\s)?"
        rf"{re.escape(class_name)}(?:\s[^\"]*)?\"[^>]*>(.*?)</\1>",
        re.S,
    )


def class_fragment(html: str, class_name: str) -> str | None:
    """Visible text of the first element carrying the given class token."""
    match = _class_token_rx(class_name).search(html)
    return strip_tags(match.group(2)) if match else None


def class_fragment_html(html: str, class_name: str) -> str | None:
    """Inner HTML of the first element carrying the given class token."""
    match = _class_token_rx(class_name).search(html)
    return match.group(2) if match else None


def class_fragments(html: str, class_name: str) -> list[str]:
    """Visible texts of every element carrying the given class token."""
    return [
        strip_tags(m.group(2))
        for m in _class_token_rx(class_name).finditer(html)
        if strip_tags(m.group(2))
    ]


def labeled_line(text: str, label: str) -> str | None:
    """Return the full visible-text line that starts with the given label."""
    rx = re.compile(rf"^{re.escape(label)}\b.*$", re.IGNORECASE | re.MULTILINE)
    match = rx.search(text)
    return match.group(0).strip() if match else None


def labeled_value(text: str, label: str) -> str | None:
    """Return the value that follows a leading label on a visible-text line.

    Matches lines shaped like "Label: value" or "Label value". The label
    must start the line, so "Price" does not match a "Sold Price" line.
    """
    rx = re.compile(
        rf"^{re.escape(label)}\s*:?\s*(\S.*)$", re.IGNORECASE | re.MULTILINE
    )
    match = rx.search(text)
    return match.group(1).strip() if match else None


def parse_breadcrumbs(html: str) -> list[str]:
    """Anchor texts inside the first nav element with a breadcrumb class."""
    block = re.search(
        r"<nav[^>]*class=\"[^\"]*breadcrumbs?[^\"]*\"[^>]*>(.*?)</nav>",
        html,
        re.S | re.I,
    )
    if not block:
        return []
    crumbs = []
    for anchor in re.findall(r"<a[^>]*>(.*?)</a>", block.group(1), re.S | re.I):
        text = strip_tags(anchor)
        if text:
            crumbs.append(text)
    return crumbs


# Currency handling. Codes win over symbols; multi-character symbols are
# checked before "$" so "US$" and "C$" resolve correctly.
_RX_CURRENCY_CODE = re.compile(r"\b(USD|EUR|GBP|JPY|CAD|AUD|CHF|CNY|KRW)\b")
_CURRENCY_SYMBOLS: tuple[tuple[str, str], ...] = (
    ("US$", "USD"),
    ("C$", "CAD"),
    ("A$", "AUD"),
    ("$", "USD"),
    ("€", "EUR"),
    ("£", "GBP"),
    ("¥", "JPY"),
)
_RX_AMOUNT = re.compile(r"\d(?:[\d.,   ]*\d)?")


def detect_currency(raw: str | None) -> str | None:
    """ISO currency code from an explicit code or a symbol, else None."""
    if not raw:
        return None
    text = unescape(str(raw))
    code = _RX_CURRENCY_CODE.search(text)
    if code:
        return code.group(1)
    for symbol, iso in _CURRENCY_SYMBOLS:
        if symbol in text:
            return iso
    return None


def parse_price(raw: str | None) -> tuple[str | None, str | None]:
    """Locale-aware price parse: (decimal string, ISO currency), Nones on failure.

    Handles US style "1,234.56", European style "1.234,56" and French style
    "1 234,56" (regular, no-break or narrow no-break spaces as thousands
    separators). A single comma followed by one or two digits is read as a
    decimal comma; comma groups of three digits are thousands separators.
    The numeric result is a canonical decimal string with no trailing zeros.
    """
    if raw is None:
        return (None, None)
    text = unescape(str(raw)).strip()
    if not text:
        return (None, None)
    currency = detect_currency(text)
    match = _RX_AMOUNT.search(text)
    if not match:
        return (None, currency)
    token = (
        match.group(0)
        .replace(" ", "")
        .replace(" ", "")
        .replace(" ", "")
    )
    if "," in token and "." in token:
        if token.rfind(",") > token.rfind("."):
            token = token.replace(".", "").replace(",", ".")
        else:
            token = token.replace(",", "")
    elif "," in token:
        head, _, tail = token.rpartition(",")
        if token.count(",") == 1 and len(tail) != 3:
            token = head + "." + tail
        else:
            token = token.replace(",", "")
    elif token.count(".") > 1:
        token = token.replace(".", "")
    try:
        amount = Decimal(token)
    except InvalidOperation:
        return (None, currency)
    canonical = format(amount, "f")
    if "." in canonical:
        canonical = canonical.rstrip("0").rstrip(".")
    return (canonical, currency)


def parse_count(raw: str | None) -> int | None:
    """First integer in a text like "1,024 sold", or None."""
    if not raw:
        return None
    match = re.search(r"\d[\d,]*", str(raw))
    if not match:
        return None
    return int(match.group(0).replace(",", ""))


def parse_date_text(raw: str | None) -> str | None:
    """ISO date from unambiguous date text such as "12 May 2023", else None."""
    if not raw:
        return None
    from dateutil import parser as date_parser

    try:
        parsed = date_parser.parse(raw.strip(), fuzzy=False)
    except (ValueError, OverflowError):
        return None
    return parsed.date().isoformat()


# ---------------------------------------------------------------------------
# intake row helpers
# ---------------------------------------------------------------------------


def set_money(
    row: dict[str, Any], column: str, raw: str | None, qa_flags: list[str]
) -> str | None:
    """Parse a labeled price fragment into one normalized money column.

    The row-level currency column is filled from the first parsed price;
    a later price in a different currency raises a currency_conflict QA
    flag instead of silently overwriting. Returns the decimal string that
    was stored, or None when the fragment holds no parseable amount.
    """
    amount, currency = parse_price(raw)
    if amount is None:
        return None
    row[column] = amount
    if currency:
        if row.get("currency") is None:
            row["currency"] = currency
        elif row["currency"] != currency and "currency_conflict" not in qa_flags:
            qa_flags.append("currency_conflict")
    return amount


def add_note(row: dict[str, Any], text: str) -> None:
    """Append a short human-readable note to evidence_notes."""
    existing = row.get("evidence_notes")
    row["evidence_notes"] = text if not existing else f"{existing}; {text}"


def set_extras(row: dict[str, Any], **extras: Any) -> None:
    """Merge structured source-native extras into the raw_json column.

    raw_json holds a JSON object of parsed source-native structures (brand
    lists, price label maps, look lists, seller metrics) so that exact
    source language survives next to the normalized flat columns.
    """
    current: dict[str, Any] = {}
    if row.get("raw_json"):
        try:
            loaded = json.loads(row["raw_json"])
            if isinstance(loaded, dict):
                current = loaded
        except ValueError:
            current = {}
    current.update({k: v for k, v in extras.items() if v is not None})
    row["raw_json"] = json.dumps(current, ensure_ascii=False, sort_keys=True)


class SourceAdapter(ABC):
    """One per-source page adapter (one Source Mappings sheet section).

    Subclasses set SOURCE to the exact Source Mappings source name (or the
    Source Overview service name when the source has no mapping rows) and
    bump ADAPTER_VERSION whenever a selector, regex or mapping decision
    changes (LLM and Exa sheet, step 17 change control).
    """

    SOURCE: ClassVar[str] = ""
    ADAPTER_VERSION: ClassVar[str] = ""
    CAPTURE_METHOD: ClassVar[str] = CaptureMethod.PLAYWRIGHT_PAGE.value
    SOURCE_RECORD_TYPE: ClassVar[str] = SourceRecordType.LISTING.value
    # Public page adapters never emit sold_at; explicit sale times come only
    # from an authorized export or API handled by a different module.
    EMITS_SOLD_AT: ClassVar[bool] = False

    @abstractmethod
    def parse(self, html: str, url: str, observed_at: datetime) -> ParsedObservation:
        """Parse one captured page into a ParsedObservation."""

    def mappings(self) -> list[dict]:
        """This source's rows from the Source Mappings sheet."""
        return source_mappings(self.SOURCE)

    def mapped_canonical_fields(self) -> set[str]:
        return {row["canonical_field"] for row in self.mappings()}

    def blank_intake_row(self, url: str, observed_at: datetime) -> dict[str, Any]:
        """A fresh all-None intake row with capture context filled in."""
        row: dict[str, Any] = {column: None for column in intake_columns()}
        row["source"] = self.SOURCE
        row["capture_method"] = self.CAPTURE_METHOD
        row["source_record_type"] = self.SOURCE_RECORD_TYPE
        row["requested_url"] = url
        row["final_url"] = url
        row["observed_at"] = observed_at.isoformat()
        return row

    def finalize(
        self, row: dict[str, Any], qa_flags: list[str]
    ) -> ParsedObservation:
        """Validate the never-rules and the column contract, then package.

        Raises AdapterContractError when the row has wrong keys, carries a
        sold_at from a page adapter, or carries a sold_price without an
        explicit sold status.
        """
        columns = intake_columns()
        missing = [c for c in columns if c not in row]
        extra = [k for k in row if k not in columns]
        if missing or extra:
            raise AdapterContractError(
                f"{self.SOURCE}: intake row does not match the contract "
                f"(missing={missing}, extra={extra})"
            )
        if not self.EMITS_SOLD_AT and (
            row.get("sold_at") is not None or row.get("sold_at_raw") is not None
        ):
            raise AdapterContractError(
                f"{self.SOURCE}: page adapters never emit sold_at; explicit "
                "sale times come only from an authorized source"
            )
        if row.get("sold_price") is not None and row.get("status") != ListingStatus.SOLD.value:
            raise AdapterContractError(
                f"{self.SOURCE}: sold_price requires an explicit sold status; "
                "an ask is never a sale"
            )
        add_note(row, f"adapter={self.SOURCE}:{self.ADAPTER_VERSION}")
        ordered = {column: row[column] for column in columns}
        return ParsedObservation(intake_row=ordered, qa_flags=list(qa_flags))

    # Shared mapping conveniences -------------------------------------------

    @staticmethod
    def set_relative_time(
        row: dict[str, Any], column_prefix: str, raw_line: str | None
    ) -> None:
        """Store relative time text raw with precision "relative".

        Never converts relative text into an invented timestamp; the
        normalized column stays None and only the raw text is kept.
        """
        if not raw_line:
            return
        row[f"{column_prefix}_raw"] = raw_line
        precision_column = f"{column_prefix}_precision"
        if precision_column in row:
            row[precision_column] = TimestampPrecision.RELATIVE.value


SIZE_SYSTEM_TOKENS: tuple[tuple[str, str], ...] = (
    ("US", "US"),
    ("UK", "UK"),
    ("EU", "EU"),
    ("FR", "EU"),
    ("IT", "EU"),
    ("JP", "JP"),
)


def infer_size_system(size_label: str | None) -> str | None:
    """Coarse size-system inference from tokens in the displayed size label."""
    if not size_label:
        return None
    tokens = set(re.findall(r"[A-Z]{2}", size_label.upper()))
    for token, system in SIZE_SYSTEM_TOKENS:
        if token in tokens:
            return system
    return None
