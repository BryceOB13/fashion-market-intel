"""Cultural context models: collections and cultural_documents.

Implements the Unified Schema and Table Model sheets for the cultural
layer. A collection is one named runway or retail collection; a cultural
document is one editorial, campaign, interview, forum or archive document
whose temporal_role separates contemporaneous evidence from later
retrospectives.
"""

from __future__ import annotations

import uuid

from pydantic import AwareDatetime

from fmi.models._base import TableModel
from fmi.vocab.controlled_values import DocumentType, SeasonType, TemporalRole


class Collection(TableModel):
    """One named runway or retail collection (collections table).

    The raw collection label is preserved in collection_label_raw; season
    is one attribute, and analysis focuses on terms, influences, reception
    and resurgence.
    """

    collection_id: str
    brand: str
    designer_names: list[str] | None = None
    collection_label_raw: str
    year: int | None = None
    season_type: SeasonType | None = None
    show_or_release_at: AwareDatetime | None = None
    city: str | None = None


class CulturalDocument(TableModel):
    """One editorial, campaign, interview, forum or archive document (cultural_documents table)."""

    document_id: uuid.UUID
    source: str
    canonical_url: str
    archived_url: str | None = None
    title: str | None = None
    author: str | None = None
    published_at: AwareDatetime | None = None
    retrieved_at: AwareDatetime
    document_type: DocumentType
    temporal_role: TemporalRole
    text_path: str
    collection_ids: list[str] | None = None
