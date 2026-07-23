"""Natural-language research agent (LLM + Exa sheet).

The agent routes a user question through the sheet's 14 workflow steps:
intent parsing, language resolution, deterministic planning, SQL
generation and policy validation, local analytics and evidence retrieval,
the conditional Exa research branch, claim reconciliation, cited answer
composition, reproducibility traces and evaluation.

Everything exported here imports without the optional agent extras; dspy,
langgraph and exa wiring load lazily inside functions.
"""

from fmi.agent.answer import AnswerBundle, CitedClaim, compose
from fmi.agent.graph import STAGES, build_graph
from fmi.agent.intent import (
    Comparison,
    QueryIntent,
    TimeRange,
    parse_question,
    parse_question_stub,
)
from fmi.agent.planner import QueryPlan, build_plan
from fmi.agent.research import (
    Claim,
    EvidenceGap,
    ExaManifest,
    ExaRequest,
    ReconciledClaim,
    build_manifest,
    detect_gaps,
    needs_research,
    reconcile,
)
from fmi.agent.resolve import (
    Candidate,
    ResolvedIntent,
    ResolvedMention,
    resolve_intent,
    resolve_mention,
)
from fmi.agent.sql_policy import PolicyReport, validate_sql
from fmi.agent.traces import QueryTraceRecord, persist, trace_columns

__all__ = [
    "AnswerBundle",
    "Candidate",
    "CitedClaim",
    "Claim",
    "Comparison",
    "EvidenceGap",
    "ExaManifest",
    "ExaRequest",
    "PolicyReport",
    "QueryIntent",
    "QueryPlan",
    "QueryTraceRecord",
    "ReconciledClaim",
    "ResolvedIntent",
    "ResolvedMention",
    "STAGES",
    "TimeRange",
    "build_graph",
    "build_manifest",
    "build_plan",
    "compose",
    "detect_gaps",
    "needs_research",
    "parse_question",
    "parse_question_stub",
    "persist",
    "reconcile",
    "resolve_intent",
    "resolve_mention",
    "trace_columns",
    "validate_sql",
]
