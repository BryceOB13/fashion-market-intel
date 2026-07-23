"""Tests for fmi.agent.research (LLM + Exa sheet, steps 8 to 11)."""

from __future__ import annotations

from fmi.agent.intent import QueryIntent
from fmi.agent.research import (
    CONTRADICTED,
    SUPPORTED,
    UNRESOLVED,
    Claim,
    build_manifest,
    detect_gaps,
    needs_research,
    reconcile,
    research_mode_names,
)


def _intent(**overrides) -> QueryIntent:
    base = dict(
        question="Why is the Helmut Lang astro jacket resurging?",
        entities=["Helmut Lang"],
        terms=["astro"],
        market_measures=["Resurgence score"],
        evidence_need=["market", "cultural"],
    )
    base.update(overrides)
    return QueryIntent(**base)


def test_gaps_found_when_local_corpus_is_empty():
    gaps = detect_gaps(_intent(), local_evidence=[])
    assert gaps
    assert needs_research(gaps)
    subjects = {g.subject for g in gaps}
    assert subjects == {"Helmut Lang", "astro"}


def test_gap_modes_come_from_the_spec():
    valid_modes = set(research_mode_names())
    gaps = detect_gaps(_intent(), local_evidence=[])
    assert {g.research_mode for g in gaps} <= valid_modes


def test_no_gaps_when_local_evidence_covers_roles():
    local = [
        {"subject": s, "temporal_role": role}
        for s in ("Helmut Lang", "astro")
        for role in ("contemporaneous", "retrospective")
    ]
    gaps = detect_gaps(_intent(), local_evidence=local)
    assert gaps == []
    assert not needs_research(gaps)


def test_no_cultural_need_means_no_contemporaneous_gap():
    intent = _intent(evidence_need=["market"], market_measures=["Sold volume"])
    gaps = detect_gaps(intent, local_evidence=[])
    assert gaps == []


def test_manifest_builds_one_request_per_gap():
    gaps = detect_gaps(_intent(), local_evidence=[])
    manifest = build_manifest(gaps)
    assert len(manifest.requests) == len(gaps)
    for request in manifest.requests:
        assert request.query
        assert request.subject in {"Helmut Lang", "astro"}
        assert "{" not in request.query  # placeholders fully resolved
    assert manifest.to_json()


def test_manifest_carries_time_filters():
    gaps = detect_gaps(_intent(), local_evidence=[])
    manifest = build_manifest(
        gaps, time_filters={"start_published_date": "2024-01-01"}
    )
    assert all(
        r.filters.get("start_published_date") == "2024-01-01"
        for r in manifest.requests
    )


def test_reconcile_supported_when_sources_agree():
    local = [Claim(key="k", statement="s", source="local", value=100.0)]
    web = [Claim(key="k", statement="s", source="web", value=101.0)]
    results = reconcile(local, web)
    assert len(results) == 1
    assert results[0].status == SUPPORTED


def test_reconcile_contradiction_preserves_both_values():
    local = [Claim(key="k", statement="s", source="local", value=100.0)]
    web = [Claim(key="k", statement="s", source="web", value=250.0)]
    results = reconcile(local, web)
    assert results[0].status == CONTRADICTED
    # Both values survive verbatim; nothing is averaged.
    assert "100.0" in results[0].note
    assert "250.0" in results[0].note
    assert "175" not in results[0].note
    values = {c.value for c in results[0].claims}
    assert values == {100.0, 250.0}


def test_reconcile_single_source_is_unresolved():
    local = [Claim(key="only-local", statement="s", source="local", value=1.0)]
    results = reconcile(local, [])
    assert results[0].status == UNRESOLVED


def test_reconcile_string_values_compare_case_insensitively():
    local = [Claim(key="k", statement="s", source="local", value="Nylon")]
    web = [Claim(key="k", statement="s", source="web", value="nylon")]
    assert reconcile(local, web)[0].status == SUPPORTED


def test_reconcile_is_deterministic_and_sorted_by_key():
    local = [
        Claim(key="b", statement="s", source="local", value=1.0),
        Claim(key="a", statement="s", source="local", value=2.0),
    ]
    results = reconcile(local, [])
    assert [r.key for r in results] == ["a", "b"]
    assert reconcile(local, []) == results
