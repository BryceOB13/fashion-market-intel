"""Evaluation harness (Data Profile: fact_evaluation; LLM + Exa step 14).

Quality control for extraction, entity and collection linking, SQL
generation, retrieval and answers. Every scored example becomes an
evaluation_results row so prompt or model changes are gated on measured
quality rather than intuition.
"""

from fmi.evals.harness import (
    EvaluationResultRecord,
    citation_support,
    exact_match,
    execution_accuracy,
    f1,
    recall_at_k,
    run_eval,
)

__all__ = [
    "EvaluationResultRecord",
    "run_eval",
    "exact_match",
    "f1",
    "execution_accuracy",
    "recall_at_k",
    "citation_support",
]
