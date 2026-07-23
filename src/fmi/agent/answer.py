"""Answer composition with mandatory evidence lineage.

Implements steps 12 and 13 of the LLM + Exa sheet: compose the answer with
trend, magnitude, timing, confidence, caveats and source links, then expose
reproducibility by attaching the final SQL, the as-of time, evidence IDs
and the Exa request IDs.

The composition contract validates structure, not prose: every factual
claim entering the bundle must carry at least one evidence ID, matching the
query_traces rule that evidence_ids are mandatory for factual claims.
Contradicted or unresolved reconciliations surface as caveats instead of
being smoothed over.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Sequence

from pydantic import BaseModel, Field

from fmi.agent.research import CONTRADICTED, SUPPORTED, UNRESOLVED, ReconciledClaim


class CitedClaim(BaseModel):
    """One factual claim in the answer, typed by how it was produced.

    The kind distinguishes calculation, source claim and inference, per the
    query_traces.answer_text derivation rule. evidence_ids must be
    non-empty; a claim without lineage cannot enter an answer.
    """

    key: str
    text: str
    evidence_ids: list[str] = Field(min_length=1)
    kind: Literal["calculation", "source_claim", "inference"] = "source_claim"


class AnswerBundle(BaseModel):
    """Steps 12 and 13 persisted output: the cited, reproducible answer."""

    answer_text: str
    confidence: float = Field(ge=0.0, le=1.0)
    caveats: list[str] = Field(default_factory=list)
    sql_text: str | None = None
    as_of: datetime
    evidence_ids: list[str] = Field(min_length=1)
    exa_request_ids: list[str] = Field(default_factory=list)
    claims: list[CitedClaim] = Field(default_factory=list)


def _derived_confidence(reconciliations: Sequence[ReconciledClaim]) -> float:
    """Confidence from claim support, per the answer_confidence rule.

    Supported claims raise confidence, contradicted claims cap it hard and
    unresolved claims discount it. With no reconciliations the default is a
    conservative midpoint.
    """
    if not reconciliations:
        return 0.5
    total = len(reconciliations)
    supported = sum(1 for r in reconciliations if r.status == SUPPORTED)
    contradicted = sum(1 for r in reconciliations if r.status == CONTRADICTED)
    score = supported / total
    if contradicted:
        score = min(score, 0.4)
    return round(min(max(score, 0.0), 1.0), 4)


def compose(
    answer_text: str,
    claims: Sequence[CitedClaim | dict],
    as_of: datetime,
    sql_text: str | None = None,
    exa_request_ids: Sequence[str] = (),
    reconciliations: Sequence[ReconciledClaim] = (),
    confidence: float | None = None,
    caveats: Sequence[str] = (),
) -> AnswerBundle:
    """Compose the final answer bundle (step 12) with lineage (step 13).

    Raises ValueError when no claims are supplied, and pydantic validation
    rejects any claim without evidence IDs. The bundle's evidence_ids are
    the ordered union of every claim's evidence, and contradicted or
    unresolved reconciliations are appended as caveats.
    """
    if not claims:
        raise ValueError(
            "an answer must carry at least one cited claim; factual output "
            "without evidence lineage is not allowed"
        )

    typed_claims = [
        c if isinstance(c, CitedClaim) else CitedClaim.model_validate(c)
        for c in claims
    ]

    evidence_ids: list[str] = []
    for claim in typed_claims:
        for evidence_id in claim.evidence_ids:
            if evidence_id not in evidence_ids:
                evidence_ids.append(evidence_id)

    all_caveats = list(caveats)
    for rec in reconciliations:
        if rec.status == CONTRADICTED:
            all_caveats.append(f"contradicted: {rec.key}; {rec.note}")
        elif rec.status == UNRESOLVED:
            all_caveats.append(f"unresolved: {rec.key}; {rec.note}")

    final_confidence = (
        confidence if confidence is not None else _derived_confidence(reconciliations)
    )

    return AnswerBundle(
        answer_text=answer_text,
        confidence=final_confidence,
        caveats=all_caveats,
        sql_text=sql_text,
        as_of=as_of,
        evidence_ids=evidence_ids,
        exa_request_ids=list(exa_request_ids),
        claims=typed_claims,
    )
