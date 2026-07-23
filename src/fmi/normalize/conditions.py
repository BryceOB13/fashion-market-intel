"""Versioned condition normalization.

Implements resale_listings.condition_norm from the Unified Schema sheet
(new, new_with_tags, like_new, excellent, good, fair, poor, unknown) and
the Source Mappings sheet instruction to map source condition labels to the
canonical scale without discarding the source value. The mapping is
versioned; labels the mapping does not cover stay unknown.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from fmi.vocab.controlled_values import ConditionNorm

CONDITION_MAPPING_VERSION = "2026.07.0"


def _fold(text: str | None) -> str:
    """Lowercase and collapse separators so label variants share one key."""
    if text is None:
        return ""
    folded = str(text).strip().lower()
    folded = re.sub(r"[-_,/.]+", " ", folded)
    return re.sub(r"\s+", " ", folded).strip()


# Per-source label maps, keyed by folded label. Sources covered per the
# Source Mappings sheet: Grailed, Vestiaire, Poshmark, Depop, GOAT and
# The RealReal. Judgment calls in these tables are versioned with
# CONDITION_MAPPING_VERSION.
CONDITION_MAP: dict[str, dict[str, ConditionNorm]] = {
    "grailed": {
        "new never worn": ConditionNorm.NEW,
        "new with tags": ConditionNorm.NEW_WITH_TAGS,
        "gently used": ConditionNorm.EXCELLENT,
        "used": ConditionNorm.GOOD,
        "very worn": ConditionNorm.FAIR,
        "worn": ConditionNorm.FAIR,
    },
    "vestiaire": {
        "never worn with tag": ConditionNorm.NEW_WITH_TAGS,
        "never worn": ConditionNorm.NEW,
        "very good condition": ConditionNorm.EXCELLENT,
        "good condition": ConditionNorm.GOOD,
        "fair condition": ConditionNorm.FAIR,
    },
    "poshmark": {
        "new with tags": ConditionNorm.NEW_WITH_TAGS,
        "nwt": ConditionNorm.NEW_WITH_TAGS,
        "new without tags": ConditionNorm.NEW,
        "nwot": ConditionNorm.NEW,
        "like new": ConditionNorm.LIKE_NEW,
        "excellent used condition": ConditionNorm.EXCELLENT,
        "euc": ConditionNorm.EXCELLENT,
        "good used condition": ConditionNorm.GOOD,
        "guc": ConditionNorm.GOOD,
        "fair": ConditionNorm.FAIR,
    },
    "depop": {
        "brand new": ConditionNorm.NEW,
        "like new": ConditionNorm.LIKE_NEW,
        "used excellent": ConditionNorm.EXCELLENT,
        "used good": ConditionNorm.GOOD,
        "used fair": ConditionNorm.FAIR,
    },
    "goat": {
        "brand new": ConditionNorm.NEW,
        "new": ConditionNorm.NEW,
        "new with defects": ConditionNorm.GOOD,
        "used": ConditionNorm.GOOD,
    },
    "therealreal": {
        "new with tags": ConditionNorm.NEW_WITH_TAGS,
        "pristine": ConditionNorm.LIKE_NEW,
        "excellent": ConditionNorm.EXCELLENT,
        "very good": ConditionNorm.GOOD,
        "good": ConditionNorm.GOOD,
        "fair": ConditionNorm.FAIR,
    },
}

# Cross-source fallback for labels that read the same everywhere.
GENERIC_CONDITION_MAP: dict[str, ConditionNorm] = {
    "new with tags": ConditionNorm.NEW_WITH_TAGS,
    "nwt": ConditionNorm.NEW_WITH_TAGS,
    "bnwt": ConditionNorm.NEW_WITH_TAGS,
    "brand new with tags": ConditionNorm.NEW_WITH_TAGS,
    "new": ConditionNorm.NEW,
    "brand new": ConditionNorm.NEW,
    "new without tags": ConditionNorm.NEW,
    "nwot": ConditionNorm.NEW,
    "never worn": ConditionNorm.NEW,
    "deadstock": ConditionNorm.NEW,
    "like new": ConditionNorm.LIKE_NEW,
    "mint": ConditionNorm.LIKE_NEW,
    "pristine": ConditionNorm.LIKE_NEW,
    "excellent": ConditionNorm.EXCELLENT,
    "very good": ConditionNorm.GOOD,
    "good": ConditionNorm.GOOD,
    "fair": ConditionNorm.FAIR,
    "poor": ConditionNorm.POOR,
    "damaged": ConditionNorm.POOR,
    "for parts": ConditionNorm.POOR,
}

_SOURCE_KEYS = ("grailed", "vestiaire", "poshmark", "depop", "goat", "realreal")


def _source_key(source: str | None) -> str | None:
    """Reduce a displayed source name to a CONDITION_MAP key."""
    if source is None:
        return None
    compact = re.sub(r"[^a-z0-9]", "", str(source).lower())
    for key in _SOURCE_KEYS:
        if key in compact:
            return "therealreal" if key == "realreal" else key
    return None


@dataclass(frozen=True)
class ConditionResult:
    """Normalized condition beside the verbatim source label."""

    condition_raw: str | None
    condition_norm: ConditionNorm
    source: str | None = None
    mapping_version: str = field(default=CONDITION_MAPPING_VERSION)


def normalize_condition(
    condition_raw: str | None, source: str | None = None
) -> ConditionResult:
    """Map a source condition label to the canonical condition scale.

    The source-specific table wins over the generic table; labels neither
    table covers normalize to unknown. The raw label is preserved on the
    result in all cases.
    """
    folded = _fold(condition_raw)
    if not folded:
        return ConditionResult(condition_raw, ConditionNorm.UNKNOWN, source)

    key = _source_key(source)
    if key is not None:
        mapped = CONDITION_MAP[key].get(folded)
        if mapped is not None:
            return ConditionResult(condition_raw, mapped, source)

    mapped = GENERIC_CONDITION_MAP.get(folded)
    if mapped is not None:
        return ConditionResult(condition_raw, mapped, source)

    return ConditionResult(condition_raw, ConditionNorm.UNKNOWN, source)
