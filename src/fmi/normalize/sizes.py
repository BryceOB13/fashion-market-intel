"""Versioned size normalization.

Implements resale_listings.size_system and size_normalized from the Unified
Schema sheet: the displayed size_label stays verbatim, the normalized form
is derived with a versioned mapping, and anything the mapping cannot support
stays unknown rather than being guessed. Systems follow the controlled
size_system domain: US, UK, EU, JP, alpha, waist, footwear, one_size,
unknown. Footwear numeric sizes are normalized on the US scale under this
mapping version unless the label names another system explicitly.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from fmi.vocab.controlled_values import SizeSystem

SIZE_MAPPING_VERSION = "2026.07.0"

_ALPHA_MAP = {
    "xxxs": "XXXS",
    "xxs": "XXS",
    "xs": "XS",
    "extra small": "XS",
    "s": "S",
    "small": "S",
    "m": "M",
    "medium": "M",
    "l": "L",
    "large": "L",
    "xl": "XL",
    "extra large": "XL",
    "xxl": "XXL",
    "2xl": "XXL",
    "xxxl": "3XL",
    "3xl": "3XL",
    "4xl": "4XL",
}

_ONE_SIZE = {"one size", "one-size", "onesize", "os", "o/s", "free size", "unisize"}

_SYSTEM_PREFIXES = {
    "us": SizeSystem.US,
    "uk": SizeSystem.UK,
    "eu": SizeSystem.EU,
    "eur": SizeSystem.EU,
    "it": SizeSystem.EU,
    "fr": SizeSystem.EU,
    "de": SizeSystem.EU,
    "jp": SizeSystem.JP,
}

_PREFIX_RE = re.compile(r"^(us|uk|eur|eu|it|fr|de|jp)\.?\s*(\d{1,3}(?:\.\d)?)$")
_WAIST_X_RE = re.compile(r"^w?\s*(\d{2})\s*[x/]\s*l?\s*\d{2}$")
_WAIST_W_RE = re.compile(r"^(?:w\s*(\d{2})|(\d{2})\s*w)$")
_NUMBER_RE = re.compile(r"^\d{1,3}(?:\.\d)?$")

_FOOTWEAR_HINTS = ("footwear", "shoe", "sneaker", "boot", "loafer", "heel")
_BOTTOMS_HINTS = ("bottom", "denim", "jean", "pant", "trouser", "short", "waist")


@dataclass(frozen=True)
class SizeNormalization:
    """Normalized size beside the verbatim source label."""

    size_label_raw: str | None
    size_system: SizeSystem
    size_normalized: str | None
    mapping_version: str = field(default=SIZE_MAPPING_VERSION)


def _fold(text: str | None) -> str:
    if text is None:
        return ""
    return re.sub(r"\s+", " ", str(text).strip().lower())


def _num_text(raw: str) -> str:
    """Canonical numeric text: strip a trailing .0 but keep half sizes."""
    if raw.endswith(".0"):
        return raw[:-2]
    return raw


def _unknown(size_label: str | None) -> SizeNormalization:
    return SizeNormalization(size_label, SizeSystem.UNKNOWN, None)


def normalize_size(size_label: str | None, department: str | None = None) -> SizeNormalization:
    """Map a displayed size label plus department to system and normalized size.

    Unknown or unsupported labels stay unknown; the raw label is always
    preserved on the result.
    """
    label = _fold(size_label)
    dept = _fold(department)
    if not label:
        return _unknown(size_label)

    if label.startswith("size "):
        label = label[len("size "):]

    if label in _ONE_SIZE:
        return SizeNormalization(size_label, SizeSystem.ONE_SIZE, "one_size")

    if label in _ALPHA_MAP:
        return SizeNormalization(size_label, SizeSystem.ALPHA, _ALPHA_MAP[label])

    match = _WAIST_X_RE.match(label)
    if match:
        return SizeNormalization(size_label, SizeSystem.WAIST, match.group(1))
    match = _WAIST_W_RE.match(label)
    if match:
        waist = match.group(1) or match.group(2)
        return SizeNormalization(size_label, SizeSystem.WAIST, waist)

    footwear_dept = any(hint in dept for hint in _FOOTWEAR_HINTS)
    bottoms_dept = any(hint in dept for hint in _BOTTOMS_HINTS)

    match = _PREFIX_RE.match(label)
    if match:
        prefix, number = match.group(1), _num_text(match.group(2))
        system = _SYSTEM_PREFIXES[prefix]
        if system is SizeSystem.US and footwear_dept:
            # US-scale footwear sizes use the dedicated footwear system.
            return SizeNormalization(size_label, SizeSystem.FOOTWEAR, number)
        return SizeNormalization(size_label, system, number)

    if _NUMBER_RE.match(label):
        value = float(label)
        number = _num_text(label)
        if footwear_dept and 3 <= value <= 17:
            return SizeNormalization(size_label, SizeSystem.FOOTWEAR, number)
        if value <= 20 and value == int(value):
            return SizeNormalization(size_label, SizeSystem.US, number)
        if 32 <= value <= 60 and value == int(value):
            return SizeNormalization(size_label, SizeSystem.EU, number)
        if 21 <= value <= 31 and bottoms_dept:
            return SizeNormalization(size_label, SizeSystem.WAIST, number)
        # Mid-range bare numbers without department context are ambiguous
        # between waist and JP scales, so they stay unknown by design.
        return _unknown(size_label)

    return _unknown(size_label)
