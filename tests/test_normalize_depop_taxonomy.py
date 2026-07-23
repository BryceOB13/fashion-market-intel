"""Hermetic tests for lossless, non-inferential Depop taxonomy mapping."""

from fmi.normalize.depop_taxonomy import normalize_depop_taxonomy


def test_missing_stated_department_remains_none_instead_of_title_guess():
    result = normalize_depop_taxonomy(
        None,
        "Womenswear",
        "Skirts",
        source_category_path=("Womenswear", "Skirts"),
    )

    assert result.department is None
    assert result.category == "Womenswear"


def test_taxonomy_source_category_strings_round_trip_in_source_order():
    path = ("Women’s", "Clothing", "Skirts & Kilts")
    result = normalize_depop_taxonomy(
        "Women",
        "Clothing",
        "Skirts & Kilts",
        source_category_path=path,
    )

    assert result.department == "womenswear"
    assert result.category == "Clothing"
    assert result.subcategory == "Skirts & Kilts"
    assert result.source_category_path == path


def test_unknown_explicit_department_is_preserved_only_in_source_path():
    result = normalize_depop_taxonomy("Unisex", "Accessories")

    assert result.department is None
    assert result.source_category_path == ("Unisex", "Accessories")
