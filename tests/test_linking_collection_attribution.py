"""Tests for collection attribution (Metrics sheet, Collection attribution row).

Covers multi-candidate retention (candidates stay side by side, never a
silent single winner), confidence ordering of exact code matches above
text-evidence-only candidates, the injected image-similarity hook, and
the evidence lineage requirement on non-exact candidates.
"""

from __future__ import annotations

import pytest

from fmi.linking.collection_attribution import (
    ATTRIBUTION_VERSION,
    AttributionSignals,
    CollectionAttributor,
)

COLLECTIONS = [
    {
        "collection_id": "c1",
        "brand": "Raf Simons",
        "collection_label_raw": "Riot Riot Riot",
        "year": 2001,
    },
    {
        "collection_id": "c2",
        "brand": "Raf Simons",
        "collection_label_raw": "Consumed",
        "year": 2003,
    },
    {
        "collection_id": "c3",
        "brand": "Helmut Lang",
        "collection_label_raw": "Painter",
        "year": 1998,
    },
]

STYLE_CODES = {"RS-01-RIOT": "c1"}


def _attributor(**kwargs) -> CollectionAttributor:
    return CollectionAttributor(COLLECTIONS, style_codes=STYLE_CODES, **kwargs)


# Multi-candidate retention ----------------------------------------------


def test_ambiguous_text_keeps_every_candidate():
    rows = _attributor().attribute(
        text="Raf Simons archive bomber 2001", evidence_id="ev-1"
    )
    # Both Raf Simons collections have text support; neither is dropped.
    assert [r["collection_id"] for r in rows] == ["c1", "c2"]
    assert all(r["needs_review"] for r in rows)
    assert rows[0]["confidence"] > rows[1]["confidence"]


def test_exact_and_metadata_candidates_coexist():
    rows = _attributor().attribute(
        style_code="RS-01-RIOT",
        source_collection_label="Consumed",
        evidence_id="ev-2",
    )
    by_id = {r["collection_id"]: r for r in rows}
    assert set(by_id) == {"c1", "c2"}
    assert by_id["c1"]["method"] == "exact_id"
    assert by_id["c2"]["method"] == "rule"
    # Contradictory signals mean review, not a silent winner.
    assert all(r["needs_review"] for r in rows)


def test_rows_sorted_best_first_with_stable_tiebreak():
    rows = _attributor().attribute(text="Raf Simons grail", evidence_id="ev-3")
    assert [r["collection_id"] for r in rows] == ["c1", "c2"]
    assert rows[0]["confidence"] == rows[1]["confidence"]


# Confidence ordering ----------------------------------------------------


def test_exact_code_outranks_text_evidence_only():
    rows = _attributor().attribute(
        style_code="RS-01-RIOT",
        text="Raf Simons Consumed 2003 runway piece",
        evidence_id="ev-4",
    )
    by_id = {r["collection_id"]: r for r in rows}
    assert by_id["c1"]["method"] == "exact_id"
    assert by_id["c2"]["method"] == "alias"
    assert by_id["c1"]["confidence"] > by_id["c2"]["confidence"]
    assert rows[0]["collection_id"] == "c1"


def test_signal_hierarchy_exact_then_metadata_then_text():
    attributor = _attributor()
    exact = attributor.score(AttributionSignals(exact_code_match=True))
    metadata = attributor.score(AttributionSignals(source_metadata_match=True))
    text = attributor.score(AttributionSignals(label_text_score=1.0))
    assert exact > metadata > text > 0.0


def test_score_is_monotonic_in_added_signals():
    attributor = _attributor()
    base = attributor.score(AttributionSignals(label_text_score=0.5))
    stacked = attributor.score(
        AttributionSignals(label_text_score=0.5, source_metadata_match=True)
    )
    assert stacked > base


def test_source_metadata_field_matches_collection_label():
    # The RealReal-style source collection field maps to a rule link.
    rows = _attributor().attribute(
        source_collection_label="Riot Riot Riot", evidence_id="ev-5"
    )
    assert [r["collection_id"] for r in rows] == ["c1"]
    assert rows[0]["method"] == "rule"
    assert rows[0]["signals"]["source_metadata_match"] is True


# Image similarity hook --------------------------------------------------


def test_injected_image_similarity_raises_candidate_score():
    def image_hook(image_ref, collection_id):
        return {"c2": 0.9, "c3": 0.1}.get(collection_id, 0.0)

    plain = _attributor().attribute(text="Raf Simons piece", evidence_id="ev-6")
    hooked = _attributor(image_similarity=image_hook).attribute(
        text="Raf Simons piece", image_ref="sha256:abc", evidence_id="ev-6"
    )
    plain_by_id = {r["collection_id"]: r for r in plain}
    hooked_by_id = {r["collection_id"]: r for r in hooked}

    assert hooked_by_id["c2"]["confidence"] > plain_by_id["c2"]["confidence"]
    assert hooked_by_id["c2"]["signals"]["image_similarity"] == 0.9
    assert hooked_by_id["c1"]["confidence"] == plain_by_id["c1"]["confidence"]
    # The image signal reorders the candidates without dropping any.
    assert hooked[0]["collection_id"] == "c2"
    assert "c1" in hooked_by_id


def test_image_only_candidate_uses_embedding_method():
    def image_hook(image_ref, collection_id):
        return 0.4 if collection_id == "c3" else 0.0

    rows = _attributor(image_similarity=image_hook).attribute(
        image_ref="sha256:abc", evidence_id="ev-7"
    )
    assert [r["collection_id"] for r in rows] == ["c3"]
    assert rows[0]["method"] == "embedding"


def test_hook_not_called_without_image_ref():
    calls = []

    def image_hook(image_ref, collection_id):
        calls.append(collection_id)
        return 1.0

    rows = _attributor(image_similarity=image_hook).attribute(
        text="Raf Simons piece", evidence_id="ev-8"
    )
    assert calls == []
    assert all(r["signals"]["image_similarity"] == 0.0 for r in rows)


# Evidence requirements --------------------------------------------------


def test_non_exact_candidates_require_evidence_id():
    with pytest.raises(ValueError, match="evidence_id"):
        _attributor().attribute(text="Raf Simons Riot Riot Riot")


def test_exact_only_match_needs_no_evidence_or_review():
    rows = _attributor().attribute(style_code="RS-01-RIOT")
    assert [r["collection_id"] for r in rows] == ["c1"]
    row = rows[0]
    assert row["method"] == "exact_id"
    assert row["confidence"] == pytest.approx(0.97)
    assert row["evidence_id"] is None
    assert row["needs_review"] is False


def test_rows_carry_lineage_and_version():
    rows = _attributor().attribute(text="Raf Simons Consumed", evidence_id="ev-9")
    for row in rows:
        assert row["evidence_id"] == "ev-9"
        assert row["mapping_version"] == ATTRIBUTION_VERSION
        assert set(row["signals"]) == {
            "exact_code_match",
            "label_text_score",
            "source_metadata_match",
            "image_similarity",
        }


def test_confidence_floor_filters_before_raising():
    attributor = CollectionAttributor(
        COLLECTIONS, style_codes=STYLE_CODES, min_confidence=0.5
    )
    # Weak text-only candidates fall below the floor and are dropped, so
    # there is no surviving non-exact row to demand evidence.
    assert attributor.attribute(text="Raf Simons piece") == []


def test_no_signal_no_candidates():
    assert _attributor().attribute(text="totally unrelated words") == []
