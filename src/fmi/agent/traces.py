"""Query trace records for reproducibility.

Implements the persistence side of step 13 of the LLM + Exa sheet ("Attach
final SQL, filters, as-of time, source IDs and query manifest") against the
query_traces table from the Unified Schema sheet. Step 14 evaluation reads
these records.

QueryTraceRecord mirrors the query_traces columns one to one; the column
list is loaded from the spec rather than hardcoded. evidence_ids are
mandatory because factual claims require evidence lineage, and
answer_confidence is a calibrated value in [0, 1].
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field

from fmi import spec as fmi_spec

TABLE = "query_traces"


def trace_columns() -> list[str]:
    """query_traces column names in Unified Schema sheet order."""
    return [row["field"] for row in fmi_spec.tables()[TABLE]]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class QueryTraceRecord(BaseModel):
    """One natural-language research request, mirroring query_traces."""

    query_trace_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_query: str
    parsed_intent_json: dict = Field(default_factory=dict)
    resolved_entities_json: dict | list = Field(default_factory=dict)
    as_of_at: datetime
    sql_text: str | None = None
    sql_ast_sha256: str | None = None
    exa_request_ids: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(min_length=1)
    answer_text: str
    answer_confidence: float = Field(ge=0.0, le=1.0)
    model_program_version: str
    created_at: datetime = Field(default_factory=_utcnow)

    def to_row(self) -> dict[str, Any]:
        """Column-name keyed values ready for parameter binding."""
        return {
            "query_trace_id": self.query_trace_id,
            "user_query": self.user_query,
            "parsed_intent_json": json.dumps(self.parsed_intent_json, default=str),
            "resolved_entities_json": json.dumps(
                self.resolved_entities_json, default=str
            ),
            "as_of_at": self.as_of_at,
            "sql_text": self.sql_text,
            "sql_ast_sha256": self.sql_ast_sha256,
            "exa_request_ids": self.exa_request_ids,
            "evidence_ids": self.evidence_ids,
            "answer_text": self.answer_text,
            "answer_confidence": self.answer_confidence,
            "model_program_version": self.model_program_version,
            "created_at": self.created_at,
        }

    def persist(self, conn: Any) -> None:
        """Insert this trace into query_traces on a DuckDB connection."""
        persist(self, conn)


def persist(record: QueryTraceRecord, conn: Any) -> None:
    """Insert a trace record into query_traces (step 13 persistence).

    Values are bound in the spec's column order; the caller supplies a
    DuckDB connection with the schema applied.
    """
    columns = trace_columns()
    row = record.to_row()
    missing = [c for c in columns if c not in row]
    if missing:
        raise ValueError(
            f"trace record does not cover query_traces columns: {missing}"
        )
    placeholders = ", ".join("?" for _ in columns)
    sql = f"INSERT INTO {TABLE} ({', '.join(columns)}) VALUES ({placeholders})"
    conn.execute(sql, [row[c] for c in columns])
