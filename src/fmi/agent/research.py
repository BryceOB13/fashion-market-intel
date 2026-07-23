"""Web research decision, Exa manifest building and claim reconciliation.

Implements steps 8 through 11 of the LLM + Exa sheet:

- Step 8, decide on web research: "Use Exa only when the local corpus lacks
  current, contemporaneous or primary-source evidence."
- Step 9, build Exa searches: domain and date bounded searches from
  resolved entities, exact phrases and missing evidence types, persisted as
  an Exa query manifest.
- Step 10 is fetch and normalize; the fetch itself lives with the capture
  layer, this module only shapes the manifest it consumes.
- Step 11, reconcile claims: "surface disagreement rather than averaging it
  away." Disagreeing values are preserved verbatim as a contradiction.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Iterable, Sequence

from fmi import spec as fmi_spec
from fmi.agent.intent import QueryIntent

CONTEMPORANEOUS = "contemporaneous"
RETROSPECTIVE = "retrospective"

MODE_CONTEMPORANEOUS = "Contemporaneous collection language"
MODE_RESURGENCE = "Later resurgence"

SUPPORTED = "supported"
CONTRADICTED = "contradicted"
UNRESOLVED = "unresolved"


@dataclass(frozen=True)
class EvidenceGap:
    """One missing evidence type for one subject (step 8 gap list)."""

    subject: str
    evidence_type: str
    research_mode: str
    reason: str


def research_mode_names() -> list[str]:
    """The six Exa research mode names from the LLM + Exa sheet."""
    return [row["research_mode"] for row in fmi_spec.exa_research_modes()]


def _subjects(intent: QueryIntent) -> list[str]:
    subjects: list[str] = []
    for name in list(intent.entities) + list(intent.terms):
        if name not in subjects:
            subjects.append(name)
    return subjects


def detect_gaps(
    intent: QueryIntent,
    local_evidence: Iterable[dict],
) -> list[EvidenceGap]:
    """Find evidence types the local corpus lacks for the question (step 8).

    local_evidence rows describe what step 7 already retrieved locally; each
    row carries at least subject and temporal_role. A subject with no
    contemporaneous document gets a contemporaneous-language gap, and a
    subject with no retrospective document gets a resurgence gap when the
    question asks about resurgence or cultural evidence. No gaps means no
    web research.
    """
    by_subject: dict[str, set[str]] = {}
    for row in local_evidence:
        subject = str(row.get("subject", ""))
        role = str(row.get("temporal_role", ""))
        by_subject.setdefault(subject, set()).add(role)

    wants_cultural = "cultural" in intent.evidence_need
    wants_resurgence = any(
        "resurgence" in m.lower() for m in intent.market_measures
    )

    gaps: list[EvidenceGap] = []
    for subject in _subjects(intent):
        roles = by_subject.get(subject, set())
        if wants_cultural and CONTEMPORANEOUS not in roles:
            gaps.append(
                EvidenceGap(
                    subject=subject,
                    evidence_type=CONTEMPORANEOUS,
                    research_mode=MODE_CONTEMPORANEOUS,
                    reason=(
                        "local corpus has no contemporaneous document for "
                        f"{subject}"
                    ),
                )
            )
        if (wants_cultural or wants_resurgence) and RETROSPECTIVE not in roles:
            gaps.append(
                EvidenceGap(
                    subject=subject,
                    evidence_type=RETROSPECTIVE,
                    research_mode=MODE_RESURGENCE,
                    reason=(
                        "local corpus has no retrospective or resurgence "
                        f"coverage for {subject}"
                    ),
                )
            )
    return gaps


def needs_research(gaps: Sequence[EvidenceGap]) -> bool:
    """Step 8 routing decision: research runs only when gaps exist."""
    return len(gaps) > 0


@dataclass(frozen=True)
class ExaRequest:
    """One planned Exa search, persisted in the query manifest."""

    research_mode: str
    query: str
    subject: str
    filters: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ExaManifest:
    """Step 9 persisted output: the full set of planned searches.

    The manifest is stored so query_traces.exa_request_ids can join back to
    exactly what was asked of the web.
    """

    requests: tuple[ExaRequest, ...] = ()

    def to_json(self) -> str:
        return json.dumps(
            [
                {
                    "research_mode": r.research_mode,
                    "query": r.query,
                    "subject": r.subject,
                    "filters": r.filters,
                }
                for r in self.requests
            ],
            sort_keys=True,
        )


_PLACEHOLDER_RE = re.compile(r"\{[^{}]+\}")
_PLACEHOLDER_FIELDS_RE = re.compile(r"\{([^{}]+)\}")


def _fallback_mode_query(mode_row: dict, subject: str) -> str:
    """Fill a research mode query pattern without the capture layer.

    The first placeholder takes the subject; remaining placeholders are
    dropped because inventing values for them would be guessing.
    """
    pattern = mode_row["query_pattern"]
    filled = _PLACEHOLDER_RE.sub(subject, pattern, count=1)
    filled = _PLACEHOLDER_RE.sub("", filled)
    return re.sub(r"\s+", " ", filled).strip()


def _mode_row(mode_name: str) -> dict:
    for row in fmi_spec.exa_research_modes():
        if row["research_mode"] == mode_name:
            return row
    raise KeyError(f"unknown Exa research mode: {mode_name}")


def _capture_mode_query(mode_row: dict, subject: str) -> object | None:
    """Build one ExaQuery through fmi.capture.apis.exa when it can run cleanly.

    The capture layer's build_mode_query requires every query pattern
    placeholder as a keyword argument and, for some modes, an event date. A
    gap only carries a subject, so the capture path is used for
    single-placeholder modes and any failure falls back to the local pattern
    fill, because inventing values for missing parameters would be guessing.
    The import stays inside this function so exa wiring loads lazily.
    """
    try:
        from fmi.capture.apis.exa import (  # type: ignore[import-not-found]
            build_mode_query,
        )
    except Exception:
        return None
    fields = _PLACEHOLDER_FIELDS_RE.findall(mode_row["query_pattern"])
    if len(fields) != 1:
        return None
    try:
        return build_mode_query(mode_row["research_mode"], **{fields[0]: subject})
    except Exception:
        return None


def build_manifest(
    gaps: Sequence[EvidenceGap],
    time_filters: dict | None = None,
) -> ExaManifest:
    """Build the Exa query manifest from the gap list (step 9).

    Uses fmi.capture.apis.exa.build_mode_query (lazily imported) when the
    mode can be built from the subject alone, otherwise fills the sheet's
    query pattern locally. Date and domain filters are carried on every
    request so searches stay bounded; explicit time_filters always win over
    the mode's derived window.
    """
    requests: list[ExaRequest] = []
    for gap in gaps:
        mode_row = _mode_row(gap.research_mode)
        exa_query = _capture_mode_query(mode_row, gap.subject)
        if exa_query is not None:
            query = str(getattr(exa_query, "query", "")).strip()
        else:
            query = ""
        if not query:
            query = _fallback_mode_query(mode_row, gap.subject)
        filters = dict(time_filters or {})
        filters.setdefault("mode_filters", mode_row.get("filters", ""))
        if exa_query is not None:
            start = getattr(exa_query, "start_published_date", None)
            end = getattr(exa_query, "end_published_date", None)
            if start:
                filters.setdefault("start_published_date", start)
            if end:
                filters.setdefault("end_published_date", end)
        requests.append(
            ExaRequest(
                research_mode=gap.research_mode,
                query=query,
                subject=gap.subject,
                filters=filters,
            )
        )
    return ExaManifest(requests=tuple(requests))


@dataclass(frozen=True)
class Claim:
    """One factual claim with its evidence lineage.

    key identifies what the claim is about (for example
    "median_sold_price:entity:2024-06"); claims from different sources with
    the same key are comparable. source is "local" for DuckDB results and
    "web" for Exa-derived evidence.
    """

    key: str
    statement: str
    source: str
    value: float | str | None = None
    evidence_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReconciledClaim:
    """Step 11 persisted output: one key with its reconciliation status.

    All contributing claims are preserved; a contradiction keeps both
    values verbatim in the note instead of averaging them.
    """

    key: str
    status: str
    claims: tuple[Claim, ...]
    note: str = ""


def _values_agree(a: Claim, b: Claim, rel_tol: float) -> bool:
    if a.value is None or b.value is None:
        return a.value is None and b.value is None
    if isinstance(a.value, (int, float)) and isinstance(b.value, (int, float)):
        scale = max(abs(float(a.value)), abs(float(b.value)), 1e-12)
        return abs(float(a.value) - float(b.value)) / scale <= rel_tol
    return str(a.value).strip().casefold() == str(b.value).strip().casefold()


def reconcile(
    local_claims: Sequence[Claim],
    web_claims: Sequence[Claim],
    rel_tol: float = 0.05,
) -> list[ReconciledClaim]:
    """Compare web evidence with local results per key (step 11).

    A key becomes supported when both sources are present and agree,
    contradicted when they disagree (both values preserved in the note),
    and unresolved when only one source speaks. Disagreement is never
    averaged away.
    """
    grouped: dict[str, list[Claim]] = {}
    for claim in list(local_claims) + list(web_claims):
        grouped.setdefault(claim.key, []).append(claim)

    results: list[ReconciledClaim] = []
    for key in sorted(grouped):
        claims = grouped[key]
        sources = {c.source for c in claims}
        if len(sources) < 2:
            only = next(iter(sources)) if sources else "unknown"
            results.append(
                ReconciledClaim(
                    key=key,
                    status=UNRESOLVED,
                    claims=tuple(claims),
                    note=f"only {only} evidence; no corroborating source",
                )
            )
            continue
        local = [c for c in claims if c.source == "local"]
        web = [c for c in claims if c.source != "local"]
        disagreements = [
            (a, b)
            for a in local
            for b in web
            if not _values_agree(a, b, rel_tol)
        ]
        if disagreements:
            a, b = disagreements[0]
            results.append(
                ReconciledClaim(
                    key=key,
                    status=CONTRADICTED,
                    claims=tuple(claims),
                    note=(
                        f"disagreement preserved, not averaged: "
                        f"local={a.value!r} vs web={b.value!r}"
                    ),
                )
            )
        else:
            results.append(
                ReconciledClaim(
                    key=key,
                    status=SUPPORTED,
                    claims=tuple(claims),
                    note="local and web evidence agree",
                )
            )
    return results
