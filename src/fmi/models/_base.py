"""Shared base class and helpers for the canonical table models.

Implements the cross-cutting conventions of the Unified Schema sheet:
timestamps are timezone aware, missing values stay None rather than being
guessed, controlled-value fields validate against the enums generated in
fmi.vocab.controlled_values, and confidence values are calibrated
probabilities within [0, 1].
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict

JsonData = dict[str, Any] | list[Any]
"""Python shape accepted for DuckDB JSON columns."""


class TableModel(BaseModel):
    """Base class for the sixteen canonical table models.

    Extra fields are rejected so a row can never silently carry data that
    is not part of the Unified Schema contract. Assignment is validated so
    a mutated instance stays consistent with the conditional rules.
    """

    model_config = ConfigDict(
        extra="forbid",
        validate_assignment=True,
    )


def check_confidence(value: float, where: str) -> float:
    """Validate a 0-1 confidence value.

    The Unified Schema sheet defines every confidence column as a
    calibrated 0-1 value (evidence_spans.confidence,
    fashion_relationships.confidence, entity_links.confidence,
    query_traces.answer_confidence).
    """
    if not 0.0 <= value <= 1.0:
        raise ValueError(
            f"Unified Schema ({where}): confidence is a calibrated 0-1 value; "
            f"got {value!r}, which is outside [0, 1]."
        )
    return value
