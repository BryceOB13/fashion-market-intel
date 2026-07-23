"""Semantic retrieval model: embeddings.

Implements the Unified Schema and Table Model sheets for the embedding
registry. Each row registers one vector stored in LanceDB, keyed by the
content hash and the exact model identity so retrieval results stay
reproducible.
"""

from __future__ import annotations

import uuid

from pydantic import AwareDatetime

from fmi.models._base import TableModel
from fmi.vocab.controlled_values import Modality


class Embedding(TableModel):
    """One registered embedding vector (embeddings table).

    The object_type field is a controlled value from the Unified Schema
    sheet (listing, item, collection, document, evidence_span, image, term
    or entity) kept as a string because it spans object tables rather than
    one enum domain in the Controlled Values sheet.
    """

    embedding_id: uuid.UUID
    object_type: str
    object_id: str
    content_sha256: str
    modality: Modality
    model_provider: str
    model_name: str
    model_version: str
    vector_dimension: int
    generated_at: AwareDatetime
    lancedb_table: str
    source_observation_id: uuid.UUID | None = None
