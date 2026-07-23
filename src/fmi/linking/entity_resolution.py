"""Entity resolution over fashion_entities aliases.

Implements entity_links from the Unified Schema sheet. Resolution runs in
tiers: exact SKU/style-code keys (resale_listings.sku_style_code is a
strong entity-resolution key), then exact alias or canonical-name matches
folded for case and accents, then optional fuzzy candidates scored with
difflib. Every candidate carries a controlled link_method and a confidence,
and the row builder enforces the schema rule that evidence_id is required
for non-exact link methods.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Iterable, Mapping

from fmi.vocab.controlled_values import LinkMethod, SourceObjectType

# Confidence tiers, ordered so that exact keys always outrank alias matches
# and alias matches always outrank fuzzy candidates.
CONFIDENCE_EXACT_ID = 1.0
CONFIDENCE_CANONICAL_NAME = 0.97
CONFIDENCE_ALIAS = 0.95
CONFIDENCE_FUZZY_CEILING = 0.90


def _fold(text: str) -> str:
    """Casefold, strip accents and collapse punctuation to single spaces."""
    decomposed = unicodedata.normalize("NFKD", str(text))
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    folded = re.sub(r"[^a-z0-9]+", " ", stripped.casefold())
    return re.sub(r"\s+", " ", folded).strip()


def _get(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, Mapping):
        return row.get(key, default)
    return getattr(row, key, default)


@dataclass(frozen=True)
class ResolutionCandidate:
    """One candidate entity for a piece of source text or key."""

    entity_id: str
    canonical_name: str
    link_method: LinkMethod
    confidence: float
    matched_text: str | None = None
    entity_type: str | None = None


class EntityResolver:
    """Tiered resolver over fashion_entities canonical names and aliases.

    entities: iterable of rows (mappings or objects) with entity_id,
    canonical_name, optional aliases list and optional entity_type.
    style_codes: optional mapping of SKU/style code to entity_id, used for
    the exact-key tier.
    """

    def __init__(
        self,
        entities: Iterable[Any],
        style_codes: Mapping[str, str] | None = None,
    ) -> None:
        self._entities: dict[str, dict[str, Any]] = {}
        self._alias_index: dict[str, list[tuple[str, bool]]] = {}
        for row in entities:
            entity_id = str(_get(row, "entity_id"))
            canonical = _get(row, "canonical_name") or ""
            entity_type = _get(row, "entity_type")
            aliases = list(_get(row, "aliases") or [])
            self._entities[entity_id] = {
                "canonical_name": canonical,
                "entity_type": str(entity_type) if entity_type is not None else None,
            }
            folded_canonical = _fold(canonical)
            if folded_canonical:
                self._alias_index.setdefault(folded_canonical, []).append(
                    (entity_id, True)
                )
            for alias in aliases:
                folded_alias = _fold(alias)
                if folded_alias:
                    self._alias_index.setdefault(folded_alias, []).append(
                        (entity_id, False)
                    )
        self._style_codes = {
            _fold(code): str(entity_id)
            for code, entity_id in (style_codes or {}).items()
        }

    def _candidate(
        self,
        entity_id: str,
        method: LinkMethod,
        confidence: float,
        matched_text: str | None,
    ) -> ResolutionCandidate:
        meta = self._entities.get(entity_id, {})
        return ResolutionCandidate(
            entity_id=entity_id,
            canonical_name=meta.get("canonical_name", ""),
            link_method=method,
            confidence=round(confidence, 4),
            matched_text=matched_text,
            entity_type=meta.get("entity_type"),
        )

    def resolve(
        self,
        text: str | None = None,
        sku_style_code: str | None = None,
        fuzzy: bool = False,
        fuzzy_threshold: float = 0.85,
        limit: int = 10,
    ) -> list[ResolutionCandidate]:
        """Return candidates ordered by confidence, best first.

        Tiers: exact style-code key (exact_id), exact folded alias or
        canonical name (alias), then optional fuzzy string candidates
        (rule) scored strictly below the exact tiers.
        """
        best: dict[str, ResolutionCandidate] = {}

        if sku_style_code:
            folded_code = _fold(sku_style_code)
            entity_id = self._style_codes.get(folded_code)
            if entity_id is not None:
                best[entity_id] = self._candidate(
                    entity_id, LinkMethod.EXACT_ID, CONFIDENCE_EXACT_ID, sku_style_code
                )

        folded_text = _fold(text) if text else ""
        if folded_text:
            for entity_id, is_canonical in self._alias_index.get(folded_text, []):
                confidence = (
                    CONFIDENCE_CANONICAL_NAME if is_canonical else CONFIDENCE_ALIAS
                )
                existing = best.get(entity_id)
                if existing is None or existing.confidence < confidence:
                    best[entity_id] = self._candidate(
                        entity_id, LinkMethod.ALIAS, confidence, text
                    )

        if fuzzy and folded_text:
            for alias, owners in self._alias_index.items():
                ratio = SequenceMatcher(None, folded_text, alias).ratio()
                if ratio < fuzzy_threshold:
                    continue
                confidence = min(
                    CONFIDENCE_FUZZY_CEILING, CONFIDENCE_FUZZY_CEILING * ratio
                )
                for entity_id, _ in owners:
                    existing = best.get(entity_id)
                    if existing is None or existing.confidence < confidence:
                        best[entity_id] = self._candidate(
                            entity_id, LinkMethod.RULE, confidence, text
                        )

        ordered = sorted(
            best.values(), key=lambda c: (-c.confidence, c.entity_id)
        )
        return ordered[:limit]


def build_link_row(
    candidate: ResolutionCandidate,
    source_object_type: str | SourceObjectType,
    source_object_id: str,
    evidence_id: str | None = None,
    link_id: str | None = None,
) -> dict[str, Any]:
    """Build an entity_links row from a resolution candidate.

    Enforces the Unified Schema rule for entity_links.evidence_id:
    required for non-exact link methods. Exact-key links may omit it.
    """
    object_type = SourceObjectType(str(source_object_type))
    if candidate.link_method is not LinkMethod.EXACT_ID and evidence_id is None:
        raise ValueError(
            "evidence_id is required for non-exact link methods "
            "(Unified Schema, entity_links.evidence_id)"
        )
    return {
        "link_id": link_id or str(uuid.uuid4()),
        "source_object_type": object_type.value,
        "source_object_id": str(source_object_id),
        "entity_id": candidate.entity_id,
        "link_method": candidate.link_method.value,
        "confidence": float(candidate.confidence),
        "evidence_id": evidence_id,
    }
