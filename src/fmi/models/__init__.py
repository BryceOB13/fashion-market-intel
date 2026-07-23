"""Pydantic models for the sixteen canonical tables.

Implements the Unified Schema sheet (one model per table, fields in sheet
order, required fields per the sheet's required column) and the Table
Model sheet (one class per table grain). Conditional rules from the sheet
are enforced as model validators on the individual classes.

MODEL_BY_TABLE maps the spec table names to the model classes; the
contract test in tests/test_models_contract.py verifies each model against
spec/unified_schema.json field by field.
"""

from __future__ import annotations

from pydantic import BaseModel

from fmi.models.agent import EvaluationResult, QueryTrace
from fmi.models.analytics import SignalDaily
from fmi.models.capture import CaptureRun, RawObservation
from fmi.models.culture import Collection, CulturalDocument
from fmi.models.market import ListingSnapshot, ResaleListing, SaleEvent
from fmi.models.retrieval import Embedding
from fmi.models.semantics import (
    EntityLink,
    EvidenceSpan,
    FashionEntity,
    FashionRelationship,
    FashionTerm,
)

MODEL_BY_TABLE: dict[str, type[BaseModel]] = {
    "capture_runs": CaptureRun,
    "raw_observations": RawObservation,
    "resale_listings": ResaleListing,
    "listing_snapshots": ListingSnapshot,
    "sale_events": SaleEvent,
    "collections": Collection,
    "cultural_documents": CulturalDocument,
    "fashion_entities": FashionEntity,
    "fashion_terms": FashionTerm,
    "evidence_spans": EvidenceSpan,
    "fashion_relationships": FashionRelationship,
    "entity_links": EntityLink,
    "embeddings": Embedding,
    "signals_daily": SignalDaily,
    "query_traces": QueryTrace,
    "evaluation_results": EvaluationResult,
}

__all__ = [
    "CaptureRun",
    "RawObservation",
    "ResaleListing",
    "ListingSnapshot",
    "SaleEvent",
    "Collection",
    "CulturalDocument",
    "FashionEntity",
    "FashionTerm",
    "EvidenceSpan",
    "FashionRelationship",
    "EntityLink",
    "Embedding",
    "SignalDaily",
    "QueryTrace",
    "EvaluationResult",
    "MODEL_BY_TABLE",
]
