"""Semantic layer models: fashion_entities, fashion_terms, evidence_spans,
fashion_relationships and entity_links.

Implements the Unified Schema and Table Model sheets for the ontology and
evidence layer. Every semantic claim, whether a term, a relationship or a
link, carries evidence lineage and a calibrated 0-1 confidence.
"""

from __future__ import annotations

import uuid

from pydantic import AwareDatetime, field_validator, model_validator

from fmi.models._base import TableModel, check_confidence
from fmi.vocab.controlled_values import (
    EntityType,
    LinkMethod,
    Predicate,
    SourceObjectType,
    Stance,
    TermType,
)

_EXACT_LINK_METHODS = frozenset({LinkMethod.EXACT_ID, LinkMethod.ALIAS})


class FashionEntity(TableModel):
    """One canonical concept, person or thing (fashion_entities table).

    The ontology is neutral: it spans designers, eras, techniques,
    treatments, subcultures and controversies without weighting toward a
    preselected designer, era or aesthetic.
    """

    entity_id: uuid.UUID
    entity_type: EntityType
    canonical_name: str
    aliases: list[str] | None = None


class FashionTerm(TableModel):
    """One canonical ontology term (fashion_terms table)."""

    term_id: uuid.UUID
    term_text: str
    term_normalized: str
    term_type: TermType


class EvidenceSpan(TableModel):
    """One cited span connecting a term, entity or relationship to a source (evidence_spans table)."""

    evidence_id: uuid.UUID
    observation_or_document_id: uuid.UUID
    quoted_text: str
    char_start: int | None = None
    char_end: int | None = None
    stance: Stance | None = None
    confidence: float

    @field_validator("confidence")
    @classmethod
    def _confidence_in_unit_interval(cls, value: float) -> float:
        """Unified Schema (evidence_spans.confidence): calibrated 0-1 confidence."""
        return check_confidence(value, "evidence_spans.confidence")


class FashionRelationship(TableModel):
    """One typed relationship between two entities (fashion_relationships table).

    The evidence_id field is required, so every relationship carries
    mandatory evidence lineage.
    """

    relationship_id: uuid.UUID
    subject_entity_id: uuid.UUID
    predicate: Predicate
    object_entity_id: uuid.UUID
    valid_from: AwareDatetime | None = None
    valid_to: AwareDatetime | None = None
    evidence_id: uuid.UUID
    confidence: float

    @field_validator("confidence")
    @classmethod
    def _confidence_in_unit_interval(cls, value: float) -> float:
        """Unified Schema (fashion_relationships.confidence): calibrated 0-1 confidence."""
        return check_confidence(value, "fashion_relationships.confidence")


class EntityLink(TableModel):
    """One link from a source object to a canonical entity (entity_links table)."""

    link_id: uuid.UUID
    source_object_type: SourceObjectType
    source_object_id: str
    entity_id: uuid.UUID
    link_method: LinkMethod
    confidence: float
    evidence_id: uuid.UUID | None = None

    @field_validator("confidence")
    @classmethod
    def _confidence_in_unit_interval(cls, value: float) -> float:
        """Unified Schema (entity_links.confidence): calibrated 0-1 confidence."""
        return check_confidence(value, "entity_links.confidence")

    @model_validator(mode="after")
    def _semantic_links_need_evidence(self) -> "EntityLink":
        """Unified Schema (entity_links.evidence_id): required for non-exact semantic links."""
        if self.link_method not in _EXACT_LINK_METHODS and self.evidence_id is None:
            raise ValueError(
                "Unified Schema (entity_links.evidence_id): a supporting evidence "
                "span or attribute is required when link_method is not exact_id "
                f"or alias; got link_method {self.link_method.value!r} with no "
                "evidence_id."
            )
        return self
