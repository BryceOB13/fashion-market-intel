"""Tests for attribute-vocabulary discovery (fmi.vocab.discovery).

These assert the behaviours that make discovery trustworthy: it finds real
attribute language, it refuses filler, it keeps the three registers apart,
and it declines to guess a facet it cannot ground in a seed.
"""

from __future__ import annotations

import pytest

from fmi.vocab.discovery import (
    FACET_SEEDS,
    MAX_PHRASE,
    REGISTERS,
    discover_terms,
    extract_candidates,
    normalize_term,
)


def _docs(texts, register="seller", period="2024-01"):
    return [(t, register, period) for t in texts]


# --- normalisation ---------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Acid-Washed", "acid washed"),
        ("  HAND  PAINTED  ", "hand painted"),
        ("sun_faded", "sun faded"),
        ("Blown-Out!!", "blown out"),
    ],
)
def test_normalize_folds_hyphens_and_case(raw, expected):
    assert normalize_term(raw) == expected


def test_hyphen_and_space_forms_become_one_term():
    """acid-washed and acid washed are the same term, and must fold."""
    assert normalize_term("acid-washed") == normalize_term("acid washed")


# --- candidate extraction -------------------------------------------------


def test_extracts_modifier_before_a_garment_noun():
    found = {c for c, _ in extract_candidates("a beautiful acid washed denim jacket")}
    assert "acid washed" in found
    assert "washed" in found


def test_anchor_is_the_garment_noun_including_plurals():
    anchors = {a for _, a in extract_candidates("baggy jeans and boxy tees")}
    assert "jean" in anchors or "jeans" in anchors.union({"jean"})
    assert any(a in ("tee", "tees") for a in anchors)


def test_candidate_never_ends_in_a_stopword():
    """"of the" and "with a" are prepositional debris, not attributes."""
    for candidate, _ in extract_candidates("the back of the jacket"):
        assert not candidate.endswith(" the")
        assert candidate not in ("of the", "with a")


def test_phrase_length_is_capped():
    for candidate, _ in extract_candidates("one two three four five six jacket"):
        assert len(candidate.split()) <= MAX_PHRASE


def test_pure_stopword_phrases_are_dropped():
    found = {c for c, _ in extract_candidates("this is the jacket")}
    assert "is the" not in found
    assert "the" not in found


# --- discovery ------------------------------------------------------------


def test_finds_real_attribute_language_and_dates_it():
    # "denim" is itself a garment anchor, so in the first phrasing the
    # window before it is exactly "hand painted". In the second, "leather"
    # is not an anchor, so the window before "jacket" is the longer
    # "hand painted leather" and contributes to that candidate instead.
    # Hence 30 hits for "hand painted", not 60: the counts follow the
    # anchor structure rather than the document count.
    docs = [("hand painted denim jacket", "seller", "2024-01")] * 30
    docs += [("hand painted leather jacket", "seller", "2024-06")] * 30
    terms, report = discover_terms(docs, min_frequency=10, min_distinctiveness=0.01)
    by_term = {t.term: t for t in terms}
    assert "hand painted" in by_term
    entry = by_term["hand painted"]
    assert entry.near_garment == 30
    assert by_term["hand painted leather"].near_garment == 30
    # Dating spans both phrasings because first/last_seen track the term
    # across every document it appeared in.
    assert entry.first_seen == "2024-01"
    assert by_term["hand painted leather"].first_seen == "2024-06"
    assert report.documents == 60
    assert entry.facet == "decoration"


def test_filler_is_dropped_by_distinctiveness_not_frequency():
    """A frequent phrase that is mostly NOT near a garment must be dropped.

    "photo shoot" sits next to a jacket occasionally and all over the
    corpus otherwise, so its distinctiveness is low even though its raw
    count is high. This is the filter that separates attribute language
    from chatter. Note the phrase must be made of non-stopwords to reach
    this filter at all: something like "really nice" is discarded earlier
    by the stopword rule and never becomes a candidate.
    """
    docs = _docs(["photo shoot jacket"] * 12)
    # Same phrase, many times, nowhere near a garment noun.
    docs += _docs(["photo shoot photo shoot photo shoot"] * 200)
    terms, report = discover_terms(docs, min_frequency=5, min_distinctiveness=0.25)
    assert "photo shoot" not in {t.term for t in terms}
    assert report.dropped_below_distinctiveness >= 1
    # And the filter is load-bearing: relax it and the phrase comes back.
    kept_loose, _ = discover_terms(docs, min_frequency=5, min_distinctiveness=0.0)
    assert "photo shoot" in {t.term for t in kept_loose}


