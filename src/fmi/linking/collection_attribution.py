"""Collection attribution with calibrated probabilities.

Implements the "Collection attribution" row of the Metrics sheet: the
calibrated probability that a listing or document belongs to a collection,
at object x candidate collection grain, combining exact codes, collection
label text evidence, source metadata (for example The RealReal collection
field) and optional image similarity. The attributor returns bridge rows
for every plausible candidate and never silently picks one; candidates stay
side by side until human review resolves them. Non-exact rows require
evidence lineage per the Unified Schema entity_links contract.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Callable, Iterable, Mapping

from fmi.vocab.controlled_values import LinkMethod

ATTRIBUTION_VERSION = "2026.07.0"

# Per-signal probabilities for the noisy-OR combination below. These are a
# versioned, documented starting calibration; they are meant to be replaced
# by a learned calibration once human-reviewed labels exist.
P_EXACT_CODE = 0.97
P_SOURCE_METADATA = 0.80
WEIGHT_LABEL_TEXT = 0.60
WEIGHT_IMAGE = 0.50

# Low-information tokens that appear in almost every runway label.
_LABEL_STOPWORDS = frozenset({"to", "the", "and", "of"})


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", str(text))
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    folded = re.sub(r"[^a-z0-9]+", " ", stripped.casefold())
    return re.sub(r"\s+", " ", folded).strip()


def _tokens(text: str) -> set[str]:
    return {
        token
        for token in _fold(text).split()
        if token not in _LABEL_STOPWORDS and (len(token) >= 2 or token.isdigit())
    }


def _get(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, Mapping):
        return row.get(key, default)
    return getattr(row, key, default)


def _clip01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


@dataclass(frozen=True)
class AttributionSignals:
    """Per-candidate signal bundle for one object x collection pair."""

    exact_code_match: bool = False
    label_text_score: float = 0.0
    source_metadata_match: bool = False
    image_similarity: float = 0.0

    def any_signal(self) -> bool:
        return (
            self.exact_code_match
            or self.source_metadata_match
            or self.label_text_score > 0.0
            or self.image_similarity > 0.0
        )


def _method_for(signals: AttributionSignals) -> LinkMethod:
    """Controlled link_method reflecting the strongest active signal."""
    if signals.exact_code_match:
        return LinkMethod.EXACT_ID
    if signals.source_metadata_match:
        return LinkMethod.RULE
    if signals.label_text_score > 0.0:
        return LinkMethod.ALIAS
    return LinkMethod.EMBEDDING


class CollectionAttributor:
    """Scores candidate collections for a listing or document.

    collections: iterable of rows (mappings or objects) with collection_id,
    brand, collection_label_raw and optional year.
    style_codes: optional mapping of exact product/style code to
    collection_id.
    image_similarity: optional injected callable
    (image_ref, collection_id) -> float in [0, 1]; when None the image
    signal is simply absent.
    """

    def __init__(
        self,
        collections: Iterable[Any],
        style_codes: Mapping[str, str] | None = None,
        image_similarity: Callable[[Any, str], float] | None = None,
        min_confidence: float = 0.05,
        min_text_score: float = 0.2,
    ) -> None:
        self._collections: dict[str, dict[str, Any]] = {}
        for row in collections:
            collection_id = str(_get(row, "collection_id"))
            brand = _get(row, "brand") or ""
            label = _get(row, "collection_label_raw") or ""
            year = _get(row, "year")
            token_set = _tokens(f"{brand} {label} {year if year is not None else ''}")
            self._collections[collection_id] = {
                "brand": brand,
                "label": label,
                "year": year,
                "tokens": token_set,
                "folded_label": _fold(f"{brand} {label}"),
                "folded_label_only": _fold(label),
            }
        self._style_codes = {
            _fold(code): str(cid) for code, cid in (style_codes or {}).items()
        }
        self._image_similarity = image_similarity
        self._min_confidence = min_confidence
        self._min_text_score = min_text_score

    def score(self, signals: AttributionSignals) -> float:
        """Combine signals into one probability with a noisy-OR model.

        Each active signal independently raises the probability; the
        combination is monotonic in every signal. This is the versioned
        starting calibration described at module level.
        """
        miss = 1.0
        if signals.exact_code_match:
            miss *= 1.0 - P_EXACT_CODE
        if signals.source_metadata_match:
            miss *= 1.0 - P_SOURCE_METADATA
        miss *= 1.0 - WEIGHT_LABEL_TEXT * _clip01(signals.label_text_score)
        miss *= 1.0 - WEIGHT_IMAGE * _clip01(signals.image_similarity)
        return round(1.0 - miss, 6)

    def _label_text_score(self, text_tokens: set[str], meta: dict[str, Any]) -> float:
        collection_tokens: set[str] = meta["tokens"]
        if not collection_tokens or not text_tokens:
            return 0.0
        overlap = len(collection_tokens & text_tokens) / len(collection_tokens)
        return overlap if overlap >= self._min_text_score else 0.0

    def _metadata_match(self, source_label: str, meta: dict[str, Any]) -> bool:
        folded = _fold(source_label)
        if not folded:
            return False
        for target in (meta["folded_label"], meta["folded_label_only"]):
            if not target:
                continue
            if folded == target:
                return True
            if SequenceMatcher(None, folded, target).ratio() >= 0.9:
                return True
        return False

    def candidate_signals(
        self,
        text: str | None = None,
        style_code: str | None = None,
        source_collection_label: str | None = None,
        image_ref: Any = None,
    ) -> dict[str, AttributionSignals]:
        """Compute signals for every collection with any supporting signal."""
        text_tokens = _tokens(text) if text else set()
        exact_target = (
            self._style_codes.get(_fold(style_code)) if style_code else None
        )

        signals: dict[str, AttributionSignals] = {}
        for collection_id, meta in self._collections.items():
            label_score = self._label_text_score(text_tokens, meta)
            metadata_match = bool(
                source_collection_label
                and self._metadata_match(source_collection_label, meta)
            )
            image_score = 0.0
            if image_ref is not None and self._image_similarity is not None:
                image_score = _clip01(self._image_similarity(image_ref, collection_id))
            bundle = AttributionSignals(
                exact_code_match=collection_id == exact_target,
                label_text_score=round(label_score, 6),
                source_metadata_match=metadata_match,
                image_similarity=round(image_score, 6),
            )
            if bundle.any_signal():
                signals[collection_id] = bundle
        return signals

    def attribute(
        self,
        text: str | None = None,
        style_code: str | None = None,
        source_collection_label: str | None = None,
        image_ref: Any = None,
        evidence_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return bridge rows for every plausible candidate collection.

        Rows carry collection_id, method, confidence and evidence_id, plus
        the signal breakdown for review. All candidates at or above the
        confidence floor are kept, ordered best first; nothing is collapsed
        to a single winner before human review. Non-exact rows require
        evidence_id and raise ValueError without it.
        """
        signals = self.candidate_signals(
            text=text,
            style_code=style_code,
            source_collection_label=source_collection_label,
            image_ref=image_ref,
        )

        rows: list[dict[str, Any]] = []
        for collection_id, bundle in signals.items():
            confidence = self.score(bundle)
            if confidence < self._min_confidence:
                continue
            method = _method_for(bundle)
            if method is not LinkMethod.EXACT_ID and evidence_id is None:
                raise ValueError(
                    "evidence_id is required for non-exact collection links "
                    "(Unified Schema, entity_links.evidence_id)"
                )
            rows.append(
                {
                    "collection_id": collection_id,
                    "method": method.value,
                    "confidence": confidence,
                    "evidence_id": evidence_id,
                    "signals": {
                        "exact_code_match": bundle.exact_code_match,
                        "label_text_score": bundle.label_text_score,
                        "source_metadata_match": bundle.source_metadata_match,
                        "image_similarity": bundle.image_similarity,
                    },
                    "mapping_version": ATTRIBUTION_VERSION,
                }
            )

        rows.sort(key=lambda r: (-r["confidence"], r["collection_id"]))
        needs_review = len(rows) > 1 or any(
            r["method"] != LinkMethod.EXACT_ID.value for r in rows
        )
        for row in rows:
            row["needs_review"] = needs_review
        return rows
