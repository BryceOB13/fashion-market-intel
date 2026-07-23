"""Tests for fmi.agent.traces (LLM + Exa sheet, step 13 persistence)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from fmi import spec as fmi_spec
from fmi.agent.traces import QueryTraceRecord, persist, trace_columns

AS_OF = datetime(2026, 7, 1, tzinfo=timezone.utc)
# query_traces.evidence_ids is a UUID[] column, so evidence ids are UUIDs.
EVIDENCE_IDS = [str(uuid.uuid4()), str(uuid.uuid4())]


def _record(**overrides) -> QueryTraceRecord:
    base = dict(
        user_query="How did sold prices move?",
        parsed_intent_json={"question": "How did sold prices move?"},
        resolved_entities_json=[{"mention": "Rick Owens"}],
        as_of_at=AS_OF,
        sql_text="SELECT 1",
        sql_ast_sha256="a" * 64,
        exa_request_ids=["exa-1"],
        evidence_ids=list(EVIDENCE_IDS),
        answer_text="Median sold price rose.",
        answer_confidence=0.8,
        model_program_version="test-0",
    )
    base.update(overrides)
    return QueryTraceRecord(**base)


def test_trace_columns_match_the_spec():
    expected = [row["field"] for row in fmi_spec.tables()["query_traces"]]
    assert trace_columns() == expected


def test_to_row_covers_every_query_traces_column():
    row = _record().to_row()
    assert set(trace_columns()) <= set(row)


def test_evidence_ids_are_mandatory():
    with pytest.raises(ValidationError):
        _record(evidence_ids=[])


def test_answer_confidence_is_bounded():
    with pytest.raises(ValidationError):
        _record(answer_confidence=1.5)
    with pytest.raises(ValidationError):
        _record(answer_confidence=-0.1)


def test_persist_inserts_into_query_traces(tmp_path):
    from fmi.db.connection import connect

    conn = connect(tmp_path / "trace.duckdb", apply_schema=True)
    record = _record()
    persist(record, conn)
    got = conn.execute(
        "SELECT query_trace_id, user_query, sql_ast_sha256, answer_confidence "
        "FROM query_traces"
    ).fetchall()
    # query_trace_id is a UUID column, so DuckDB returns a uuid.UUID; compare
    # by string so the readback matches the record's stored id.
    assert len(got) == 1
    trace_id, user_query, ast, confidence = got[0]
    assert str(trace_id) == record.query_trace_id
    assert (user_query, ast, confidence) == (
        record.user_query,
        record.sql_ast_sha256,
        0.8,
    )

    # The method form also works and each record carries its own id.
    second = _record()
    second.persist(conn)
    count = conn.execute("SELECT COUNT(*) FROM query_traces").fetchone()[0]
    assert count == 2
    conn.close()