def test_frequency_floor_is_enforced_and_counted():
    docs = _docs(["chartreuse jacket"] * 3)
    terms, report = discover_terms(docs, min_frequency=25)
    assert "chartreuse" not in {t.term for t in terms}
    assert report.dropped_below_frequency >= 1


def test_registers_are_recorded_separately_never_merged():
    docs = _docs(["cropped jacket"] * 20, register="community")
    docs += _docs(["cropped jacket"] * 20, register="seller")
    terms, _ = discover_terms(docs, min_frequency=5, min_distinctiveness=0.01)
    entry = next(t for t in terms if t.term == "cropped")
    assert entry.registers["community"] == 20
    assert entry.registers["seller"] == 20
    # The diffusion question depends on these staying distinct.
    assert set(entry.registers) <= set(REGISTERS)


def test_unknown_register_is_rejected_loudly():
    with pytest.raises(ValueError, match="register must be one of"):
        discover_terms([("cropped jacket", "twitter", "2024-01")])


def test_facet_assigned_when_a_seed_grounds_it():
    docs = _docs(["oversized jacket"] * 30)
    terms, _ = discover_terms(docs, min_frequency=5, min_distinctiveness=0.01)
    entry = next(t for t in terms if t.term == "oversized")
    assert entry.facet == "fit"


def test_ungrounded_term_is_left_unassigned_rather_than_guessed():
    """An unmatched term must surface as None, not be filed under a guess."""
    docs = _docs(["chartreuse jacket"] * 30)
    terms, report = discover_terms(docs, min_frequency=5, min_distinctiveness=0.01)
    entry = next(t for t in terms if t.term == "chartreuse")
    assert entry.facet is None
    assert any("matched no facet seed" in n for n in report.notes)


def test_facet_seeds_cover_the_attributes_the_brief_named():
    """The brief asked for oversized, baggy, painted, distressing, decoration,
    material. Each must be reachable from a seed."""
    flat = {s for seeds in FACET_SEEDS.values() for s in seeds}
    assert "oversized" in flat and "baggy" in flat
    assert "hand painted" in flat            # decoration method
    assert "acid washed" in flat             # distressing method
    assert any(m in flat for m in ("leather", "cashmere", "denim"))  # material
    assert {"fit", "silhouette", "distressing", "decoration", "material",
            "construction", "era", "palette", "condition"} <= set(FACET_SEEDS)


def test_report_totals_are_internally_consistent():
    docs = _docs(["acid washed denim jacket"] * 40)
    terms, report = discover_terms(docs, min_frequency=5, min_distinctiveness=0.01)
    assert report.candidates_kept == len(terms)
    assert report.candidates_raw >= report.candidates_kept
    assert report.documents == 40


def test_leading_articles_are_trimmed_not_kept_as_vocabulary():
    """"a black jacket" is about "black", not about "a black".

    Without trimming, the candidate list fills with article debris that
    looks like vocabulary. Verified against real Reddit text where
    "a black" and "a t" were both surfacing as top candidates.
    """
    found = {c for c, _ in extract_candidates("a black jacket")}
    assert "black" in found
    assert "a black" not in found
    # "a t-shirt" collapses to a fragment too short to keep.
    short = {c for c, _ in extract_candidates("a t shirt")}
    assert "a t" not in short


def test_one_position_counts_once_even_before_several_anchors():
    """Distinctiveness is a ratio and must never exceed 1.0.

    "trooper t shirt tee" puts two garment anchors after the same phrase.
    Counting the phrase once per anchor pushed near_garment above the
    phrase's own corpus count and produced a distinctiveness of 2.0,
    observed on real archived Grailed titles.
    """
    pairs = list(extract_candidates("trooper t shirt tee"))
    positions = [c for c, _ in pairs]
    assert len(positions) == len(set(positions)), positions

    docs = _docs(["trooper t shirt tee"] * 20)
    terms, _ = discover_terms(docs, min_frequency=2, min_distinctiveness=0.0)
    for entry in terms:
        assert entry.distinctiveness <= 1.0, (entry.term, entry.distinctiveness)
        assert entry.near_garment <= entry.corpus_total, entry.term
