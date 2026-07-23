"""Tests for fmi.agent.answer (LLM + Exa sheet, steps 12 and 13)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from fmi.agent.answer import AnswerBundle, CitedClaim, compose
from fmi.agent.research import Claim, ReconciledClaim

AS_OF = datetime(2026, 6, 30, tzinfo=timezone.utc)


def _claim(key: str = "k1", evidence: tuple[str, ...] = ("ev-1",)) -> CitedClaim:
    return CitedClaim(key=key, text="a factual claim", evidence_ids=list(evidence))


def test_compose_builds_bundle_with_evidence_union():
    bundle = compose(
        "Answer.",
        claims=[_claim("k1", ("ev-1", "ev-2")), _claim("k2", ("ev-2", "ev-3"))],
        as_of=AS_OF,
        sql_text="SELECT 1 LIMIT 1",
        exa_request_ids=["exa-1"],
        confidence=0.8,
    )
    assert isinstance(bundle, AnswerBundle)
    assert bundle.evidence_ids == ["ev-1", "ev-2", "ev-3"]
    assert bundle.exa_request_ids == ["exa-1"]
    assert bundle.as_of == AS_OF


def test_compose_rejects_empty_claims():
    with pytest.raises(ValueError, match="cited claim"):
        compose("Answer.", claims=[], as_of=AS_OF, confidence=0.5)


def test_claim_without_evidence_ids_rejected():
    with pytest.raises(ValidationError):
        CitedClaim(key="k", text="claim", evidence_ids=[])


def test_compose_rejects_dict_claim_without_evidence():
    with pytest.raises(ValidationError):
        compose(
            "Answer.",
            claims=[{"key": "k", "text": "claim", "evidence_ids": []}],
            as_of=AS_OF,
            confidence=0.5,
        )


def test_confidence_bounds_enforced():
    with pytest.raises(ValidationError):
        compose("Answer.", claims=[_claim()], as_of=AS_OF, confidence=1.5)
    with pytest.raises(ValidationError):
        compose("Answer.", claims=[_claim()], as_of=AS_OF, confidence=-0.1)


def _rec(status: str, key: str = "k") -> ReconciledClaim:
    return ReconciledClaim(
        key=key,
        status=status,
        claims=(Claim(key=key, statement="s", source="local", value=1.0),),
        note="note",
    )


def test_contradicted_reconciliation_becomes_caveat():
    bundle = compose(
        "Answer.",
        claims=[_claim()],
        as_of=AS_OF,
        reconciliations=[_rec("contradicted")],
    )
    assert any(c.startswith("contradicted:") for c in bundle.caveats)
    # A contradiction caps derived confidence.
    assert bundle.confidence <= 0.4


def test_unresolved_reconciliation_becomes_caveat():
    bundle = compose(
        "Answer.",
        claims=[_claim()],
        as_of=AS_OF,
        reconciliations=[_rec("unresolved")],
    )
    assert any(c.startswith("unresolved:") for c in bundle.caveats)


def test_supported_reconciliations_raise_derived_confidence():
    bundle = compose(
        "Answer.",
        claims=[_claim()],
        as_of=AS_OF,
        reconciliations=[_rec("supported", "a"), _rec("supported", "b")],
    )
    assert bundle.confidence == 1.0
    assert bundle.caveats == []


def test_claim_kinds_are_typed():
    claim = CitedClaim(
        key="k", text="derived", evidence_ids=["ev-1"], kind="calculation"
    )
    assert claim.kind == "calculation"
    with pytest.raises(ValidationError):
        CitedClaim(key="k", text="x", evidence_ids=["ev-1"], kind="vibes")
