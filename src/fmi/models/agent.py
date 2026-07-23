"""Agent audit models: query_traces and evaluation_results.

Implements the Unified Schema and Table Model sheets for the agent layer.
A query trace records one user question end to end, including the parsed
intent, the as-of anchor, the generated SQL and its AST hash, the cited
evidence ids and the calibrated answer confidence. An evaluation result
records one scored prediction against a versioned dataset.
"""

from __future__ import annotations

import uuid

from pydantic import AwareDatetime, field_validator

from fmi.models._base import JsonData, TableModel, check_confidence
from fmi.vocab.controlled_values import EvalTask


class QueryTrace(TableModel):
    """One end-to-end agent query execution (query_traces table)."""

    query_trace_id: uuid.UUID
    user_query: str
    parsed_intent_json: JsonData
    resolved_entities_json: JsonData
    as_of_at: AwareDatetime
    sql_text: str | None = None
    sql_ast_sha256: str | None = None
    exa_request_ids: list[str] | None = None
    evidence_ids: list[uuid.UUID]
    answer_text: str
    answer_confidence: float
    model_program_version: str
    created_at: AwareDatetime

    @field_validator("answer_confidence")
    @classmethod
    def _confidence_in_unit_interval(cls, value: float) -> float:
        """Unified Schema (query_traces.answer_confidence): calibrated 0-1 answer confidence."""
        return check_confidence(value, "query_traces.answer_confidence")


class EvaluationResult(TableModel):
    """One scored prediction against a versioned dataset (evaluation_results table)."""

    eval_id: uuid.UUID
    task: EvalTask
    dataset_version: str
    input_id: str
    expected_json: JsonData
    predicted_json: JsonData
    metric_name: str
    metric_value: float
    model_name: str
    program_version: str
    retrieval_config_json: JsonData | None = None
    cost_usd: float | None = None
    latency_ms: int | None = None
    created_at: AwareDatetime
