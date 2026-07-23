"""Language resolution for parsed intents.

Implements step 2 of the LLM + Exa sheet: "Match exact aliases,
hybrid-search similar terms and inspect nearby graph relationships." The
persisted output is resolved entities/terms with candidates and confidence,
stored on query_traces.resolved_entities_json with alternatives retained.

Alias resolution delegates to fmi.linking.entity_resolution when that
module is importable; hybrid search is an injected callable so the LanceDB
wiring stays optional. When neither is available the mention is returned
unresolved with zero confidence rather than guessed, per the Collection
Standard rule that missing values stay NULL.
"""

from __future__ import annotations

from typing import Callable, Protocol

from pydantic import BaseModel, Field

from fmi.agent.intent import QueryIntent


class Candidate(BaseModel):
    """One candidate identity for a mention, with lineage of how it matched."""

    candidate_id: str
    name: str
    score: float = Field(ge=0.0, le=1.0)
    method: str = "alias"


class ResolvedMention(BaseModel):
    """A question mention with its ranked candidates and overall confidence.

    Alternatives are retained per the query_traces derivation rule; the top
    candidate is a convenience view, never a replacement for the list.
    """

    mention: str
    kind: str  # "entity" or "term"
    candidates: list[Candidate] = Field(default_factory=list)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)

    @property
    def top(self) -> Candidate | None:
        return self.candidates[0] if self.candidates else None


class ResolvedIntent(BaseModel):
    """Step 2 persisted output: every mention with candidates and confidence."""

    entities: list[ResolvedMention] = Field(default_factory=list)
    terms: list[ResolvedMention] = Field(default_factory=list)

    def unresolved(self) -> list[ResolvedMention]:
        return [
            m for m in self.entities + self.terms if not m.candidates
        ]


class HybridSearch(Protocol):
    """Injected hybrid full-text/vector search hook (LanceDB optional).

    Takes the mention text and kind, returns candidate dicts with
    candidate_id, name, score and optionally method.
    """

    def __call__(self, text: str, kind: str) -> list[dict]: ...


def _alias_resolver() -> Callable[[str, str], list[dict]] | None:
    """Exact-alias resolver from fmi.linking.entity_resolution, if present.

    The linking module is owned by another part of the pipeline and may not
    be importable; in that case alias matching is skipped.
    """
    try:
        from fmi.linking import entity_resolution  # type: ignore[import-not-found]
    except Exception:
        return None
    for name in ("resolve_alias", "resolve_mention", "resolve"):
        fn = getattr(entity_resolution, name, None)
        if callable(fn):
            def _call(text: str, kind: str, _fn=fn) -> list[dict]:
                result = _fn(text, kind=kind)
                return list(result) if result else []

            return _call
    return None


def _to_candidates(rows: list[dict], default_method: str) -> list[Candidate]:
    candidates = []
    for row in rows:
        candidates.append(
            Candidate(
                candidate_id=str(row.get("candidate_id") or row.get("id") or ""),
                name=str(row.get("name") or row.get("canonical_name") or ""),
                score=float(min(max(row.get("score", 0.0), 0.0), 1.0)),
                method=str(row.get("method") or default_method),
            )
        )
    return sorted(candidates, key=lambda c: (-c.score, c.candidate_id))


def resolve_mention(
    mention: str,
    kind: str,
    hybrid_search: HybridSearch | None = None,
) -> ResolvedMention:
    """Resolve one mention: exact aliases first, then hybrid search.

    Confidence is the top candidate score, or zero when nothing matched.
    Unresolvable mentions are reported as such, never silently dropped or
    guessed.
    """
    candidates: list[Candidate] = []

    alias = _alias_resolver()
    if alias is not None:
        candidates.extend(_to_candidates(alias(mention, kind), "alias"))

    if hybrid_search is not None:
        seen = {c.candidate_id for c in candidates}
        hybrid = _to_candidates(hybrid_search(mention, kind), "embedding")
        candidates.extend(c for c in hybrid if c.candidate_id not in seen)

    candidates = sorted(candidates, key=lambda c: (-c.score, c.candidate_id))
    confidence = candidates[0].score if candidates else 0.0
    return ResolvedMention(
        mention=mention, kind=kind, candidates=candidates, confidence=confidence
    )


def resolve_intent(
    intent: QueryIntent,
    hybrid_search: HybridSearch | None = None,
) -> ResolvedIntent:
    """Resolve every entity and term mention in a parsed intent (step 2)."""
    return ResolvedIntent(
        entities=[
            resolve_mention(e, "entity", hybrid_search) for e in intent.entities
        ],
        terms=[resolve_mention(t, "term", hybrid_search) for t in intent.terms],
    )
