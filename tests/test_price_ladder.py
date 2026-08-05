"""Price-ladder tests: the rules that make a rung citable.

Each test plants synthetic rows and fails if the rule it protects is
removed:

- the category fold is an explicit per-source dict: unmapped labels and
  unknown sources are excluded, never guessed into a bucket;
- the noise filter refuses a retail below the current ask, and refuses
  what it cannot check (no ask on the latest declared snapshot);
- clustering is deterministic (same rows, any input order, same ladder)
  and rungs come out cheapest-first with consistent boundaries;
- place_style answers at the ladder's ends instead of failing or
  inventing a rung;
- place_collection is collection-agnostic: bare (name, price, category)
  tuples in, identical report out, no house-specific code anywhere;
- quality tiers travel AND are ranked: live_retail and seller_declared
  are read by default, the year-old archived_msrp tier is excluded until
  a caller names it, and rungs report both their tier mix and a median
  per tier so nothing blends without a label;
- the live-retail fold is token-based and still excludes rather than
  guesses ("Short Sleeve Shirt" is a top, "Footwear" is nothing);
- manufacturing is read only where a source states it, and coverage is
  reported rather than implied;
- distinctive language suppresses one brand's listing-template tokens
  and says so (method v2), instead of claiming boilerplate as market
  vocabulary.

No live database: pure functions get dict rows, the SQL-path tests run
on in-memory DuckDB seeded here, and the script's --collection flag is
exercised end to end against a seeded DuckDB file.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
from datetime import datetime, timezone

import pytest

from fmi.analytics.price_ladder import (
    CATEGORY_MACRO,
    DEFAULT_TIERS,
    MACRO_CATEGORIES,
    MIN_BRAND_ROWS,
    MIN_LADDER_ROWS,
    QUALITY_TIERS,
    SSENSE_CATEGORY_MACRO,
    blend_signature,
    build_ladder,
    fold_live_retail_type,
    fold_macro_category,
    is_admissible_reference,
    parse_composition,
    parse_made_in,
    place_collection,
    place_style,
    prepare_references,
    retail_references,
    rung_manufacturing,
    rung_references,
    tier_counts,
)
from fmi.db.connection import connect


# Sentinel: "ask equals the declared retail", so a helper caller can
# still pass ask=None to mean "no ask on the snapshot".
_ASK_AT_RETAIL = object()


def _row(
    price,
    brand="Refco",
    macro="tops",
    category="Tops",
    subcategory=None,
    ask=_ASK_AT_RETAIL,
    tier="seller_declared",
    source="Poshmark",
    item_name=None,
    description=None,
    materials=("cotton",),
    made_in=None,
):
    return {
        "brand": brand,
        "macro_category": macro,
        "category": category,
        "subcategory": subcategory,
        "retail_price": float(price),
        "asking_price": float(price) if ask is _ASK_AT_RETAIL else ask,
        "source": source,
        "quality_tier": tier,
        "item_name": item_name or f"{brand} item {price}",
        "description": description,
        "materials": list(materials) if materials else None,
        "made_in": made_in,
    }


def _three_rung_rows():
    """Three unmistakable price groups with deterministic jitter.

    Brands are planted per group so the cohort rule is observable:
    "BigCo" clears MIN_BRAND_ROWS in the cheap rung, "SmallCo" sits one
    row under the bar in the same rung.
    """
    rows = []
    for i in range(6):
        rows.append(_row(48 + i, brand="BigCo"))
    for i in range(4):
        rows.append(_row(55 + i, brand="SmallCo"))
    for i in range(10):
        rows.append(_row(145 + i, brand="MidCo"))
    for i in range(10):
        rows.append(_row(395 + i, brand="DearCo"))
    return rows


# ---------------------------------------------------------------- fold


def test_fold_maps_known_poshmark_categories():
    assert fold_macro_category("Poshmark", "Jackets & Coats") == "outerwear"
    assert fold_macro_category("Poshmark", "Sweaters") == "knits"
    assert fold_macro_category("Poshmark", "Jeans", "Skinny") == "bottoms"
    assert fold_macro_category("Poshmark", "Shorts", "Skorts") == "shorts"
    assert fold_macro_category("Poshmark", "Dresses", "Mini") == "dresses_skirts"
    assert fold_macro_category("Poshmark", "Skirts") == "dresses_skirts"
    assert fold_macro_category("Poshmark", "Accessories", "Belts") == "accessories"


def test_fold_maps_known_ssense_categories():
    # SSENSE labels are their own vocabulary (measured 2026-08-05), not
    # case-variants of Poshmark's.
    assert fold_macro_category("SSENSE", "T-SHIRTS") == "tops"
    assert fold_macro_category("SSENSE", "CARDIGANS") == "knits"
    assert fold_macro_category("SSENSE", "JEANS") == "bottoms"
    assert fold_macro_category("SSENSE", "SHORTS") == "shorts"
    assert fold_macro_category("SSENSE", "MID LENGTH SKIRTS") == "dresses_skirts"
    assert fold_macro_category("SSENSE", "TRENCH COATS") == "outerwear"
    # Fleece sweats price against tops; only knitwear reaches knits.
    assert fold_macro_category("SSENSE", "HOODIES & ZIPUPS") == "tops"


def test_fold_excludes_rather_than_guesses():
    # Unmapped categories: None, not a nearest-sounding bucket.
    assert fold_macro_category("Poshmark", "Bags") is None
    assert fold_macro_category("Poshmark", "Intimates & Sleepwear", "Bras") is None
    assert fold_macro_category("Poshmark", None) is None
    assert fold_macro_category("SSENSE", "BIKINIS") is None
    assert fold_macro_category("SSENSE", "JUMPSUITS") is None
    # Sources without a fold dict are excluded, never folded through
    # another source's labels.
    assert fold_macro_category("Etsy", "Tops") is None
    assert fold_macro_category(None, "Tops") is None
    # Poshmark labels do not leak into the SSENSE fold or vice versa.
    assert fold_macro_category("SSENSE", "Tops") is None
    assert fold_macro_category("Poshmark", "T-SHIRTS") is None
    # Subcategory disqualification: a jumpsuit is not a bottoms reference
    # even though its category maps.
    assert fold_macro_category("Poshmark", "Pants & Jumpsuits", "Trousers") == "bottoms"
    assert (
        fold_macro_category("Poshmark", "Pants & Jumpsuits", "Jumpsuits & Rompers")
        is None
    )


def test_fold_targets_are_the_declared_buckets():
    assert set(CATEGORY_MACRO.values()) <= set(MACRO_CATEGORIES)
    assert set(SSENSE_CATEGORY_MACRO.values()) <= set(MACRO_CATEGORIES)


def test_live_retail_fold_reads_free_text_product_types():
    # Real product_type values, measured 2026-08-05 across six Shopify
    # storefronts (1,499 products, 94 distinct labels).
    assert fold_live_retail_type("Wovens") == "tops"
    assert fold_live_retail_type("Jersey") == "tops"
    assert fold_live_retail_type("KNITS") == "knits"
    assert fold_live_retail_type("Women's Sweaters") == "knits"
    assert fold_live_retail_type("BOTTOMS") == "bottoms"
    assert fold_live_retail_type("Carpenter Jeans") == "bottoms"
    assert fold_live_retail_type("Sweats") == "bottoms"
    assert fold_live_retail_type("Shorts") == "shorts"
    assert fold_live_retail_type("Coats & Jackets") == "outerwear"
    assert fold_live_retail_type("Overshirts") == "outerwear"
    assert fold_live_retail_type("Cap") == "accessories"
    # The trap this fold exists to avoid: 92 of the 1,499 products carry
    # a "short sleeve" type, and none of them is a pair of shorts.
    assert fold_live_retail_type("Short Sleeve Shirts") == "tops"
    assert fold_live_retail_type("Short") == "shorts"
    # Two vocabularies in one label: the more specific bucket wins.
    assert fold_live_retail_type("Knit Polo") == "knits"


def test_live_retail_fold_excludes_rather_than_guesses():
    assert fold_live_retail_type("Footwear") is None
    assert fold_live_retail_type("Swimwear") is None
    assert fold_live_retail_type("Book") is None
    # A suit spans two buckets and belongs to neither.
    assert fold_live_retail_type("Suiting") is None
    # Labels Shopify actually ships that say nothing: no bucket, and no
    # name to fall back to either.
    assert fold_live_retail_type("") is None
    assert fold_live_retail_type("some") is None
    # The item name is the stated second pass when the type is empty.
    assert fold_live_retail_type("", "Hays Waffle Overshirt") == "outerwear"
    # And exclusions read the name too, so a bag typed "Accessories"
    # never lands in the belt's cohort.
    assert fold_live_retail_type("Accessories") == "accessories"
    assert fold_live_retail_type("Accessories", "Leather Tote Bag") is None


# -------------------------------------------------------- noise filter


def test_admission_requires_retail_at_or_above_ask():
    assert is_admissible_reference(200.0, 80.0)
    assert is_admissible_reference(100.0, 100.0)
    # Declared retail below the current ask is self-refuting noise.
    assert not is_admissible_reference(60.0, 90.0)
    # What cannot be checked is not admitted.
    assert not is_admissible_reference(200.0, None)
    assert not is_admissible_reference(None, 50.0)
    assert not is_admissible_reference(0.0, 0.0)
    assert not is_admissible_reference(-5.0, -10.0)


def test_prepare_references_counts_every_exclusion():
    raw = [
        _row(200, category="Tops", ask=80.0),          # admitted
        _row(60, category="Tops", ask=90.0),           # noise: retail < ask
        _row(200, category="Tops", ask=None),          # noise: unverifiable
        _row(200, category="Bags", ask=100.0),         # unmapped category
        _row(200, category="Tops", ask=80.0,           # unknown source
             source="Etsy"),
        _row(                                          # subcategory excluded
            200,
            category="Pants & Jumpsuits",
            subcategory="Jumpsuits & Rompers",
            ask=100.0,
        ),
    ]
    rows, excluded = prepare_references(raw)
    assert len(rows) == 1
    assert rows[0]["macro_category"] == "tops"
    assert rows[0]["quality_tier"] == "seller_declared"
    assert excluded == {
        "noise_filtered": 2,
        "unknown_source": 1,
        "subcategory_excluded": 1,
        "unmapped_category": 1,
    }


def test_prepare_references_keeps_the_archive_tier_label():
    raw = [
        _row(
            515,
            brand="Dion Lee",
            category="T-SHIRTS",
            source="SSENSE",
            tier="archived_msrp",
            ask=206.0,  # markdown ask below the regular price: admissible
        )
    ]
    rows, excluded = prepare_references(raw)
    assert len(rows) == 1
    assert rows[0]["macro_category"] == "tops"
    # 'archived_msrp', never 'verified_msrp': the row is a retailer price
    # read off a year-old archive capture, and the tier name has to keep
    # saying so wherever the row travels.
    assert rows[0]["quality_tier"] == "archived_msrp"
    assert tier_counts(rows) == {"archived_msrp": 1}


def test_prepare_references_folds_live_retail_and_keeps_manufacturing():
    raw = [
        _row(
            125,
            brand="Wax London",
            category="Short Sleeve Shirts",  # not shorts
            source="LiveRetail",
            tier="live_retail",
            ask=125.0,
            materials=None,
            made_in="Portugal",
            description=(
                "<p>Waffle overshirt. 82% Cotton 17% Polyamide "
                "1% Elastane</p>"
            ),
        ),
        _row(  # excluded by the live token vocabulary: footwear
            180,
            brand="Wax London",
            category="Footwear",
            source="LiveRetail",
            tier="live_retail",
            ask=180.0,
        ),
    ]
    rows, excluded = prepare_references(raw)
    assert len(rows) == 1
    assert rows[0]["macro_category"] == "tops"
    assert rows[0]["quality_tier"] == "live_retail"
    assert rows[0]["made_in"] == "Portugal"
    assert excluded["unmapped_category"] == 1


def test_prepare_references_rejects_unknown_macro_filter():
    with pytest.raises(ValueError):
        prepare_references([], macro_category="bags")


# ----------------------------------------------------------- ladder


def test_ladder_is_deterministic_under_input_order():
    rows = _three_rung_rows()
    forward = build_ladder(rows, k=3)
    backward = build_ladder(list(reversed(rows)), k=3)
    interleaved = build_ladder(rows[1::2] + rows[0::2], k=3)
    assert forward == backward == interleaved
    # And repeatable: the elbow path is deterministic too.
    assert build_ladder(rows) == build_ladder(rows)


def test_ladder_rungs_are_monotonic_with_consistent_boundaries():
    ladder = build_ladder(_three_rung_rows(), k=3)
    rungs = ladder["tops"]
    assert len(rungs) == 3
    medians = [r["median"] for r in rungs]
    assert medians == sorted(medians)
    assert all(a < b for a, b in zip(medians, medians[1:]))
    for rung in rungs:
        assert rung["band_low"] <= rung["median"] <= rung["band_high"]
        assert rung["price_min"] <= rung["band_low"]
        assert rung["band_high"] <= rung["price_max"]
    # Adjacent rungs share exactly one boundary; the ends stay open.
    assert rungs[0]["lower_bound"] is None
    assert rungs[-1]["upper_bound"] is None
    for lower, upper in zip(rungs, rungs[1:]):
        assert lower["upper_bound"] == upper["lower_bound"]
        assert lower["price_max"] < lower["upper_bound"] < upper["price_min"]


def test_ladder_brand_cohort_enforces_min_rows():
    rungs = build_ladder(_three_rung_rows(), k=3)["tops"]
    cheap_brands = {b["brand"] for b in rungs[0]["brands"]}
    assert "BigCo" in cheap_brands            # 6 rows >= MIN_BRAND_ROWS
    assert "SmallCo" not in cheap_brands      # 4 rows, under the bar
    assert MIN_BRAND_ROWS == 5
    assert rungs[0]["quality_tiers"] == {"seller_declared": 10}


def test_ladder_rungs_report_their_tier_mix_and_per_tier_medians():
    rows = _three_rung_rows()
    rows += [
        _row(
            190 + i,
            brand="LiveCo",
            category="Jersey",
            source="LiveRetail",
            tier="live_retail",
        )
        for i in range(3)
    ]
    rungs = build_ladder(rows, k=3)["tops"]
    # The middle rung blends tiers, and says so instead of hiding it.
    assert rungs[1]["quality_tiers"] == {
        "seller_declared": 10,
        "live_retail": 3,
    }
    # And a blended rung publishes what it blended: one median per tier
    # beside the blended one, so a reader can see the tiers disagree.
    medians = rungs[1]["tier_medians"]
    assert set(medians) == {"seller_declared", "live_retail"}
    assert medians["seller_declared"] == pytest.approx(149.5)
    assert medians["live_retail"] == pytest.approx(191.0)
    # Pure rungs still report, with one entry.
    assert set(rungs[0]["tier_medians"]) == {"seller_declared"}


def test_ladder_refuses_k_beyond_distinct_prices():
    rows = [_row(100), _row(100), _row(200)]
    with pytest.raises(ValueError):
        build_ladder(rows, k=3)
    with pytest.raises(ValueError):
        build_ladder(rows, k=0)


def test_ladder_refuses_nonpositive_prices_loudly():
    bad = _row(100)
    bad["retail_price"] = 0.0
    with pytest.raises(ValueError):
        build_ladder([bad])


# ------------------------------------------------------- place_style


def test_place_style_middle_rung():
    ladder = build_ladder(_three_rung_rows(), k=3)
    placed = place_style(ladder, 150.0, "tops")
    assert placed["rung_index"] == 1
    assert placed["band_position"] == "in_band"
    assert placed["below"]["index"] == 0
    assert placed["above"]["index"] == 2
    assert placed["headroom_to_next"] == pytest.approx(
        placed["above"]["median"] - 150.0
    )
    assert placed["gap_to_prior"] == pytest.approx(
        150.0 - placed["below"]["median"]
    )
    assert placed["cohort"] == ladder["tops"][1]["brands"]


def test_place_style_below_the_lowest_rung():
    ladder = build_ladder(_three_rung_rows(), k=3)
    placed = place_style(ladder, 10.0, "tops")
    assert placed["rung_index"] == 0
    assert placed["below"] is None
    assert placed["gap_to_prior"] is None
    assert placed["band_position"] == "below_band"
    assert placed["headroom_to_next"] is not None


def test_place_style_above_the_highest_rung():
    ladder = build_ladder(_three_rung_rows(), k=3)
    placed = place_style(ladder, 5000.0, "tops")
    assert placed["rung_index"] == 2
    assert placed["above"] is None
    assert placed["headroom_to_next"] is None
    assert placed["band_position"] == "above_band"


def test_place_style_refuses_missing_category_and_bad_price():
    ladder = build_ladder(_three_rung_rows(), k=3)
    with pytest.raises(ValueError):
        place_style(ladder, 150.0, "outerwear")
    with pytest.raises(ValueError):
        place_style(ladder, 0.0, "tops")


# -------------------------------------------------- place_collection


def test_place_collection_is_collection_agnostic():
    # The product promise: any user's (name, price, category) tuple gets
    # the identical placement any named style gets -- the name is a label,
    # never an input to the math.
    rows = _three_rung_rows()
    named = place_collection(
        rows, [("ST-01  Example Shirt", 150.0, "tops")],
        min_ladder_rows=1, k=3,
    )
    theirs = place_collection(
        rows, [("Anyone's Widget", 150.0, "tops")],
        min_ladder_rows=1, k=3,
    )
    assert named["ladder"] == theirs["ladder"]
    assert named["tier_counts"] == theirs["tier_counts"] == {"seller_declared": 30}
    a, b = named["placements"][0], theirs["placements"][0]
    assert a["name"] == "ST-01  Example Shirt"
    assert b["name"] == "Anyone's Widget"
    assert a["placement"] == b["placement"]
    assert a["placement"]["rung"]["name"] == "R2"


def test_place_collection_unpriced_gets_a_menu_not_a_price():
    rows = _three_rung_rows()
    report = place_collection(
        rows, [("TBD Top", None, "tops")], min_ladder_rows=1, k=3
    )
    entry = report["placements"][0]
    assert entry["placement"] is None
    assert "refusing to invent" in entry["reason"]
    assert entry["rung_menu"] == report["ladder"]["tops"]


def test_place_collection_states_sparsity_instead_of_raising():
    rows = _three_rung_rows()
    report = place_collection(
        rows,
        [("Belt", 100.0, "accessories"), ("Top", 150.0, "tops")],
        min_ladder_rows=5, k=3,
    )
    belt, top = report["placements"]
    assert belt["placement"] is None
    assert "no reference rows" in belt["reason"]
    assert top["placement"]["rung"]["name"] == "R2"
    # A category with rows but under the bar is stated in not_built and
    # in the style's reason.
    below_bar = place_collection(rows, [("Top", 150.0, "tops")],
                                 min_ladder_rows=1000)
    assert "tops" in below_bar["not_built"]
    assert "no ladder built" in below_bar["placements"][0]["reason"]
    assert below_bar["placements"][0]["placement"] is None
    # The default bar is the module's stated statistics bar.
    assert MIN_LADDER_ROWS == 200


def test_place_collection_refuses_malformed_styles():
    rows = _three_rung_rows()
    with pytest.raises(ValueError):
        place_collection(rows, [("", 100.0, "tops")])
    with pytest.raises(ValueError):
        place_collection(rows, [("X", 100.0, "bags")])
    with pytest.raises(ValueError):
        place_collection(rows, [("X", 0.0, "tops")])
    with pytest.raises(ValueError):
        place_collection(rows, [("X", 100.0)])
    with pytest.raises(ValueError):
        place_collection(rows, [], min_ladder_rows=0)


# ------------------------------------------------- rung_references


def test_rung_references_takes_rows_not_a_connection():
    # The caller fetches the corpus once; rung_references must not need
    # a database at all.
    rows = _three_rung_rows()
    ladder = build_ladder(rows, k=3)
    refs = rung_references(rows, ladder["tops"][1], limit=5)
    assert refs["n_in_band"] > 0
    assert refs["method"] == (
        "distinctive marketing language, house method v2 "
        "(brand-template suppression)"
    )


def test_rung_references_refuses_foreign_category_rows():
    rows = _three_rung_rows()
    ladder = build_ladder(rows, k=3)
    mixed = rows + [_row(150, macro="knits", category="Sweaters")]
    with pytest.raises(ValueError):
        rung_references(mixed, ladder["tops"][1])


def test_rung_references_suppresses_one_brands_template_tokens():
    # Genuine rung language ("atelier", "silk") is spread across two
    # brands at half their docs each; "packaging" is TemplateCo's
    # boilerplate, present in every one of its listings, and would clear
    # the 3-doc bar without suppression.
    rows = []
    for i in range(12):
        rows.append(
            _row(50 + i, brand="BigCo",
                 description="everyday cotton staple")
        )
    dear_descriptions_a = ["atelier silk gown", "handloomed gown velvet"]
    dear_descriptions_b = ["atelier silk drape", "bias drape velvet"]
    for i in range(6):
        rows.append(
            _row(400 + i, brand="DearA",
                 description=dear_descriptions_a[i % 2])
        )
        rows.append(
            _row(406 + i, brand="DearB",
                 description=dear_descriptions_b[i % 2])
        )
        rows.append(
            _row(412 + i, brand="TemplateCo",
                 description=f"packaging ships fast lot {i}")
        )
    ladder = build_ladder(rows, k=2)
    dear_rung = ladder["tops"][1]
    refs = rung_references(rows, dear_rung, limit=10)
    terms = {t["term"] for t in refs["distinctive_terms"]}
    assert {"atelier", "silk"} <= terms
    assert "packaging" not in terms
    assert "packaging" in refs["template_suppressed"]
    assert "everyday" not in terms


# ---------------------------------------------- manufacturing reads


def test_composition_parses_both_stated_shapes():
    # SSENSE ships the whole composition as one materials[] string.
    ssense = _row(
        500, materials=("48% cotton, 48% acrylic, 3% nylon, 1% elastane.",)
    )
    assert parse_composition(ssense) == [
        ("acrylic", 48.0), ("cotton", 48.0), ("nylon", 3.0),
        ("elastane", 1.0),
    ]
    # Shopify runs the spec into marketing prose inside body_html, with
    # the last fiber butting straight against the next sentence.
    live = _row(
        155,
        materials=None,
        description=(
            "<p>Structured waffle knit.</p><ul><li>82% Cotton 17% "
            "Polyamide 1% Elastane</li></ul><p>Made in Portugal</p>"
        ),
    )
    composition = parse_composition(live)
    assert composition == [
        ("cotton", 82.0), ("nylon", 17.0), ("elastane", 1.0)
    ]
    # polyamide IS nylon: one blend, not two.
    assert blend_signature(composition) == (
        "82% cotton / 17% nylon / 1% elastane"
    )
    # A modifier keeps its fiber whole; a following sentence does not.
    assert parse_composition(
        _row(90, materials=None, description="100% Organic Cotton Made in USA")
    ) == [("organic cotton", 100.0)]
    # Nothing stated is nothing claimed.
    assert parse_composition(_row(90, materials=None, description="A shirt")) == []


def test_composition_refuses_percent_terms_that_are_not_fibers():
    # A percent sign does not make the next word a fiber. All three of
    # these are real corpus copy (measured 2026-08-05): discount text,
    # authentication boilerplate, and a certification acronym.
    for junk in ("Take 10% off", "100% authentic", "100% RWS certified"):
        assert parse_composition(_row(90, materials=None, description=junk)) == []
    # And a real fiber sitting next to junk still reads.
    assert parse_composition(
        _row(90, materials=None, description="100% cotton, 10% off today")
    ) == [("cotton", 100.0)]
    # French copy names the same fiber: one fiber, not two.
    assert parse_composition(
        _row(90, materials=None, description="100% cuir")
    ) == [("leather", 100.0)]


def test_made_in_resolves_to_a_known_place_or_to_nothing():
    # The next sentence bleeds into the capture; the place is the
    # longest known prefix, not the whole capture.
    assert parse_made_in(
        _row(100, materials=None,
             description="Made in Portugal SIZE BODY LENGTH")
    ) == ("Portugal", "description")
    assert parse_made_in(
        _row(100, materials=None, description="Made in Italy Archive Design")
    ) == ("Italy", "description")
    # Two-word places survive the prefix walk.
    assert parse_made_in(
        _row(100, materials=None, description="Made in New Zealand")
    ) == ("New Zealand", "description")
    # One place, one name.
    assert parse_made_in(
        _row(100, materials=None, description="Made in America")
    ) == ("USA", "description")
    # An unrecognised capture is not a country.
    assert parse_made_in(
        _row(100, materials=None, description="Made in Collaboration With Us")
    ) == (None, None)


def test_made_in_reads_the_field_first_and_never_invents():
    assert parse_made_in(_row(100, made_in="Portugal")) == ("Portugal", "field")
    assert parse_made_in(
        _row(100, materials=None, description="<p>Made in Portugal</p>")
    ) == ("Portugal", "description")
    # An initial capital is what separates a country from a boast.
    assert parse_made_in(
        _row(100, materials=None, description="made in limited quantities")
    ) == (None, None)
    assert parse_made_in(_row(100, materials=None, description=None)) == (
        None, None
    )


def test_rung_manufacturing_states_coverage_per_tier():
    # A rung whose in-band rows are mostly seller_declared has almost no
    # manufacturing read, and must say so rather than describe the two
    # live rows as if they were the rung.
    rows = [
        _row(200 + i, brand="DeclaredCo", materials=None,
             description="great condition")
        for i in range(10)
    ]
    rows += [
        _row(
            205 + i,
            brand="LiveCo",
            source="LiveRetail",
            tier="live_retail",
            materials=None,
            made_in="Portugal",
            description="<p>82% Cotton 18% Nylon</p>",
        )
        for i in range(2)
    ]
    # One rung over one tight price group: the point is the tier split
    # inside a rung, not the clustering.
    ladder = build_ladder(rows, k=1)
    rung = ladder["tops"][0]
    report = rung_manufacturing(rows, rung)
    coverage = report["composition_coverage"]
    assert coverage["rows_with_composition"] == 2
    assert coverage["rows_in_band"] == report["n_in_band"]
    assert coverage["by_tier"] == {"live_retail": 2}
    assert report["top_blends"][0] == {
        "blend": "82% cotton / 18% nylon", "n": 2
    }
    assert report["dominant_fibers"][0] == {"fiber": "cotton", "n": 2}
    assert report["made_in"]["distribution"] == [
        {"country": "Portugal", "n": 2}
    ]
    assert report["made_in"]["read_from"] == {"field": 2}
    assert report["made_in"]["by_tier"] == {"live_retail": 2}


def test_rung_manufacturing_refuses_foreign_category_rows():
    rows = _three_rung_rows()
    ladder = build_ladder(rows, k=3)
    mixed = rows + [_row(150, macro="knits", category="Sweaters")]
    with pytest.raises(ValueError):
        rung_manufacturing(mixed, ladder["tops"][1])


def test_marketing_language_ignores_body_html_markup():
    # body_html arrives on live rows. 'strong' here appears ONLY in the
    # dear rung and in exactly half of each brand's docs, so neither the
    # category contrast nor the brand-template filter would remove it:
    # only markup stripping does. Genuine language ('atelier', 'silk')
    # rides the same half of the docs and must survive.
    rows = [
        _row(50 + i, brand="BigCo", description="everyday staple")
        for i in range(12)
    ]
    for i in range(6):
        rows.append(
            _row(
                400 + i, brand="DearA", source="LiveRetail",
                tier="live_retail",
                description=(
                    "<strong>Atelier silk</strong> gown" if i % 2
                    else "handloom velvet"
                ),
            )
        )
        rows.append(
            _row(
                406 + i, brand="DearB", source="LiveRetail",
                tier="live_retail",
                description=(
                    "<strong>Atelier silk</strong> drape" if i % 2
                    else "bias velvet"
                ),
            )
        )
    ladder = build_ladder(rows, k=2)
    refs = rung_references(rows, ladder["tops"][1], limit=10)
    terms = {t["term"] for t in refs["distinctive_terms"]}
    assert {"atelier", "silk"} <= terms
    assert "strong" not in terms
    assert "strong" not in refs["template_suppressed"]


# ------------------------------------------------ SQL path (DuckDB)


def _create_tables(connection):
    # country_code is in the real schema and the live_retail branch reads
    # it as the garment's country of manufacture, so the fixture must
    # carry it or that branch fails on a column that exists in Neon.
    connection.execute(
        """
        CREATE TABLE resale_listings (
            source VARCHAR, listing_id VARCHAR, brand VARCHAR,
            category VARCHAR, subcategory VARCHAR, item_name VARCHAR,
            description VARCHAR, materials VARCHAR[],
            country_code VARCHAR,
            PRIMARY KEY (source, listing_id)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE listing_snapshots (
            source VARCHAR, listing_id VARCHAR, observed_at TIMESTAMPTZ,
            status VARCHAR, asking_price DECIMAL(18,2),
            original_price DECIMAL(18,2),
            PRIMARY KEY (source, listing_id, observed_at)
        )
        """
    )


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    connection = connect(tmp_path / "price_ladder.duckdb")
    _create_tables(connection)
    yield connection
    connection.close()


def _seed(
    conn,
    listing_id,
    snapshots,
    category="Tops",
    brand="Refco",
    source="Poshmark",
    description="soft cotton",
    country_code=None,
    materials=None,
):
    conn.execute(
        "INSERT INTO resale_listings (source, listing_id, brand, category, "
        "subcategory, item_name, description, materials, country_code) "
        "VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?)",
        [
            source, listing_id, brand, category, f"item {listing_id}",
            description, materials or ["cotton"], country_code,
        ],
    )
    for observed_at, ask, original in snapshots:
        conn.execute(
            "INSERT INTO listing_snapshots (source, listing_id, observed_at, "
            "status, asking_price, original_price) VALUES "
            "(?, ?, ?, 'active', ?, ?)",
            [source, listing_id, observed_at, ask, original],
        )


def test_retail_references_reads_the_latest_declared_snapshot_only(conn):
    t1 = datetime(2026, 7, 1, tzinfo=timezone.utc)
    t2 = datetime(2026, 8, 1, tzinfo=timezone.utc)
    # Latest declared snapshot turns the declaration into noise:
    # excluded, even though an older snapshot would have been admissible.
    _seed(conn, "flipped", [(t1, 100.0, 200.0), (t2, 150.0, 100.0)])
    # Latest declared snapshot admissible: admitted at its declaration.
    _seed(conn, "steady", [(t1, 90.0, 120.0), (t2, 80.0, 180.0)])
    # Other sources are not references.
    _seed(conn, "g1", [(t2, 50.0, 500.0)], source="grailed", brand="X")

    rows = retail_references(conn)
    assert len(rows) == 1
    row = rows[0]
    assert row["retail_price"] == 180.0
    assert row["macro_category"] == "tops"
    assert row["quality_tier"] == "seller_declared"
    assert row["source"] == "Poshmark"
    assert list(row["materials"]) == ["cotton"]


def _seed_all_three_tiers(conn, t):
    """One admissible row per quality tier, in one corpus."""
    # SSENSE markdown: the adapter stores the regular price in
    # original_price and the markdown in asking_price, so the MSRP is the
    # regular price -- never the markdown ask.
    _seed(
        conn, "s-markdown", [(t, 206.0, 515.0)],
        source="SSENSE", brand="Dion Lee", category="T-SHIRTS",
    )
    # SSENSE full price: asking_price IS the MSRP; original_price NULL.
    _seed(
        conn, "s-full", [(t, 900.0, None)],
        source="SSENSE", brand="Bottega Veneta", category="JEANS",
    )
    # Unmapped SSENSE category: excluded, never guessed.
    _seed(
        conn, "s-swim", [(t, 300.0, None)],
        source="SSENSE", brand="Hunza G", category="BIKINIS",
    )
    _seed(conn, "p1", [(t, 80.0, 180.0)])  # Poshmark, seller_declared
    # LiveRetail full price: Shopify ships compare_at_price as 0.00 on a
    # full-price variant, so the collector stores 0 and the branch must
    # read the shelf price rather than a zero "original".
    _seed(
        conn, "live-full", [(t, 155.0, 0.0)],
        source="LiveRetail", brand="Corridor NYC", category="Wovens",
        country_code="Portugal", materials=[],
        description="<p>82% Cotton 17% Polyamide 1% Elastane</p>",
    )
    # LiveRetail markdown: compare_at_price carries the full retail.
    _seed(
        conn, "live-markdown", [(t, 90.0, 130.0)],
        source="LiveRetail", brand="Percival", category="Short Sleeve Shirt",
        country_code="Portugal",
    )


def test_retail_references_excludes_the_archive_tier_by_default(conn):
    t = datetime(2026, 8, 1, tzinfo=timezone.utc)
    _seed_all_three_tiers(conn, t)

    rows = retail_references(conn)
    # The default selection is live + declared. The SSENSE rows are in
    # the corpus and are NOT read: a median 378-day-old price does not
    # get to answer "who is standing here today" without being asked for.
    assert tier_counts(rows) == {"live_retail": 2, "seller_declared": 1}
    assert all(r["source"] != "SSENSE" for r in rows)


def test_retail_references_includes_the_archive_tier_only_when_named(conn):
    t = datetime(2026, 8, 1, tzinfo=timezone.utc)
    _seed_all_three_tiers(conn, t)

    rows = retail_references(
        conn, tiers=("seller_declared", "archived_msrp")
    )
    assert tier_counts(rows) == {"seller_declared": 1, "archived_msrp": 2}
    by_id = {r["item_name"]: r for r in rows}
    markdown = by_id["item s-markdown"]
    assert markdown["retail_price"] == 515.0
    assert markdown["quality_tier"] == "archived_msrp"
    assert markdown["macro_category"] == "tops"
    full = by_id["item s-full"]
    assert full["retail_price"] == 900.0
    assert full["macro_category"] == "bottoms"
    assert "item s-swim" not in by_id
    # An archive row must never carry a country of origin: SSENSE rows
    # have no country_code (0 of 556, measured 2026-08-05) and a resale
    # row's country_code is the SELLER's location, not the garment's.
    assert all(r["made_in"] is None for r in rows)


def test_retail_references_live_tier_carries_price_and_manufacturing(conn):
    t = datetime(2026, 8, 1, tzinfo=timezone.utc)
    _seed_all_three_tiers(conn, t)

    rows = retail_references(conn, tiers=("live_retail",))
    by_id = {r["item_name"]: r for r in rows}
    full = by_id["item live-full"]
    # compare_at_price 0.00 is not a retail price of zero.
    assert full["retail_price"] == 155.0
    assert full["macro_category"] == "tops"
    assert full["made_in"] == "Portugal"
    markdown = by_id["item live-markdown"]
    # Marked down to $90 from $130: the LADDER rung is the full retail.
    assert markdown["retail_price"] == 130.0
    # "Short Sleeve Shirt" is a top, not a pair of shorts.
    assert markdown["macro_category"] == "tops"


def test_retail_references_refuses_an_unknown_or_empty_tier(conn):
    with pytest.raises(ValueError):
        retail_references(conn, tiers=("verified_msrp",))
    with pytest.raises(ValueError):
        retail_references(conn, tiers=())
    assert DEFAULT_TIERS == ("live_retail", "seller_declared")
    assert QUALITY_TIERS["archived_msrp"]["default"] is False


def test_rung_references_sql_path_examples_and_v2_terms(conn):
    t = datetime(2026, 8, 1, tzinfo=timezone.utc)
    for i in range(12):
        _seed(
            conn, f"cheap_{i}", [(t, 20.0, 50.0 + i)], brand="BigCo",
            description="everyday basic layer staple",
        )
    # "atelier silk" sits at exactly half of DearCo's docs (not a
    # template); "packaging" is in all of them (a template signature).
    for i in range(12):
        _seed(
            conn, f"dear_{i}", [(t, 200.0, 400.0 + i)], brand="DearCo",
            description=(
                "atelier silk couture runway packaging"
                if i % 2 == 0
                else "quiet evening tailoring packaging"
            ),
        )
    rows = retail_references(conn, "tops")
    ladder = build_ladder(rows, k=2)
    dear_rung = ladder["tops"][1]
    refs = rung_references(rows, dear_rung, limit=8)
    assert refs["method"] == (
        "distinctive marketing language, house method v2 "
        "(brand-template suppression)"
    )
    assert len(refs["examples"]) == 8
    assert all(
        dear_rung["band_low"] <= ex["retail_price"] <= dear_rung["band_high"]
        for ex in refs["examples"]
    )
    assert all(ex["quality_tier"] == "seller_declared" for ex in refs["examples"])
    terms = {t["term"] for t in refs["distinctive_terms"]}
    assert {"atelier", "silk"} <= terms
    assert "everyday" not in terms
    assert "packaging" not in terms
    assert "packaging" in refs["template_suppressed"]


# ------------------------------------- script --collection (end to end)


def test_script_collection_flag_end_to_end(tmp_path, monkeypatch):
    """A new user's JSON collection gets the full report from the CLI.

    Seeds a DuckDB corpus, writes a bare {name, price, category} list,
    and runs the script exactly as a new user would -- no house-specific imports on
    this path, no DATABASE_URL.
    """
    monkeypatch.delenv("DATABASE_URL", raising=False)
    repo = pathlib.Path(__file__).resolve().parents[1]
    db_path = tmp_path / "corpus.duckdb"
    connection = connect(db_path)
    _create_tables(connection)
    t = datetime(2026, 8, 1, tzinfo=timezone.utc)
    connection.executemany(
        "INSERT INTO resale_listings (source, listing_id, brand, category, "
        "subcategory, item_name, description, materials) VALUES "
        "('Poshmark', ?, ?, 'Tops', NULL, ?, 'soft cotton staple', ['cotton'])",
        [
            [f"p{i}", "BigCo" if i % 3 else "Refco", f"item {i}"]
            for i in range(210)
        ],
    )
    connection.executemany(
        "INSERT INTO listing_snapshots (source, listing_id, observed_at, "
        "status, asking_price, original_price) VALUES "
        "('Poshmark', ?, ?, 'active', ?, ?)",
        [
            [f"p{i}", t, 30.0 + (i % 20), 80.0 + (i % 90)]
            for i in range(210)
        ],
    )
    connection.close()

    collection = tmp_path / "my_line.json"
    collection.write_text(
        json.dumps(
            [
                {"name": "Widget Tee", "price": 95, "category": "tops"},
                {"name": "Unpriced Coat", "price": None,
                 "category": "outerwear"},
            ]
        )
    )
    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    result = subprocess.run(
        [
            sys.executable, "scripts/price_ladder.py",
            "--db", str(db_path), "--collection", str(collection),
        ],
        cwd=repo, env=env, capture_output=True, text=True, timeout=300,
    )
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "MY_LINE RETAIL PRICE LADDER" in out
    assert "QUALITY TIERS: seller_declared=210" in out
    assert "Widget Tee" in out
    assert "$95 -> R" in out
    assert "Unpriced Coat" in out
    assert "refusing to invent one" in out
    # An explicit local file must never be silently overridden by a
    # configured cloud DSN.
    clash = subprocess.run(
        [
            sys.executable, "scripts/price_ladder.py",
            "--db", str(db_path), "--collection", str(collection),
        ],
        cwd=repo, env={**env, "DATABASE_URL": "postgres://nope"},
        capture_output=True, text=True, timeout=300,
    )
    assert clash.returncode != 0
    assert "DATABASE_URL" in clash.stderr
