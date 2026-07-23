"""Lossless normalization of Depop's source-native category tree.

Only an explicit Depop department value can become ``menswear`` or
``womenswear``. Category text is never used to guess a department.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass


_DEPARTMENTS = {
    "men": "menswear",
    "men's": "menswear",
    "mens": "menswear",
    "menswear": "menswear",
    "male": "menswear",
    "women": "womenswear",
    "women's": "womenswear",
    "womens": "womenswear",
    "womenswear": "womenswear",
    "female": "womenswear",
}


@dataclass(frozen=True)
class DepopTaxonomy:
    """Normalized fields beside the ordered, unmodified Depop path."""

    department: str | None
    category: str | None
    subcategory: str | None
    source_category_path: tuple[str, ...]


def _present(value: str | None) -> bool:
    return value is not None and bool(value.strip())


def normalize_depop_taxonomy(
    department: str | None,
    category: str | None = None,
    subcategory: str | None = None,
    *,
    source_category_path: Sequence[str] | None = None,
) -> DepopTaxonomy:
    """Normalize explicit source values without inferring missing taxonomy.

    ``category``, ``subcategory``, and every supplied path component are
    returned exactly as received. When no path is supplied, one is assembled
    in source order from the nonblank stated values. Unknown departments stay
    ``None`` while their source text remains present in the path.
    """
    if isinstance(source_category_path, (str, bytes)):
        raise TypeError("source_category_path must be a sequence of path components")

    if source_category_path is None:
        path = tuple(
            value
            for value in (department, category, subcategory)
            if value is not None and value.strip()
        )
    else:
        if any(not isinstance(value, str) for value in source_category_path):
            raise TypeError("source_category_path components must be strings")
        path = tuple(source_category_path)

    normalized_department = None
    if _present(department):
        normalized_department = _DEPARTMENTS.get(department.strip().casefold())

    return DepopTaxonomy(
        department=normalized_department,
        category=category if _present(category) else None,
        subcategory=subcategory if _present(subcategory) else None,
        source_category_path=path,
    )


__all__ = ["DepopTaxonomy", "normalize_depop_taxonomy"]
