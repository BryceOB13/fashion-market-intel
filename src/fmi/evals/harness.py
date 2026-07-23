"""Evaluation harness and metric helpers (Unified Schema: evaluation_results).

run_eval scores a list of examples with a caller-supplied predict function
and metric function, writing one evaluation_results row per example with
its cost and latency. The metric helpers are pure Python and are the
building blocks used by the task-specific metric functions:

- exact_match / f1 for extraction and linking labels,
- execution_accuracy for SQL generation (does generated SQL return the
  same rows as the gold SQL, order-insensitive),
- recall_at_k for retrieval,
- citation_support for answer grounding (are the cited evidence ids a
  subset of the allowed set).

The workbook rule (Metrics sheet, fact_evaluation) is that a versioned
dataset, model and program are required before changing production
prompts or models, so every row carries dataset_version, model_name and
program_version.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

# ---------------------------------------------------------------------------
# metric helpers (pure functions)
# ---------------------------------------------------------------------------


def exact_match(expected: Any, predicted: Any) -> float:
    """1.0 when predicted equals expected, else 0.0."""
    return 1.0 if predicted == expected else 0.0


def f1(expected: Sequence[Any], predicted: Sequence[Any]) -> float:
    """Set-based F1 over two collections of items.

    Empty-vs-empty scores 1.0; a prediction disjoint from a non-empty gold
    scores 0.0. Duplicates are ignored (set semantics).
    """
    gold = set(expected)
    pred = set(predicted)
    if not gold and not pred:
        return 1.0
    if not gold or not pred:
        return 0.0
    tp = len(gold & pred)
    if tp == 0:
        return 0.0
    precision = tp / len(pred)
    recall = tp / len(gold)
    return 2 * precision * recall / (precision + recall)


def recall_at_k(relevant: Sequence[Any], ranked: Sequence[Any], k: int) -> float:
    """Fraction of relevant items appearing in the top k of a ranked list."""
    if not relevant:
        return 1.0
    if k <= 0:
        return 0.0
    top = set(ranked[:k])
    hits = sum(1 for item in set(relevant) if item in top)
    return hits / len(set(relevant))


def citation_support(
    cited_ids: Sequence[Any], allowed_ids: Sequence[Any]
) -> float:
    """Fraction of cited ids that are backed by an allowed evidence id.

    An answer with no citations scores 0.0 (unsupported); every cited id
    present in the allowed set scores 1.0.
    """
    cited = list(cited_ids)
    if not cited:
        return 0.0
    allowed = set(allowed_ids)
    supported = sum(1 for c in cited if c in allowed)
    return supported / len(cited)


def _normalize_rows(rows: Sequence[Sequence[Any]]) -> list[tuple]:
    """Order-insensitive multiset of row tuples for SQL comparison."""
    return sorted(tuple(r) for r in rows)


def execution_accuracy(
    conn: Any, expected_sql: str, predicted_sql: str
) -> float:
    """1.0 when both queries return the same rows (order-insensitive).

    A predicted query that errors scores 0.0 rather than raising, so a
    broken generation counts as a miss, not a harness crash.
    """
    expected_rows = _normalize_rows(conn.execute(expected_sql).fetchall())
    try:
        predicted_rows = _normalize_rows(conn.execute(predicted_sql).fetchall())
    except Exception:  # noqa: BLE001 - a bad prediction is a miss, not a crash
        return 0.0
    return 1.0 if predicted_rows == expected_rows else 0.0


# ---------------------------------------------------------------------------
# harness
# ---------------------------------------------------------------------------


@dataclass
class EvaluationResultRecord:
    """One evaluation_results row (Unified Schema, evaluation_results)."""

    task: str
    dataset_version: str
    input_id: str
    expected_json: Any
    predicted_json: Any
    metric_name: str
    metric_value: float
    model_name: str
    program_version: str
    retrieval_config_json: Any | None = None
    cost_usd: float | None = None
    latency_ms: int | None = None
    eval_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    created_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )

    def as_row(self) -> dict[str, Any]:
        import json

        return {
            "eval_id": self.eval_id,
            "task": self.task,
            "dataset_version": self.dataset_version,
            "input_id": self.input_id,
            "expected_json": json.dumps(self.expected_json, default=str),
            "predicted_json": json.dumps(self.predicted_json, default=str),
            "metric_name": self.metric_name,
            "metric_value": self.metric_value,
            "model_name": self.model_name,
            "program_version": self.program_version,
            "retrieval_config_json": (
                json.dumps(self.retrieval_config_json, default=str)
                if self.retrieval_config_json is not None
                else None
            ),
            "cost_usd": self.cost_usd,
            "latency_ms": self.latency_ms,
            "created_at": self.created_at,
        }

    def persist(self, conn: Any) -> str:
        row = self.as_row()
        columns = list(row)
        placeholders = ", ".join("?" for _ in columns)
        conn.execute(
            f"INSERT INTO evaluation_results ({', '.join(columns)}) "
            f"VALUES ({placeholders})",
            [row[c] for c in columns],
        )
        return self.eval_id


def run_eval(
    task: str,
    dataset_version: str,
    examples: Sequence[dict[str, Any]],
    predict_fn: Callable[[dict[str, Any]], Any],
    metric_fn: Callable[[Any, Any], float],
    *,
    model_name: str,
    program_version: str,
    metric_name: str,
    conn: Any | None = None,
    cost_fn: Callable[[dict[str, Any], Any], float] | None = None,
) -> list[EvaluationResultRecord]:
    """Score every example and, when conn is given, persist the rows.

    Each example is a dict with at least "input_id" and "expected"; the
    predict function receives the whole example and returns a prediction,
    the metric function scores (expected, predicted). Latency is measured
    per example; cost is optional via cost_fn.
    """
    records: list[EvaluationResultRecord] = []
    for example in examples:
        start = time.perf_counter()
        predicted = predict_fn(example)
        latency_ms = int((time.perf_counter() - start) * 1000)
        value = metric_fn(example.get("expected"), predicted)
        record = EvaluationResultRecord(
            task=task,
            dataset_version=dataset_version,
            input_id=str(example.get("input_id")),
            expected_json=example.get("expected"),
            predicted_json=predicted,
            metric_name=metric_name,
            metric_value=float(value),
            model_name=model_name,
            program_version=program_version,
            retrieval_config_json=example.get("retrieval_config"),
            cost_usd=cost_fn(example, predicted) if cost_fn else None,
            latency_ms=latency_ms,
        )
        if conn is not None:
            record.persist(conn)
        records.append(record)
    return records
