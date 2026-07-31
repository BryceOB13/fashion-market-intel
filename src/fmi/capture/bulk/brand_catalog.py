"""Poshmark brand hub catalog: the seed frontier for bulk harvesting.

One brand hub request returns 48 fully detailed listings, so coverage is a
question of WHICH hubs to visit. This module holds that frontier.

The list is a SEED, not a universe
----------------------------------
The Controlled Values sheet requires ontology neutrality, so this catalog
is deliberately spread across luxury houses, contemporary labels,
streetwear, performance wear, denim, mass market, outdoor and workwear,
footwear and accessories, with no segment or designer weighted above any
other. The segment grouping below is documentation only: it carries no
ranking, no priority and no aesthetic preference, and nothing downstream
reads it as a signal.

The intended growth path is observation, not editing by taste. Every
harvested row records the platform's own authoritative brand slug in
raw_json.brand_slug (from the payload's brand_obj), so
slugs_from_observed() extends the frontier from what was actually seen on
the platform. Treat the constants here as the cold-start set that gets the
first crawl moving, and let the observed slugs take over.

Slug rules, verified live 2026-07-26 against the brand links poshmark.com
renders on its own hub pages:

    Nike                    -> /brand/Nike
    Michael Kors            -> /brand/Michael_Kors
    Louis Vuitton           -> /brand/Louis_Vuitton
    lululemon athletica     -> /brand/lululemon_athletica
    PINK Victoria's Secret  -> /brand/PINK_Victoria's_Secret
    Levi's                  -> /brand/Levi's

Spaces become underscores; apostrophes and letter case are preserved
verbatim. The same pages also link narrowed hubs, which multiply coverage
without paginating one broad hub:

    /brand/Levi's-Women
    /brand/Levi's-Women-Jeans
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any, Iterable, Mapping, Sequence

from fmi.capture.bulk.poshmark_bulk import AVAILABILITY_VALUES, BASE_URL, SOURCE

__all__ = [
    "DEPARTMENTS",
    "SEED_BRANDS",
    "SEED_BRAND_SLUGS",
    "brand_hub_path",
    "catalog_urls",
    "slugs_from_observed",
    "to_slug",
]

# Departments as the hub's own facets publish them (read 2026-07-26).
DEPARTMENTS: tuple[str, ...] = ("Women", "Men", "Kids", "Home", "Pets", "Electronics")

# Segment keys are documentation labels for humans reading this file. They
# are intentionally not exported as a taxonomy, are not ordered by
# importance, and nothing consumes them as a feature.
SEED_BRANDS: dict[str, tuple[str, ...]] = {
    "luxury_houses": (
        "Chanel",
        "Louis Vuitton",
        "Gucci",
        "Prada",
        "Dior",
        "Hermes",
        "Burberry",
        "Fendi",
        "Balenciaga",
        "Saint Laurent",
        "Bottega Veneta",
        "Loewe",
        "Valentino",
        "Miu Miu",
    ),
    "contemporary_labels": (
        "Reformation",
        "Ganni",
        "Sezane",
        "Theory",
        "Vince",
        "Rag & Bone",
        "Acne Studios",
        "A.P.C.",
        "COS",
        "Aritzia",
        "Free People",
        "Anthropologie",
        "Madewell",
        "Diane Von Furstenberg",
    ),
    "streetwear_and_skate": (
        "Supreme",
        "Stussy",
        "Palace",
        "Bape",
        "Off-White",
        "Kith",
        "Stone Island",
        "Obey",
        "HUF",
        "Thrasher",
        "Vans",
        "Independent Trading Co",
        "Anti Social Social Club",
        "Fear of God",
    ),
    "sportswear_and_performance": (
        "Nike",
        "Adidas",
        "New Balance",
        "Puma",
        "Under Armour",
        "Reebok",
        "lululemon athletica",
        "Athleta",
        "Alo Yoga",
        "Vuori",
        "Asics",
        "Champion",
        "Fila",
        "Gymshark",
    ),
    "denim": (
        "Levi's",
        "Wrangler",
        "Lee",
        "AGOLDE",
        "MOTHER",
        "FRAME",
        "Citizens Of Humanity",
        "PAIGE",
        "Good American",
        "Diesel",
        "Lucky Brand",
        "Joe's Jeans",
        "7 For All Mankind",
        "True Religion",
    ),
    "mass_market": (
        "H&M",
        "Zara",
        "Uniqlo",
        "Gap",
        "Old Navy",
        "J. Crew",
        "Banana Republic",
        "American Eagle Outfitters",
        "Abercrombie & Fitch",
        "Forever 21",
        "Talbots",
        "LOFT",
        "Express",
        "Target",
    ),
    "outdoor_and_workwear": (
        "Patagonia",
        "The North Face",
        "Columbia",
        "Arc'teryx",
        "Carhartt",
        "Dickies",
        "L.L. Bean",
        "Eddie Bauer",
        "REI",
        "Marmot",
        "Filson",
        "Timberland",
        "Helly Hansen",
        "Cotopaxi",
    ),
    "footwear": (
        "Dr. Martens",
        "Birkenstock",
        "Clarks",
        "Converse",
        "Crocs",
        "UGG",
        "Steve Madden",
        "Sam Edelman",
        "Cole Haan",
        "Salomon",
        "Hoka One One",
        "Skechers",
        "Naturalizer",
        "Frye",
    ),
    "bags_and_accessories": (
        "Coach",
        "Michael Kors",
        "Kate Spade",
        "Dooney & Bourke",
        "Fossil",
        "Longchamp",
        "Tumi",
        "Vera Bradley",
        "Herschel Supply Company",
        "Ray-Ban",
        "Pandora",
        "Swarovski",
        "Tory Burch",
        "Marc Jacobs",
    ),
    "revival_and_heritage": (
        "Juicy Couture",
        "Ed Hardy",
        "Von Dutch",
        "Guess",
        "Tommy Hilfiger",
        "Nautica",
        "Ralph Lauren",
        "Pendleton",
        "Laura Ashley",
        "Liz Claiborne",
        "Jones New York",
        "Chico's",
        "Eileen Fisher",
        "PINK Victoria's Secret",
    ),
}

_RX_WHITESPACE = re.compile(r"\s+")


def to_slug(display_name: str) -> str:
    """Poshmark brand slug for a display name.

    Verified rules: internal whitespace runs collapse to a single
    underscore, everything else (apostrophes, ampersands, periods, hyphens,
    letter case) is preserved verbatim, because the slug is the display
    name rather than a lowercased token. Percent encoding is left to
    fmi.capture.bulk.poshmark_bulk.brand_page_url, which builds the URL.
    """
    text = unicodedata.normalize("NFC", str(display_name)).strip()
    if not text:
        raise ValueError("display_name is required")
    return _RX_WHITESPACE.sub("_", text)


SEED_BRAND_SLUGS: tuple[str, ...] = tuple(
    dict.fromkeys(to_slug(name) for names in SEED_BRANDS.values() for name in names)
)


def brand_hub_path(
    slug: str, department: str | None = None, category: str | None = None
) -> str:
    """The hub slug path, optionally narrowed by department and category.

    Narrowing is how coverage grows without paginating one broad hub: the
    site links /brand/<slug>-<Department> and /brand/<slug>-<Department>-
    <Category> itself, and a narrower cohort also sharpens the price
    distribution the metrics are computed over. A category without a
    department is rejected, because the site never renders that shape.
    """
    parts = [to_slug(slug)]
    if department:
        parts.append(to_slug(department))
    elif category:
        raise ValueError("category narrowing requires a department")
    if category:
        parts.append(to_slug(category))
    return "-".join(parts)


def catalog_urls(
    slugs: Iterable[str] | None = None,
    departments: Sequence[str] | None = None,
    department_categories: Mapping[str, Sequence[str]] | None = None,
    availability: str | None = None,
    base_url: str = BASE_URL,
    source: str = SOURCE,
    priority: float = 0.0,
) -> list[dict[str, Any]]:
    """Build hub queue rows ready for FetchQueue.enqueue_many.

    Each row is {source, url, url_kind: "hub", entity_hint, priority}. The
    source key is included because a queue row requires it; url_kind is
    always "hub", since one URL yields many listing rows.

    departments adds one narrowed hub per brand per department.
    department_categories maps a department to its categories, so only
    combinations the site actually renders are queued. availability, when
    given, must be one of the hub's own filter values; "sold_out" is the
    route that returns listings carrying an explicit platform sold status.
    """
    if availability is not None and availability not in AVAILABILITY_VALUES:
        raise ValueError(
            f"availability {availability!r} is not one of the hub's own filter values: "
            f"{AVAILABILITY_VALUES}"
        )
    from fmi.capture.bulk.poshmark_bulk import brand_page_url

    chosen = list(slugs) if slugs is not None else list(SEED_BRAND_SLUGS)
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(path: str, hint: str) -> None:
        url = brand_page_url(path, availability=availability, base_url=base_url)
        if url in seen:
            return
        seen.add(url)
        rows.append(
            {
                "source": source,
                "url": url,
                "url_kind": "hub",
                "entity_hint": hint,
                "priority": float(priority),
            }
        )

    for slug in chosen:
        normalized = to_slug(slug)
        add(normalized, normalized)
        for department in departments or ():
            add(
                brand_hub_path(normalized, department),
                f"{normalized}/{to_slug(department)}",
            )
        for department, categories in (department_categories or {}).items():
            for category in categories:
                add(
                    brand_hub_path(normalized, department, category),
                    f"{normalized}/{to_slug(department)}/{to_slug(category)}",
                )
    return rows


def slugs_from_observed(
    rows: Iterable[Mapping[str, Any]], known: Iterable[str] | None = None
) -> list[str]:
    """Brand slugs the platform itself reported on harvested rows.

    Reads raw_json.brand_slug, which carries the payload's own
    brand_obj.slug, so the frontier grows from observed data instead of
    from a hand-curated list of favored labels. Slugs already in known are
    dropped, and the result is sorted for a stable queue plan.
    """
    existing = {to_slug(s) for s in (known if known is not None else ())}
    found: set[str] = set()
    for row in rows:
        raw = row.get("raw_json")
        if not raw:
            continue
        if isinstance(raw, str):
            try:
                payload = json.loads(raw)
            except ValueError:
                continue
        elif isinstance(raw, Mapping):
            payload = raw
        else:
            continue
        slug = payload.get("brand_slug") if isinstance(payload, Mapping) else None
        if not isinstance(slug, str) or not slug.strip():
            continue
        normalized = to_slug(slug)
        if normalized not in existing:
            found.add(normalized)
    return sorted(found)
