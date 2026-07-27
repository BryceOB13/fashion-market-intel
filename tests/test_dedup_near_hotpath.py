"""The near-dup pair loops must not re-featurize rows per comparison.

Blocking bounds the PAIR count, but until 2026-08-05 the featureization
cost was still quadratic: every comparison re-ran title_tokens twice inside
cheap_reject and rebuilt token sets plus trigram frozensets again inside
score_pair, all inside O(k^2) loops over blocks capped at
block_overflow_size=200. The contract pinned here is two-sided:

- featureization is O(n) in the row count, proven by a call-count spy
  rather than a wall clock (a timer test flakes on a busy laptop; a call
  count cannot);
- precomputing features changes NO score. cheap_reject and score_pair
  answer identically whether features are passed or derived on the spot,
  across every branch the pair-time brand choice, id signals and price
  comparability can take.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from fmi.dedup import near
from fmi.dedup.near import (
    DEFAULT_NEAR_PARAMS,
    NearDupParams,
    cheap_reject,
    compute_row_features,
    find_near_duplicates,
    score_pair,
)


def _row(
    listing_id,
    title,
    *,
    brand="Nike",
    category="tops",
    size="m",
    price=100.0,
    currency="USD",
    source="Grailed",
    sku=None,
    product=None,
    observed="2026-07-01T00:00:00+00:00",
):
    return {
        "source": source,
        "listing_id": str(listing_id),
        "item_name": title,
        "brand": brand,
        "category": category,
        "size_normalized": size,
        "asking_price": price,
        "currency": currency,
        "sku_style_code": sku,
        "product_id": product,
        "first_observed_at": datetime.fromisoformat(observed),
    }


def _sweep(monkeypatch, rows, params=DEFAULT_NEAR_PARAMS):
    """Run find_near_duplicates over synthetic rows, no database involved.

    The candidate SQL and the duplicates DDL are exercised elsewhere; these
    tests are about the in-memory pair loops, so the fetch is stubbed.
    """
    monkeypatch.setattr(near, "ensure_duplicates_table", lambda conn: None)
    monkeypatch.setattr(near, "fetch_rows", lambda conn, sql, binds: list(rows))
    return find_near_duplicates(object(), params=params)


# --------------------------------------------------------------------------
# featureization is O(n), counted not timed
# --------------------------------------------------------------------------


def _counting(fn, counter):
    def wrapper(*args, **kwargs):
        counter["n"] += 1
        return fn(*args, **kwargs)

    return wrapper


def test_featureization_is_linear_in_rows_not_comparisons(monkeypatch):
    # 40 rows, one block (same brand/category/size), identical titles so no
    # pair is cheap-rejected: 780 comparisons, all of them scored.
    rows = [_row(i, "dunk low panda sneaker classic") for i in range(40)]
    feature_calls = {"n": 0}
    token_calls = {"n": 0}
    trigram_calls = {"n": 0}
    monkeypatch.setattr(near, "title_tokens", _counting(near.title_tokens, token_calls))
    monkeypatch.setattr(near, "trigrams", _counting(near.trigrams, trigram_calls))
    monkeypatch.setattr(
        near, "compute_row_features", _counting(near.compute_row_features, feature_calls)
    )

    result = _sweep(monkeypatch, rows)

    assert result.comparisons == 40 * 39 // 2  # the loop really was O(k^2)
    assert result.scored == result.comparisons
    # ... while featureization stayed exactly once per row.
    assert feature_calls["n"] == 40
    assert token_calls["n"] == 40
    assert trigram_calls["n"] == 40


def test_subdividing_an_oversized_block_does_not_refeaturize(monkeypatch):
    # _subblock_key used to call title_tokens per member; it must read the
    # precomputed features instead. Identical titles keep every member in
    # one sub-block so the pair count stays quadratic while featureization
    # stays linear.
    rows = [_row(i, "dunk low panda sneaker classic") for i in range(40)]
    params = NearDupParams(block_overflow_size=10)
    feature_calls = {"n": 0}
    token_calls = {"n": 0}
    monkeypatch.setattr(near, "title_tokens", _counting(near.title_tokens, token_calls))
    monkeypatch.setattr(
        near, "compute_row_features", _counting(near.compute_row_features, feature_calls)
    )

    result = _sweep(monkeypatch, rows, params)

    assert result.subdivided_blocks == 1
    assert result.comparisons == 40 * 39 // 2
    assert feature_calls["n"] == 40
    assert token_calls["n"] == 40


# --------------------------------------------------------------------------
# precomputed features change no score
# --------------------------------------------------------------------------

PARITY_CASES = {
    "plain_similar_pair": (
        _row(1, "Supreme Box Logo Hoodie Grey", brand="Supreme", price=300),
        _row(2, "Supreme box logo hoodie gray", brand="Supreme", price=310),
    ),
    "brand_only_on_right": (
        _row(1, "Acne Studios Musubi Bag", brand=None),
        _row(2, "Musubi leather bag mini", brand="Acne Studios"),
    ),
    "no_brands_at_all": (
        _row(1, "Handmade Selvedge Denim Jacket", brand=None),
        _row(2, "Selvedge denim jacket handmade", brand=None),
    ),
    "brand_containing_a_noise_token": (
        # "new" is a noise token AND a brand token; both drops must agree.
        _row(1, "New Balance 990v5 grey runner", brand="New Balance"),
        _row(2, "990v5 runner new balance grey", brand="New Balance"),
    ),
    "brand_case_variants": (
        _row(1, "NIKE Dunk Low Panda", brand="NIKE"),
        _row(2, "Nike dunk low panda", brand="Nike "),
    ),
    "sku_match_with_unrelated_titles": (
        _row(1, "grail fire rare", sku="AR4237-001"),
        _row(2, "completely different words", sku="ar4237 001"),
    ),
    "product_id_same_source": (
        _row(1, "one listing", product="12345"),
        _row(2, "another listing", product="12345"),
    ),
    "product_id_cross_source_is_no_signal": (
        _row(1, "one listing", product="12345", source="Grailed"),
        _row(2, "another listing", product="12345", source="Depop"),
    ),
    "missing_price_on_one_side": (
        _row(1, "Dunk Low Panda Sneaker", price=None),
        _row(2, "Dunk Low Panda Sneaker", price=90),
    ),
    "currency_mismatch": (
        _row(1, "Dunk Low Panda Sneaker", currency="USD"),
        _row(2, "Dunk Low Panda Sneaker", currency="EUR"),
    ),
    "unknown_currencies_same_source": (
        _row(1, "Dunk Low Panda Sneaker", currency=None),
        _row(2, "Dunk Low Panda Sneaker", currency=None),
    ),
    "unknown_currencies_cross_source": (
        _row(1, "Dunk Low Panda Sneaker", currency=None, source="Grailed"),
        _row(2, "Dunk Low Panda Sneaker", currency=None, source="Depop"),
    ),
    "empty_title": (
        _row(1, ""),
        _row(2, "Dunk Low Panda Sneaker"),
    ),
}


@pytest.mark.parametrize("case", sorted(PARITY_CASES))
@pytest.mark.parametrize(
    "params",
    [DEFAULT_NEAR_PARAMS, NearDupParams(drop_brand_tokens=False)],
    ids=["drop_brand", "keep_brand"],
)
def test_precomputed_features_change_no_score(case, params):
    left, right = PARITY_CASES[case]
    left_features = compute_row_features(left)
    right_features = compute_row_features(right)

    assert cheap_reject(left, right, params) == cheap_reject(
        left, right, params, left_features=left_features, right_features=right_features
    )
    direct = score_pair(left, right, params)
    via_features = score_pair(
        left, right, params, left_features=left_features, right_features=right_features
    )
    # PairScore is a frozen dataclass: equality covers score, every
    # component, the full evidence tuple and the strong signal.
    assert via_features == direct


def test_sweep_pairs_match_direct_scoring(monkeypatch):
    # Guards the wiring, not just the math: the features handed to the pair
    # loop must belong to the rows they ride with, or scores drift in ways
    # the parity test above cannot see.
    a = _row(1, "Supreme Box Logo Hoodie Grey", brand="Supreme", price=300)
    b = _row(2, "Supreme box logo hoodie gray", brand="Supreme", price=310)
    c = _row(3, "Completely Different Denim Jacket Selvedge", brand="Supreme", price=90)

    result = _sweep(monkeypatch, [a, b, c])

    assert result.comparisons == 3
    assert result.scored == 1  # c is cheap-rejected against both
    assert len(result.pairs) == 1
    pair = result.pairs[0]
    direct = score_pair(a, b)
    assert pair.score == direct.score
    assert pair.components == direct.components
    assert pair.evidence == direct.evidence
    assert pair.canonical_listing_id == "1"  # tie on observed_at -> lower id
    assert pair.duplicate_listing_id == "2"
    assert not pair.cross_source


def test_sweep_finds_cross_source_sku_match(monkeypatch):
    # An id-level signal must survive the precompute path end to end: the
    # titles share nothing, so only the folded SKU carried by the features
    # can produce this pair.
    a = _row(1, "grail fire rare", sku="AR4237-001", source="Grailed")
    b = _row(2, "totally unrelated words", sku="ar4237 001", source="Depop")

    result = _sweep(monkeypatch, [a, b])

    assert len(result.pairs) == 1
    pair = result.pairs[0]
    assert pair.cross_source
    assert pair.score == DEFAULT_NEAR_PARAMS.sku_match_confidence
    assert any("sku_style_code_equal" in item for item in pair.evidence)
