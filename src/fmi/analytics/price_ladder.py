"""Retail price ladder: where a planned retail price lands among reference brands.

Resale analytics answer "what does the market pay for a used garment";
this module answers the question every line plan keeps asking: "if this
style retails at $245, who else is standing at $245, and is the next
defensible price point $180 or $320?" That needs a RETAIL reference
corpus, and a retail reference is only as good as its provenance and its
age. Four design decisions follow:

1. Quality is data, not schema, and the tiers are RANKED. Every
   reference row carries a quality_tier; QUALITY_TIERS states what each
   one is, which source produces it, and whether it is selected by
   default:

     live_retail      source='LiveRetail'. The brand's own storefront,
                      read live from Shopify's public /products.json
                      (27 of 33 probed brands answer 200 with current
                      data, measured 2026-08-05). Full retail price,
                      live markdown signal, and -- alone among the
                      tiers -- fiber composition and country of origin.
                      THE PRIMARY TIER. Selected by default.
     seller_declared  source='Poshmark'. The original_price a seller
                      typed into a resale listing. Noisy by
                      construction, kept because it is wide (tens of
                      thousands of rows across every category) and
                      because the noise filter below makes it
                      falsifiable. Selected by default.
     archived_msrp    source='SSENSE'. A retailer MSRP read off an
                      Internet Archive capture. EXCLUDED BY DEFAULT and
                      includable only by naming it in `tiers`, for one
                      measured reason: the stored rows are a MEDIAN 378
                      DAYS OLD (min 256, max 578; measured 2026-08-05
                      over listing_snapshots.observed_at for
                      source='SSENSE', N=556). A year-old price cannot
                      answer "who is standing at $245 today". There is no
                      live SSENSE route to refresh them with, and the
                      archive harvest that produced them is retired.

   Every tier's SQL branch emits the identical row shape, so nothing
   downstream branches on source: rungs report their tier composition
   (quality_tiers) AND their per-tier medians (tier_medians), so a
   blended rung always publishes what it blended instead of laundering
   a year-old archive price into today's ladder.
2. The noise filter is structural. A declared retail BELOW the current
   ask is self-refuting (nobody asks more used than new), so admission
   requires retail_price >= asking_price read off the listing's latest
   declared snapshot. A row whose latest declared snapshot has no ask
   cannot be checked and is excluded rather than admitted -- an
   unverifiable declaration is not a reference. The same predicate
   admits retailer-priced rows trivially (a markdown ask never exceeds
   the regular price by construction), so one filter serves all tiers.
   Exclusions are counted and logged, never silent.
3. Rungs are clustered, not binned. Fixed $50 bins would impose a shape
   on the market; 1-D k-means on log(price) finds the shape the corpus
   actually has. Log space because price ladders are multiplicative
   ($95 to $140 is a rung apart; $395 to $440 is the same rung). Pure
   stdlib, quantile-seeded, no random module: the same rows always
   produce the same ladder, which the repo's determinism rule requires
   and which lets a rung be cited in a line plan.
4. The collection is the caller's. place_collection takes bare
   (name, price_usd, macro_category) tuples and nothing else; no brand
   roster, style numbering, or season lives in this module. Any user
   with their own list gets the identical report: the collection is
   supplied by the caller (see scripts/price_ladder.py --collection).

Macro-categories fold each source's taxonomy into seven buckets from an
explicit per-source vocabulary of OBSERVED labels (Poshmark measured
2026-08-05 over the 36,258 declared-retail listings; SSENSE measured
2026-08-05 over the first 456 archive-harvest rows; LiveRetail measured
2026-08-05 over 1,499 products from six Shopify storefronts); anything
unmapped is excluded with a logged count, never guessed into a bucket,
because a bag priced into the "accessories" ladder would corrupt the
belt's cohort.

MANUFACTURING AND MARKETING, SIDE BY SIDE. rung_manufacturing and
rung_references answer the same question from two directions at one
price point: what the garment IS (fiber blend, country of origin) and
what the seller SAYS about it. Only live_retail rows carry composition
and country of origin, so both functions report per-rung coverage
explicitly -- a rung with no live rows says "0 of 914" rather than
quietly describing nothing.
"""

from __future__ import annotations

import bisect
import logging
import math
import re
from collections import Counter
from typing import Any, Iterable, Sequence

from fmi.analytics.pricing import quantile

logger = logging.getLogger(__name__)

# The seven buckets the reference corpus folds into, and therefore the
# only macro_category values a collection tuple may carry.
MACRO_CATEGORIES = (
    "outerwear",
    "tops",
    "knits",
    "bottoms",
    "shorts",
    "dresses_skirts",
    "accessories",
)

# Poshmark category -> macro bucket. Exact labels as stored in
# resale_listings.category (measured 2026-08-05 over the declared-retail
# subset). Deliberately absent, hence excluded: Bags, Shoes, Intimates &
# Sleepwear, Swim, Jewelry, Makeup, Skincare, Other, Underwear & Socks --
# none of them references any macro bucket, and "Accessories" alone
# feeds the accessories cohort.
CATEGORY_MACRO: dict[str, str] = {
    "Jackets & Coats": "outerwear",
    "Tops": "tops",
    "Shirts": "tops",
    "Shirts & Tops": "tops",
    "Sweaters": "knits",
    "Jeans": "bottoms",
    "Pants": "bottoms",
    "Pants & Jumpsuits": "bottoms",
    "Shorts": "shorts",
    "Dresses": "dresses_skirts",
    "Skirts": "dresses_skirts",
    "Accessories": "accessories",
}

# SSENSE category -> macro bucket. Exact labels as stored in
# resale_listings.category for source='SSENSE' (measured 2026-08-05,
# first 456 archive-harvest rows, 40 distinct labels). The knits line is
# drawn where SSENSE's own tree draws it: CREWNECKS / V-NECKS /
# TURTLENECKS / CARDIGANS are knitwear; HOODIES & ZIPUPS and SWEATSHIRTS
# are fleece-and-jersey and price against tops, mirroring the Poshmark
# fold where only "Sweaters" reaches knits. Deliberately absent, hence
# excluded: BIKINIS, SWIMSUITS (swim), JUMPSUITS (one-piece -- the same
# reason Poshmark jumpsuits are disqualified below).
SSENSE_CATEGORY_MACRO: dict[str, str] = {
    "BLAZERS": "outerwear",
    "BOMBERS": "outerwear",
    "COATS": "outerwear",
    "DENIM JACKETS": "outerwear",
    "DOWN": "outerwear",
    "FUR & SHEARLING": "outerwear",
    "JACKETS": "outerwear",
    "LEATHER JACKETS": "outerwear",
    "TRENCH COATS": "outerwear",
    "VESTS": "outerwear",
    "BLOUSES": "tops",
    "HOODIES & ZIPUPS": "tops",
    "POLOS": "tops",
    "SHIRTS": "tops",
    "SWEATSHIRTS": "tops",
    "T-SHIRTS": "tops",
    "TANK TOPS": "tops",
    "TANK TOPS & CAMISOLES": "tops",
    "TANKS": "tops",
    "CARDIGANS": "knits",
    "CREWNECKS": "knits",
    "TURTLENECKS": "knits",
    "V-NECKS": "knits",
    "CARGO PANTS": "bottoms",
    "JEANS": "bottoms",
    "LEATHER PANTS": "bottoms",
    "LEGGINGS": "bottoms",
    "LOUNGE PANTS": "bottoms",
    "SWEATPANTS": "bottoms",
    "TROUSERS": "bottoms",
    "SHORTS": "shorts",
    "LONG DRESSES": "dresses_skirts",
    "LONG SKIRTS": "dresses_skirts",
    "MID LENGTH DRESSES": "dresses_skirts",
    "MID LENGTH SKIRTS": "dresses_skirts",
    "SHORT DRESSES": "dresses_skirts",
    "SHORT SKIRTS": "dresses_skirts",
}

# One fold dict per source, because label vocabularies are per-source
# facts: "Shorts" (Poshmark) and "SHORTS" (SSENSE) only fail to collide
# by casing accident, and a shared flat dict would let the next source's
# labels silently reuse another source's meanings.
CATEGORY_MACRO_BY_SOURCE: dict[str, dict[str, str]] = {
    "Poshmark": CATEGORY_MACRO,
    "SSENSE": SSENSE_CATEGORY_MACRO,
}

# ------------------------------------------------- live retail fold

LIVE_RETAIL_SOURCE = "LiveRetail"

# LiveRetail cannot use an exact-label dict, and the reason is measured,
# not stylistic: Shopify's product_type is free text each brand types for
# itself, and six storefronts alone (Corridor NYC, Wax London, Alex Mill,
# Taylor Stitch, Percival, 18 East -- 1,499 products, measured 2026-08-05
# via /products.json) produce 94 DISTINCT labels, including 'Wovens',
# 'Jersey', 'LS w/ 2 Patch Pockets and Buttons', 'some' and ''. An exact
# dict over that vocabulary would be stale on the next brand added. So
# the fold is a TOKEN vocabulary applied in a fixed bucket order, which
# is still explicit and still excludes rather than guesses -- what it
# gives up is the guarantee that a label was seen before, and what it
# buys is a fold that survives a new storefront.
#
# Ambiguities resolved once, here, so they are arguable rather than
# accidental (all three follow the sources' own trees):
#   'jersey'    -> tops. Corridor files jersey-knit tees and long
#                  sleeves under it; it is a fabric name doing duty as a
#                  garment type.
#   'wovens'    -> tops. Corridor and 18 East use it for woven SHIRTS;
#                  woven trousers live under 'Trousers'/'Bottoms'.
#   'overshirt' -> outerwear. A shirt worn over a shirt is a layer, and
#                  it prices against light outerwear, not against tops.
#   'crewneck'  -> knits, matching SSENSE_CATEGORY_MACRO's CREWNECKS.
LIVE_EXCLUDE_TOKENS: frozenset[str] = frozenset(
    {
        # not garments this ladder prices
        "footwear", "shoe", "shoes", "sneaker", "sneakers", "boot",
        "boots", "sandal", "sandals", "loafer", "loafers", "slipper",
        "slippers", "swim", "swimwear", "swimsuit", "bikini", "trunks",
        "book", "books", "candle", "fragrance", "gift", "poster",
        "blanket", "towel", "mug", "sticker", "patch", "magazine",
        # carried goods and jewellery: a bag in the accessories bucket
        # would corrupt the belt's cohort, which is the whole point of
        # keeping that bucket narrow
        "bag", "bags", "tote", "totes", "backpack", "pouch", "purse",
        "wallet", "wallets", "cardholder", "briefcase", "duffle",
        "clutch", "jewelry", "jewellery", "ring", "rings", "necklace",
        "earring", "earrings", "bracelet", "brooch", "sunglasses",
        # one-piece and underlayer: excluded for the same reason
        # Poshmark jumpsuits are (SUBCATEGORY_EXCLUDE)
        "jumpsuit", "jumpsuits", "romper", "rompers", "underwear",
        "boxer", "boxers", "brief", "briefs", "thong", "bra", "lingerie",
        # a suit spans two buckets and belongs to neither
        "suit", "suits", "suiting",
    }
)

# Ordered because the first matching bucket wins and some labels carry
# two vocabularies ('Knit Polo' is knitwear, 'Sweatpant' is a bottom).
LIVE_TOKEN_MACRO: tuple[tuple[str, frozenset[str]], ...] = (
    ("shorts", frozenset({"shorts"})),
    (
        "dresses_skirts",
        frozenset({"dress", "dresses", "skirt", "skirts", "gown", "gowns"}),
    ),
    (
        "outerwear",
        frozenset(
            {
                "outerwear", "jacket", "jackets", "coat", "coats", "parka",
                "parkas", "bomber", "bombers", "blazer", "blazers",
                "anorak", "windbreaker", "gilet", "vest", "vests",
                "overshirt", "overshirts", "shacket", "peacoat", "trench",
            }
        ),
    ),
    (
        "knits",
        frozenset(
            {
                "knit", "knits", "knitwear", "sweater", "sweaters",
                "cardigan", "cardigans", "jumper", "jumpers",
                "turtleneck", "turtlenecks", "crewneck", "crewnecks",
                "pullover", "pullovers", "mockneck",
            }
        ),
    ),
    (
        "bottoms",
        frozenset(
            {
                "bottom", "bottoms", "pant", "pants", "trouser",
                "trousers", "jean", "jeans", "denim", "chino", "chinos",
                "cargo", "cargos", "legging", "leggings", "sweatpant",
                "sweatpants", "sweats", "jogger", "joggers", "overall",
                "overalls",
            }
        ),
    ),
    (
        "tops",
        frozenset(
            {
                "top", "tops", "tee", "tees", "tshirt", "tshirts",
                "shirt", "shirts", "shirting", "polo", "polos", "henley",
                "henleys", "jersey", "woven", "wovens", "tank", "tanks",
                "camisole", "bodysuit", "sweatshirt", "sweatshirts",
                "hoodie", "hoodies", "rugby", "buttondown", "blouse",
                "blouses",
            }
        ),
    ),
    (
        "accessories",
        frozenset(
            {
                "accessory", "accessories", "cap", "caps", "hat", "hats",
                "beanie", "beanies", "balaclava", "scarf", "scarves",
                "sock", "socks", "tie", "ties", "belt", "belts", "glove",
                "gloves", "keyring", "keyrings", "keychain", "bandana",
            }
        ),
    ),
)

# Gender and audience prefixes carry no bucket information; stripping
# them is what makes "Women's Sweaters" and "SWEATERS" one label.
LIVE_PREFIX_TOKENS: frozenset[str] = frozenset(
    {"men", "mens", "women", "womens", "unisex", "kids", "youth", "all"}
)

# (category, subcategory) pairs whose subcategory disqualifies the row
# from the category's bucket. Poshmark labels; SSENSE rows carry no
# subcategory. One-piece garments listed under "Pants & Jumpsuits" are
# not bottoms references.
SUBCATEGORY_EXCLUDE: frozenset[tuple[str, str]] = frozenset(
    {
        ("Pants & Jumpsuits", "Jumpsuits & Rompers"),
        ("Pants & Jumpsuits", "Pantsuits"),
    }
)

# Smallest per-brand row count for a brand to appear in a rung's cohort.
# Below this a brand's presence at a price point is anecdote, not cohort.
MIN_BRAND_ROWS = 5

# Smallest per-category reference count for a ladder to be built at all.
# A statistics bar, not a house rule (it moved here from the report
# script when the ladder became the product feature): below it the
# k-means rungs trace sampling noise, and a rung that moves when 20 rows
# arrive cannot be cited in a line plan.
MIN_LADDER_ROWS = 200

# Elbow rule: stop adding clusters when the next one recovers less than
# this fraction of the remaining within-cluster variance.
ELBOW_GAIN = 0.20
K_RANGE = (3, 6)

# The p10-p90 band a rung reports. The tails of a cluster are where the
# assignment boundary lives, not where the rung's identity lives.
BAND_QUANTILES = (0.10, 0.90)

# Brand-template suppression for distinctive language: a token that
# appears in more than BRAND_TEMPLATE_SHARE of ONE brand's own
# descriptions (over at least BRAND_TEMPLATE_MIN_DOCS of them) is that
# brand's listing-template signature -- boilerplate pasted into every
# listing -- not the price rung's vocabulary. 0.5 because a template is
# by definition what a brand's sellers say by default, i.e. in most
# listings; 5 docs because below that "most" is two listings.
BRAND_TEMPLATE_SHARE = 0.5
BRAND_TEMPLATE_MIN_DOCS = 5

# ------------------------------------------------------ quality tiers
#
# The tier ladder, as data. Order is best-first and is the order reports
# print in. `default` is the selection retail_references makes when the
# caller names none: live prices plus the wide noisy tier, and NOT the
# archive tier, whose rows are a measured median 378 days old.
QUALITY_TIERS: dict[str, dict[str, Any]] = {
    "live_retail": {
        "source": LIVE_RETAIL_SOURCE,
        "default": True,
        "what": (
            "the brand's own live storefront price (Shopify public "
            "/products.json); carries fiber composition and country of "
            "origin"
        ),
    },
    "seller_declared": {
        "source": "Poshmark",
        "default": True,
        "what": (
            "a resale seller's typed original_price; noisy, admitted "
            "only when it is at least the ask on the same snapshot"
        ),
    },
    "archived_msrp": {
        "source": "SSENSE",
        "default": False,
        "what": (
            "a retailer MSRP read off an Internet Archive capture; "
            "median 378 days old (measured 2026-08-05, N=556) with no "
            "live route to refresh it -- excluded unless named explicitly"
        ),
    },
}

DEFAULT_TIERS: tuple[str, ...] = tuple(
    tier for tier, spec in QUALITY_TIERS.items() if spec["default"]
)

# Sources this module knows how to fold. Kept separate from
# CATEGORY_MACRO_BY_SOURCE because LiveRetail folds by token vocabulary
# rather than by an exact-label dict.
REFERENCE_SOURCES: frozenset[str] = frozenset(
    set(CATEGORY_MACRO_BY_SOURCE) | {LIVE_RETAIL_SOURCE}
)

# Reference selector, one standalone branch per quality tier, UNION ALL
# into one row shape so quality_tier stays data. Branches are standalone
# SELECTs rather than CTEs precisely so the caller's tier selection can
# compose them with a join -- a WITH clause cannot be assembled that way.
#
# Poshmark branch: seller-declared retail, one row per listing from its
# LATEST DECLARED snapshot -- the newest snapshot that carries an
# original_price, because the declaration and the ask must be read off
# the same snapshot for the noise filter to mean anything. The coarse
# cut (original_price present and positive) happens here; the admission
# rule itself lives in is_admissible_reference so tests can exercise it
# without a database, and so every branch shares one Python filter.
#
# SSENSE branch: adapter contract (src/fmi/capture/adapters/ssense.py,
# calibrated 2026-08-05 on archived captures): asking_price is the
# shop's current offer, and original_price is set ONLY when that offer
# is a markdown, in which case it carries the regular retail price. The
# MSRP is therefore COALESCE(original_price, asking_price), and a
# markdown ask is never read as MSRP.
#
# LiveRetail branch: same price shape as SSENSE (asking_price is the
# current shelf price, original_price carries compare_at_price when the
# item is marked down), with NULLIF(...,0) because Shopify ships
# compare_at_price as "0.00" rather than null on full-price variants
# (measured 2026-08-05 on waxlondon.com). made_in is read ONLY on this
# branch: resale_listings.country_code means the SELLER's country on a
# resale row, and reading a seller's location as a garment's country of
# origin would be exactly the conflation this repo refuses.
_SQL_POSHMARK = """
SELECT
    l.brand,
    l.category,
    l.subcategory,
    p.original_price::float AS retail_price,
    p.asking_price::float AS asking_price,
    l.source,
    'seller_declared' AS quality_tier,
    l.item_name,
    l.description,
    l.materials,
    CAST(NULL AS VARCHAR) AS made_in
FROM (
    SELECT
        s.source,
        s.listing_id,
        s.original_price,
        s.asking_price,
        row_number() OVER (
            PARTITION BY s.source, s.listing_id
            ORDER BY s.observed_at DESC
        ) AS rn
    FROM listing_snapshots s
    WHERE s.source = 'Poshmark'
      AND s.original_price IS NOT NULL
      AND s.original_price > 0
) p
JOIN resale_listings l
  ON l.source = p.source AND l.listing_id = p.listing_id
WHERE p.rn = 1
"""

_SQL_SSENSE = """
SELECT
    l.brand,
    l.category,
    l.subcategory,
    v.retail_price::float AS retail_price,
    v.asking_price::float AS asking_price,
    l.source,
    'archived_msrp' AS quality_tier,
    l.item_name,
    l.description,
    l.materials,
    CAST(NULL AS VARCHAR) AS made_in
FROM (
    SELECT
        s.source,
        s.listing_id,
        COALESCE(s.original_price, s.asking_price) AS retail_price,
        s.asking_price,
        row_number() OVER (
            PARTITION BY s.source, s.listing_id
            ORDER BY s.observed_at DESC
        ) AS rn
    FROM listing_snapshots s
    WHERE s.source = 'SSENSE'
      AND COALESCE(s.original_price, s.asking_price) > 0
) v
JOIN resale_listings l
  ON l.source = v.source AND l.listing_id = v.listing_id
WHERE v.rn = 1
"""

_SQL_LIVE_RETAIL = """
SELECT
    l.brand,
    l.category,
    l.subcategory,
    r.retail_price::float AS retail_price,
    r.asking_price::float AS asking_price,
    l.source,
    'live_retail' AS quality_tier,
    l.item_name,
    l.description,
    l.materials,
    l.country_code AS made_in
FROM (
    SELECT
        s.source,
        s.listing_id,
        COALESCE(NULLIF(s.original_price, 0), s.asking_price)
            AS retail_price,
        s.asking_price,
        row_number() OVER (
            PARTITION BY s.source, s.listing_id
            ORDER BY s.observed_at DESC
        ) AS rn
    FROM listing_snapshots s
    WHERE s.source = 'LiveRetail'
      AND COALESCE(NULLIF(s.original_price, 0), s.asking_price) > 0
) r
JOIN resale_listings l
  ON l.source = r.source AND l.listing_id = r.listing_id
WHERE r.rn = 1
"""

TIER_SQL: dict[str, str] = {
    "live_retail": _SQL_LIVE_RETAIL,
    "seller_declared": _SQL_POSHMARK,
    "archived_msrp": _SQL_SSENSE,
}


def reference_sql(tiers: Sequence[str] = DEFAULT_TIERS) -> str:
    """The selector for exactly these quality tiers, UNION ALL'd.

    An unknown tier is refused loudly rather than dropped: a typo that
    silently narrowed the reference corpus would move every rung in the
    ladder without saying so. An empty selection is refused for the same
    reason -- a report over nothing is not a report.
    """
    chosen = list(tiers)
    unknown = [t for t in chosen if t not in TIER_SQL]
    if unknown:
        raise ValueError(
            f"unknown quality tier(s) {unknown}; "
            f"use any of {list(TIER_SQL)}"
        )
    if not chosen:
        raise ValueError(
            "no quality tiers selected; name at least one of "
            f"{list(TIER_SQL)}"
        )
    ordered = [t for t in QUALITY_TIERS if t in set(chosen)]
    return "\nUNION ALL\n".join(TIER_SQL[t] for t in ordered)


# The default selector, kept as a module constant for callers that want
# to read the SQL the report actually runs.
REFERENCE_SQL = reference_sql()


def _live_tokens(text: Any) -> list[str]:
    """Lowercase alphabetic tokens of a label, gender prefixes dropped.

    Apostrophes are split on, so "Women's Sweaters" tokenizes to
    ('women', 's', 'sweaters') and the audience token is then dropped;
    "s" survives as noise and matches nothing, which is the point.
    """
    if not text:
        return []
    tokens = re.findall(r"[a-z]+", str(text).lower())
    return [t for t in tokens if t not in LIVE_PREFIX_TOKENS]


def fold_live_retail_type(
    product_type: Any, item_name: Any = None
) -> str | None:
    """Fold a live-retail product_type into a macro bucket by token.

    Exclusions run first and read BOTH the type and the item name, so a
    product typed "Accessories" but named "Leather Tote Bag" is excluded
    rather than dropped into the belt's cohort. Inclusion runs over the
    product_type; only if the type says nothing (Shopify ships '' and
    'some' as real values, measured 2026-08-05) does it fall back to the
    item name, which is a stated second pass, not a silent one -- the
    caller can see which fold hit by calling this twice if it cares.

    The one context-sensitive rule: bare "short" means shorts, but
    "Short Sleeve Shirt" is a top. 92 of the 1,499 probed products carry
    a "short sleeve" type, so a naive token match would have filed them
    all as shorts.
    """
    type_tokens = _live_tokens(product_type)
    name_tokens = _live_tokens(item_name)
    if LIVE_EXCLUDE_TOKENS & set(type_tokens + name_tokens):
        return None
    for tokens in (type_tokens, name_tokens):
        if not tokens:
            continue
        token_set = set(tokens)
        if "short" in token_set and "sleeve" not in token_set:
            return "shorts"
        for macro, vocabulary in LIVE_TOKEN_MACRO:
            if token_set & vocabulary:
                return macro
    return None


def fold_macro_category(
    source: Any,
    category: Any,
    subcategory: Any = None,
    item_name: Any = None,
) -> str | None:
    """Fold one source's category/subcategory pair into a macro bucket.

    The fold is chosen by source because label vocabularies are
    per-source facts: an exact-label dict for the two sources with
    closed taxonomies (Poshmark, SSENSE), a token vocabulary for
    LiveRetail, whose product_type is free text each brand writes for
    itself. Returns None for anything the explicit vocabularies do not
    cover: an unknown source, an unmapped category, a disqualified
    subcategory, or a missing category. None means "excluded", and the
    caller counts it; it never means "guess a bucket".
    """
    if source == LIVE_RETAIL_SOURCE:
        return fold_live_retail_type(category, item_name)
    fold = CATEGORY_MACRO_BY_SOURCE.get(source)
    if fold is None or category is None:
        return None
    if subcategory is not None and (category, subcategory) in SUBCATEGORY_EXCLUDE:
        return None
    return fold.get(category)


def is_admissible_reference(
    retail_price: Any, asking_price: Any
) -> bool:
    """The retail-reference noise filter, as one testable predicate.

    Admits a row only when the retail price exists, is positive, and is
    at least the current ask. A missing ask fails admission: the
    declaration cannot be checked against anything, and this module does
    not admit what it cannot check. Verified-MSRP rows pass trivially --
    the SSENSE selector reads retail as COALESCE(regular, ask), and a
    markdown ask never exceeds the regular price -- so one predicate
    serves both tiers without a tier branch.
    """
    if retail_price is None or asking_price is None:
        return False
    retail = float(retail_price)
    ask = float(asking_price)
    if retail <= 0:
        return False
    return retail >= ask


def prepare_references(
    raw_rows: Iterable[dict[str, Any]],
    macro_category: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Filter and fold raw selector rows into reference rows.

    Pure function over dict rows so the admission rules are testable
    without a database. Returns (rows, excluded) where excluded counts
    every dropped row by reason: 'noise_filtered' (failed
    is_admissible_reference), 'unknown_source' (no fold dict for the
    row's source), 'subcategory_excluded', and 'unmapped_category'. The
    counts exist so no exclusion is silent.
    """
    if macro_category is not None and macro_category not in MACRO_CATEGORIES:
        raise ValueError(
            f"unknown macro_category {macro_category!r}; "
            f"use one of {list(MACRO_CATEGORIES)}"
        )
    rows: list[dict[str, Any]] = []
    excluded = {
        "noise_filtered": 0,
        "unknown_source": 0,
        "subcategory_excluded": 0,
        "unmapped_category": 0,
    }
    for raw in raw_rows:
        if not is_admissible_reference(
            raw.get("retail_price"), raw.get("asking_price")
        ):
            excluded["noise_filtered"] += 1
            continue
        source = raw.get("source")
        if source not in REFERENCE_SOURCES:
            excluded["unknown_source"] += 1
            continue
        category = raw.get("category")
        subcategory = raw.get("subcategory")
        macro = fold_macro_category(
            source, category, subcategory, raw.get("item_name")
        )
        if macro is None:
            if (
                subcategory is not None
                and (category, subcategory) in SUBCATEGORY_EXCLUDE
            ):
                excluded["subcategory_excluded"] += 1
            else:
                excluded["unmapped_category"] += 1
            continue
        if macro_category is not None and macro != macro_category:
            continue
        rows.append(
            {
                "brand": raw.get("brand"),
                "macro_category": macro,
                "retail_price": float(raw["retail_price"]),
                "source": source,
                # A row that arrives without a tier is labeled with the
                # weakest one: the default may downgrade a reference but
                # can never dress a declaration up as verified.
                "quality_tier": raw.get("quality_tier", "seller_declared"),
                "item_name": raw.get("item_name"),
                "description": raw.get("description"),
                "materials": raw.get("materials"),
                # Country of manufacture, present only on tiers whose
                # source states it (live_retail today). Absent is None,
                # never a guess from the seller's location.
                "made_in": raw.get("made_in"),
            }
        )
    return rows, excluded


def tier_counts(rows: Iterable[dict[str, Any]]) -> dict[str, int]:
    """Per-tier row counts -- the label every blended number must carry.

    Reports print this next to any statistic computed over mixed rows,
    because a median over seller declarations plus verified MSRP means
    nothing without its composition.
    """
    return dict(Counter(r["quality_tier"] for r in rows))


def tier_medians(rows: Iterable[dict[str, Any]]) -> dict[str, float]:
    """Per-tier median retail price over the same rows.

    The blended median answers "what does this rung cost"; these answer
    "and do the tiers agree". They are what makes a mixed rung readable
    rather than merely labeled: if seller-declared retail runs 20% above
    live retail at the same rung, that is a fact about the noise, and it
    should be visible in the report rather than buried in the blend.
    """
    by_tier: dict[str, list[float]] = {}
    for row in rows:
        by_tier.setdefault(row["quality_tier"], []).append(
            float(row["retail_price"])
        )
    return {
        tier: quantile(sorted(prices), 0.5)
        for tier, prices in sorted(by_tier.items())
    }


def retail_references(
    conn: Any,
    macro_category: str | None = None,
    tiers: Sequence[str] = DEFAULT_TIERS,
) -> list[dict[str, Any]]:
    """Retail reference rows for ladder building, by quality tier.

    One row per admitted listing: (brand, macro_category, retail_price,
    source, quality_tier, item_name, description, materials, made_in).

    `tiers` selects which quality tiers are read; the default is
    DEFAULT_TIERS = live_retail + seller_declared. 'archived_msrp'
    (SSENSE) is NOT in the default and must be named to be included --
    those rows are a measured median 378 days old (2026-08-05, N=556)
    and cannot be refreshed, so including them is a decision a caller
    makes out loud, e.g.

        retail_references(conn, tiers=("live_retail", "archived_msrp"))

    Reports must carry the per-tier counts (tier_counts) wherever the
    tiers are blended.

    Call this once per report and fan the rows out to build_ladder,
    place_collection, rung_references and rung_manufacturing: the corpus
    query is the expensive step, and re-running it mid-report can also
    straddle a live harvest's writes.
    """
    sql = reference_sql(tiers)
    result = conn.execute(sql)
    columns = [d[0] for d in result.description]
    raw_rows = [dict(zip(columns, row)) for row in result.fetchall()]
    rows, excluded = prepare_references(raw_rows, macro_category)
    logger.info(
        "retail_references: tiers=%s -> %d admitted %s, %d noise-filtered "
        "(retail < ask or unverifiable), %d unknown-source, "
        "%d subcategory-excluded, %d unmapped-category "
        "(excluded, never guessed)",
        list(tiers),
        len(rows),
        tier_counts(rows),
        excluded["noise_filtered"],
        excluded["unknown_source"],
        excluded["subcategory_excluded"],
        excluded["unmapped_category"],
    )
    return rows


def _kmeans_1d(
    values: Sequence[float], k: int
) -> tuple[list[list[int]], float]:
    """Deterministic 1-D k-means over sorted values.

    Centers seed at the (i + 0.5)/k quantiles -- the data's own shape,
    not a random draw -- and assignment in 1-D is contiguous segments
    split at center midpoints (tie goes to the lower segment). An empty
    segment keeps its previous center rather than being reseeded, which
    preserves determinism under heavy ties. Returns (segments, wcss)
    where segments are index ranges into values and wcss is the total
    within-cluster sum of squares.
    """
    n = len(values)
    centers = [quantile(values, (i + 0.5) / k) for i in range(k)]
    assignment: list[int] = []
    for _ in range(100):
        cuts = [(centers[i] + centers[i + 1]) / 2.0 for i in range(k - 1)]
        new_assignment = [bisect.bisect_left(cuts, v) for v in values]
        if new_assignment == assignment:
            break
        assignment = new_assignment
        for seg_index in range(k):
            members = [v for v, a in zip(values, assignment) if a == seg_index]
            if members:
                centers[seg_index] = sum(members) / len(members)
    segments: list[list[int]] = [[] for _ in range(k)]
    for row_index, seg_index in enumerate(assignment):
        segments[seg_index].append(row_index)
    wcss = 0.0
    for seg_index, seg in enumerate(segments):
        if not seg:
            continue
        center = sum(values[i] for i in seg) / len(seg)
        wcss += sum((values[i] - center) ** 2 for i in seg)
    return [seg for seg in segments if seg], wcss


def _choose_k(values: Sequence[float]) -> int:
    """Elbow choice of k over K_RANGE on within-cluster variance.

    Walk k upward from 3; stop at the first k where going to k + 1
    recovers less than ELBOW_GAIN of the remaining variance (or where
    the fit is already exact). Capped by the number of distinct values,
    because a segment per duplicate value is the most any clustering can
    say.
    """
    distinct = len(set(values))
    k_low = min(K_RANGE[0], distinct)
    k_high = min(K_RANGE[1], distinct)
    if k_low >= k_high:
        return k_high
    wcss_by_k = {
        k: _kmeans_1d(values, k)[1] for k in range(k_low, k_high + 1)
    }
    for k in range(k_low, k_high):
        current = wcss_by_k[k]
        if current == 0.0:
            return k
        gain = (current - wcss_by_k[k + 1]) / current
        if gain < ELBOW_GAIN:
            return k
    return k_high


def build_ladder(
    rows: Iterable[dict[str, Any]], k: int | None = None
) -> dict[str, list[dict[str, Any]]]:
    """Cluster reference rows into a price ladder per macro-category.

    Returns {macro_category: [rung, ...]} with rungs ordered cheapest
    first. Each rung reports its p10-p90 price band, median, row count,
    brand cohort (brands with at least MIN_BRAND_ROWS rows, largest
    first), quality-tier composition (the label that keeps a mixed
    rung's median from blending tiers silently), and its assignment
    boundaries in dollars (open-ended at the ladder's two ends).
    Clustering is on log(price); k=None chooses per category by elbow
    within K_RANGE, an explicit k applies to every category and must not
    exceed its distinct price count -- that is refused loudly, not
    clamped silently.
    """
    by_macro: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        macro = row.get("macro_category")
        price = row.get("retail_price")
        if macro not in MACRO_CATEGORIES:
            raise ValueError(f"row has unknown macro_category {macro!r}")
        if price is None or float(price) <= 0:
            raise ValueError(
                "row has non-positive retail_price; prepare_references "
                "should have excluded it"
            )
        by_macro.setdefault(macro, []).append(row)

    ladder: dict[str, list[dict[str, Any]]] = {}
    for macro in sorted(by_macro):
        macro_rows = sorted(
            by_macro[macro],
            key=lambda r: (
                float(r["retail_price"]),
                r.get("brand") or "",
                r.get("item_name") or "",
            ),
        )
        logs = [math.log(float(r["retail_price"])) for r in macro_rows]
        distinct = len(set(logs))
        if k is None:
            chosen_k = _choose_k(logs)
        else:
            if k < 1:
                raise ValueError("k must be at least 1")
            if k > distinct:
                raise ValueError(
                    f"k={k} exceeds {distinct} distinct prices in "
                    f"{macro!r}; refusing to fabricate empty rungs"
                )
            chosen_k = k
        segments, _ = _kmeans_1d(logs, chosen_k)

        rungs: list[dict[str, Any]] = []
        for seg in segments:
            seg_rows = [macro_rows[i] for i in seg]
            prices = sorted(float(r["retail_price"]) for r in seg_rows)
            brand_counts = Counter(
                r["brand"] for r in seg_rows if r.get("brand")
            )
            brands = [
                {"brand": brand, "n": count}
                for brand, count in sorted(
                    brand_counts.items(), key=lambda item: (-item[1], item[0])
                )
                if count >= MIN_BRAND_ROWS
            ]
            band_low = quantile(prices, BAND_QUANTILES[0])
            band_high = quantile(prices, BAND_QUANTILES[1])
            rungs.append(
                {
                    "macro_category": macro,
                    "index": len(rungs),
                    "name": f"R{len(rungs) + 1}",
                    "label": (
                        f"{macro} R{len(rungs) + 1} "
                        f"${band_low:.0f}-${band_high:.0f}"
                    ),
                    "n": len(prices),
                    "median": quantile(prices, 0.5),
                    "band_low": band_low,
                    "band_high": band_high,
                    "price_min": prices[0],
                    "price_max": prices[-1],
                    "lower_bound": None,
                    "upper_bound": None,
                    "brands": brands,
                    "quality_tiers": tier_counts(seg_rows),
                    # The blended median above is only readable next to
                    # these: same rung, one median per tier.
                    "tier_medians": tier_medians(seg_rows),
                    "k": chosen_k,
                }
            )
        # Assignment boundaries between adjacent rungs: the log-midpoint
        # of the neighbouring cluster edges, back in dollars. Open-ended
        # at both ends of the ladder so any positive price is placeable.
        for lower, upper in zip(rungs, rungs[1:]):
            cut = math.exp(
                (math.log(lower["price_max"]) + math.log(upper["price_min"]))
                / 2.0
            )
            lower["upper_bound"] = cut
            upper["lower_bound"] = cut
        ladder[macro] = rungs
    return ladder


def place_style(
    ladder: dict[str, list[dict[str, Any]]],
    style_price: float,
    macro_category: str,
) -> dict[str, Any]:
    """Place one retail price on its macro-category's ladder.

    Returns the assigned rung with its brand cohort, both adjacent rungs
    (the "or do we compete up/down" answer -- None at the ladder's
    ends), the price headroom to the next rung's median, and
    band_position saying whether the price sits inside the rung's
    p10-p90 band or hangs off an end of the ladder. A macro-category the
    ladder does not carry is refused loudly: placing against nothing is
    not a placement.
    """
    if macro_category not in ladder:
        raise ValueError(
            f"ladder has no macro_category {macro_category!r}; "
            f"it carries {sorted(ladder)}"
        )
    price = float(style_price)
    if price <= 0:
        raise ValueError("style_price must be positive")
    rungs = ladder[macro_category]
    rung_index = len(rungs) - 1
    for index, rung in enumerate(rungs):
        if rung["upper_bound"] is None or price < rung["upper_bound"]:
            rung_index = index
            break
    rung = rungs[rung_index]
    below = rungs[rung_index - 1] if rung_index > 0 else None
    above = rungs[rung_index + 1] if rung_index + 1 < len(rungs) else None
    if price < rung["band_low"]:
        band_position = "below_band"
    elif price > rung["band_high"]:
        band_position = "above_band"
    else:
        band_position = "in_band"
    return {
        "macro_category": macro_category,
        "style_price": price,
        "rung": rung,
        "rung_index": rung_index,
        "cohort": rung["brands"],
        "below": below,
        "above": above,
        "band_position": band_position,
        "headroom_to_next": None if above is None else above["median"] - price,
        "gap_to_prior": None if below is None else price - below["median"],
    }


def place_collection(
    rows: Iterable[dict[str, Any]],
    styles: Sequence[tuple[str, float | None, str]],
    min_ladder_rows: int = MIN_LADDER_ROWS,
    k: int | None = None,
) -> dict[str, Any]:
    """Place a whole collection: the product feature's one entry point.

    styles is a sequence of (name, price_usd, macro_category) tuples and
    nothing else -- no style numbers, rosters, or seasons -- so any
    user's collection produces the identical report any other line gets.
    price_usd may be None for a not-yet-priced style: the answer is then
    the category's rung menu, never an invented price. rows are reference
    rows from retail_references / prepare_references, fetched once by
    the caller and reused here and in rung_references.

    Returns a dict:
      references   -- admitted row count feeding the ladders
      tier_counts  -- per-quality-tier composition of those rows; every
                      rung additionally carries its own mix, so no
                      median blends tiers without a label
      ladder       -- {macro: [rung, ...]} for categories at or above
                      min_ladder_rows
      not_built    -- {macro: reason} for categories with rows but below
                      the bar
      placements   -- one entry per style, in input order: name, price,
                      macro_category, placement (place_style result or
                      None), rung_menu (rungs to choose from when
                      unpriced, if built), reason (why placement is
                      None)

    Malformed styles are refused loudly -- an empty name, an unknown
    macro-category or a non-positive price is caller error, not data
    sparsity. A category with too few reference rows is data sparsity,
    and gets a stated 'unplaced' entry instead of an exception.
    """
    if min_ladder_rows < 1:
        raise ValueError("min_ladder_rows must be at least 1")
    styles = list(styles)
    for entry in styles:
        try:
            name, price, macro = entry
        except (TypeError, ValueError):
            raise ValueError(
                f"style entry {entry!r} is not a (name, price_usd, "
                "macro_category) tuple"
            )
        if not name or not str(name).strip():
            raise ValueError("style entry has an empty name")
        if macro not in MACRO_CATEGORIES:
            raise ValueError(
                f"style {name!r} has unknown macro_category {macro!r}; "
                f"use one of {list(MACRO_CATEGORIES)}"
            )
        if price is not None and float(price) <= 0:
            raise ValueError(f"style {name!r} has non-positive price {price!r}")

    rows = list(rows)
    by_macro: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_macro.setdefault(row["macro_category"], []).append(row)
    eligible = {
        macro: macro_rows
        for macro, macro_rows in by_macro.items()
        if len(macro_rows) >= min_ladder_rows
    }
    not_built = {
        macro: (
            f"{len(macro_rows)} reference rows < {min_ladder_rows} -- "
            "no ladder built"
        )
        for macro, macro_rows in sorted(by_macro.items())
        if macro not in eligible
    }
    ladder = build_ladder(
        [row for macro_rows in eligible.values() for row in macro_rows], k=k
    )

    placements: list[dict[str, Any]] = []
    for name, price, macro in styles:
        entry: dict[str, Any] = {
            "name": name,
            "price": None if price is None else float(price),
            "macro_category": macro,
            "placement": None,
            "rung_menu": None,
            "reason": None,
        }
        absent = not_built.get(
            macro, f"no reference rows in {macro!r}"
        )
        if price is None:
            entry["reason"] = (
                "no retail stated -- refusing to invent one"
            )
            if macro in ladder:
                entry["rung_menu"] = ladder[macro]
            else:
                entry["reason"] += f"; and {absent}"
        elif macro not in ladder:
            entry["reason"] = f"unplaced: {absent}"
        else:
            entry["placement"] = place_style(ladder, float(price), macro)
        placements.append(entry)

    return {
        "references": len(rows),
        "tier_counts": tier_counts(rows),
        "ladder": ladder,
        "not_built": not_built,
        "placements": placements,
    }


# Tokens that describe the transaction or the listing act, not the
# garment; plus bare grammar. Kept short on purpose -- the
# whole-category contrast suppresses common language and the per-brand
# template filter below catches boilerplate -- this only removes words
# no rung should ever claim as its own.
_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "this", "that", "are", "was", "has",
        "have", "you", "your", "its", "from", "not", "but", "all", "one",
        "size", "new", "nwt", "nwot", "worn", "never", "condition",
        "excellent", "great", "good", "perfect", "like", "brand", "tags",
        "tag", "retail", "price", "firm", "bundle", "offers", "offer",
        "shipping", "smoke", "free", "home", "pet", "please", "questions",
        "measurements", "approx", "inches", "length", "across",
    }
)


# Live-retail descriptions arrive as body_html, so the tokenizer meets
# markup that resale descriptions never contained: 'div', 'strong', 'br',
# 'https', 'cdn' and friends would otherwise score as distinctive
# "marketing language" for exactly the rungs live rows populate. Tags are
# stripped structurally; the residue that survives stripping (entity
# names, url words) is stopworded.
RX_MARKUP = re.compile(r"<[^>]+>")
_MARKUP_STOPWORDS = frozenset(
    {
        "nbsp", "amp", "quot", "apos", "https", "http", "www", "com",
        "cdn", "shopify", "src", "img", "href", "span", "div", "strong",
        "class", "style", "http", "jpg", "png", "webp",
    }
)


def _description_tokens(description: Any) -> set[str]:
    """Distinct in-vocabulary tokens of one description."""
    if not description:
        return set()
    text = RX_MARKUP.sub(" ", str(description)).lower()
    tokens = re.findall(r"[a-z]{3,}", text)
    return {
        t
        for t in tokens
        if t not in _STOPWORDS and t not in _MARKUP_STOPWORDS
    }


def _brand_template_terms(
    docs_by_brand: dict[str, list[set[str]]]
) -> set[str]:
    """Tokens that are one brand's listing template, not market language.

    A token present in more than BRAND_TEMPLATE_SHARE of a single
    brand's descriptions (over at least BRAND_TEMPLATE_MIN_DOCS docs) is
    that brand's boilerplate signature: the Levi's "button / packaging /
    lighting" block is the calibrating case (observed leaking into the
    bottoms rungs 2026-08-05). The cost is honest: a garment word one
    brand says in ALL its listings ("selvedge", say) is suppressed too,
    because a term every listing of one brand carries describes that
    brand's template, not the price rung it happens to dominate.
    """
    template: set[str] = set()
    for docs in docs_by_brand.values():
        if len(docs) < BRAND_TEMPLATE_MIN_DOCS:
            continue
        df: Counter[str] = Counter()
        for doc in docs:
            df.update(doc)
        threshold = BRAND_TEMPLATE_SHARE * len(docs)
        template.update(t for t, n in df.items() if n > threshold)
    return template


def rung_references(
    category_rows: Sequence[dict[str, Any]],
    rung: dict[str, Any],
    limit: int = 12,
) -> dict[str, Any]:
    """Example items and distinctive marketing language for one rung.

    Takes the rung's whole-category reference rows rather than a
    connection: the caller already paid for the corpus query, and the v1
    per-rung re-query ran the full-corpus SELECT once per occupied rung
    (6 times in one collection report, measured 2026-08-05) -- and, worse,
    could read the corpus at different instants across rungs while a
    harvest is writing. Rows that do not belong to the rung's
    macro-category are refused loudly: a mixed bag here means the caller
    passed the wrong slice, and filtering it silently would hide that.

    Examples are the in-band rows nearest the rung's median in log
    space (deterministic tiebreak on brand then item name), each with
    brand, item name, retail price, tier, and materials. Distinctive
    terms contrast in-rung description vocabulary against the whole
    macro-category by document frequency -- score is
    (rung df / rung docs) * log((category docs + 1) / (category df + 1)),
    a TF-IDF-shaped ratio -- after suppressing brand-template tokens
    (see _brand_template_terms; method label carries the change). A term
    must appear in at least 3 in-rung descriptions to be claimed.
    Suppressed terms that would otherwise have been claimed are returned
    under template_suppressed so the filter is auditable, never silent.
    """
    if limit < 1:
        raise ValueError("limit must be at least 1")
    macro = rung["macro_category"]
    foreign = [
        r["macro_category"]
        for r in category_rows
        if r["macro_category"] != macro
    ]
    if foreign:
        raise ValueError(
            f"category_rows for rung {rung.get('label', macro)!r} contain "
            f"{len(foreign)} rows from other macro-categories "
            f"({sorted(set(foreign))}); pass the {macro!r} slice only"
        )
    in_band = [
        row
        for row in category_rows
        if rung["band_low"] <= row["retail_price"] <= rung["band_high"]
    ]
    log_median = math.log(rung["median"])
    examples = sorted(
        in_band,
        key=lambda r: (
            abs(math.log(r["retail_price"]) - log_median),
            r.get("brand") or "",
            r.get("item_name") or "",
        ),
    )[:limit]

    docs_by_brand: dict[str, list[set[str]]] = {}
    category_docs: list[set[str]] = []
    for r in category_rows:
        doc = _description_tokens(r.get("description"))
        if not doc:
            continue
        category_docs.append(doc)
        brand = r.get("brand")
        if brand:
            docs_by_brand.setdefault(brand, []).append(doc)
    template_terms = _brand_template_terms(docs_by_brand)

    rung_docs = [_description_tokens(r.get("description")) for r in in_band]
    rung_docs = [doc for doc in rung_docs if doc]
    category_df: Counter[str] = Counter()
    for doc in category_docs:
        category_df.update(doc)
    rung_df: Counter[str] = Counter()
    for doc in rung_docs:
        rung_df.update(doc)
    n_rung = len(rung_docs)
    n_category = len(category_docs)
    scored = [
        (
            (count / n_rung)
            * math.log((n_category + 1) / (category_df[term] + 1)),
            term,
            count,
        )
        for term, count in rung_df.items()
        if count >= 3
    ]
    suppressed = sorted(
        term for _, term, _ in scored if term in template_terms
    )
    distinctive = [
        {"term": term, "score": score, "rung_docs": count}
        for score, term, count in sorted(
            (s for s in scored if s[1] not in template_terms),
            key=lambda item: (-item[0], item[1]),
        )[:limit]
    ]
    return {
        "rung": rung["label"],
        "macro_category": macro,
        "n_in_band": len(in_band),
        "examples": [
            {
                "brand": r.get("brand"),
                "item_name": r.get("item_name"),
                "retail_price": r["retail_price"],
                "quality_tier": r["quality_tier"],
                "materials": r.get("materials"),
            }
            for r in examples
        ],
        "distinctive_terms": distinctive,
        "template_suppressed": suppressed,
        "method": (
            "distinctive marketing language, house method v2 "
            "(brand-template suppression)"
        ),
    }


# ------------------------------------------------------ manufacturing
#
# What the garment IS, read at a price point, so it can be held against
# what the seller SAYS about it (rung_references). The signal exists
# because one live_retail field carries it: Shopify's body_html runs
# marketing prose and the spec together, e.g. Corridor NYC's
# "82% Cotton 17% Polyamide 1% Elastane ... Made in Portugal" (verified
# 2026-08-05 on corridornyc.com). Composition also arrives pre-split on
# SSENSE rows as a single materials[] string ("48% cotton, 48% acrylic,
# 3% nylon, 1% elastane."), so one parser serves both shapes.

# "<pct>% <fiber>", the only composition form observed 2026-08-05 across
# live storefronts and archived SSENSE captures ("48% cotton, 48%
# acrylic, 3% nylon, 1% elastane." and "82% Cotton 17% Polyamide 1%
# Elastane ... Made in Portugal"). At most two words are taken, and the
# second only when the first is a MODIFIER: composition strings run
# straight into prose ("1% Elastane Made in Portugal"), so an unbounded
# fiber name reads "elastane made in portugal" as a fiber. Delimiter
# lookaheads were tried first and lost exactly that trailing fiber.
RX_FIBER_PCT = re.compile(
    r"(\d{1,3}(?:\.\d+)?)\s*%\s*([a-z]+(?:\s+[a-z]+)?)"
)

# Words that modify a fiber rather than naming one, i.e. the only case
# where a two-word fiber name is real. Fibers that could look like
# modifiers (cashmere, lambswool) are deliberately NOT here: "cashmere
# hand wash" must truncate to "cashmere", not become a two-word name.
FIBER_MODIFIERS: frozenset[str] = frozenset(
    {
        "organic", "recycled", "reclaimed", "regenerative", "virgin",
        "merino", "pima", "supima", "egyptian", "japanese", "italian",
        "brushed", "mercerized", "combed", "boiled", "waxed", "raw",
        "shetland", "baby", "superfine", "peace", "vegetable",
    }
)

# A percent sign in a product description does not make the next word a
# fiber. MEASURED 2026-08-05 over every description in the corpus
# (LiveRetail + Poshmark + SSENSE): the "<pct>% <word>" pattern yields
# 671 distinct trailing words, and the tail is discount copy ("10% off",
# 312 hits), authentication boilerplate ("100% authentic", 729), and
# certification acronyms ("100% rws", "100% bci"). So the fiber name is
# validated against an explicit vocabulary and anything else is COUNTED
# as unrecognized rather than reported as a fiber -- the same rule the
# category folds follow.
FIBER_VOCABULARY: frozenset[str] = frozenset(
    {
        "cotton", "polyester", "elastane", "viscose", "linen", "nylon",
        "silk", "rayon", "wool", "leather", "acrylic", "polyurethane",
        "modal", "cashmere", "tencel", "lyocell", "alpaca", "acetate",
        "triacetate", "rubber", "ecovero", "hemp", "ramie", "cupro",
        "mohair", "bamboo", "lambswool", "raffia", "microfiber",
        "suede", "shearling", "down", "feather", "jute", "sisal",
        "angora", "camel", "yak", "vicuna", "silk noil",
        # hardware and trim, which is real manufacturing information at
        # the accessories rungs (a belt is leather AND brass)
        "brass", "zinc", "glass", "horn", "steel",
    }
)

# Same fiber under a different word. 'cuir' is French for leather and
# arrives from French-language product copy (309 hits, measured
# 2026-08-05); 'spandex' and 'lycra' are elastane; 'polyamide' is nylon.
# Nothing here is a taxonomy choice -- each pair is literally one fiber.
FIBER_ALIASES: dict[str, str] = {
    "spandex": "elastane",
    "lycra": "elastane",
    "polyamide": "nylon",
    "cuir": "leather",
    "coton": "cotton",
    "laine": "wool",
    "soie": "silk",
}

# "Made in X" as written on a product page. The lead-in is
# case-insensitive; the country is NOT, and that is deliberate: an
# initial capital is what separates "Made in Portugal" from "made in
# limited quantities" and "made in house". A lowercase origin statement
# is therefore read as no origin statement, which under-counts rather
# than invents. Bounded to three words, then matched against the
# vocabulary below.
RX_MADE_IN = re.compile(
    r"(?i:\bmade\s+in\s+(?:the\s+)?)"
    r"([A-Z][A-Za-z]+(?:\s+[A-Z][A-Za-z]+){0,2})"
)

# The capture alone is not a country. MEASURED 2026-08-05 over every
# description in the corpus: 793 distinct captures, of which the top is
# clean ("India" 690, "Portugal" 669, "China" 576, "USA" 498) and the
# tail is the next sentence bleeding in ("Portugal SIZE BODY LENGTH" 71,
# "Italy Archive Design" 29, "China Models" 22). So the capture is
# resolved by LONGEST-PREFIX match against this vocabulary and anything
# unmatched is counted, not reported. Cities and regions are included
# where brands actually write them ("Made in Portland", 167 hits) --
# they answer the same question a country does.
MADE_IN_PLACES: frozenset[str] = frozenset(
    {
        "India", "Portugal", "China", "USA", "Spain", "Italy", "Vietnam",
        "Canada", "Romania", "Honduras", "Turkey", "Mexico", "Japan",
        "Indonesia", "Peru", "Brazil", "Scotland", "England", "Wales",
        "Ireland", "France", "Germany", "Poland", "Bulgaria", "Greece",
        "Netherlands", "Belgium", "Switzerland", "Austria", "Denmark",
        "Sweden", "Norway", "Finland", "Lithuania", "Latvia", "Estonia",
        "Ukraine", "Serbia", "Croatia", "Slovenia", "Slovakia",
        "Hungary", "Moldova", "Bangladesh", "Pakistan", "Cambodia",
        "Thailand", "Malaysia", "Myanmar", "Philippines", "Taiwan",
        "Korea", "Nepal", "Morocco", "Tunisia", "Egypt", "Kenya",
        "Ethiopia", "Madagascar", "Mauritius", "Australia", "Colombia",
        "Guatemala", "Uruguay", "Argentina", "Chile", "Ecuador",
        "Bolivia", "Israel", "Jordan", "Albania", "Georgia", "Armenia",
        "Uzbekistan", "Haiti", "Nicaragua", "Bosnia", "Macedonia",
        "America", "Britain", "United States", "United Kingdom",
        "Great Britain", "New Zealand", "South Africa", "South Korea",
        "Sri Lanka", "Hong Kong", "Dominican Republic", "El Salvador",
        "Czech Republic", "Costa Rica",
        # cities and regions brands name instead of a country
        "Portland", "New York", "Los Angeles", "Brooklyn", "Chicago",
        "California", "Toronto", "London", "Paris", "Milan", "Tokyo",
        "Seoul", "Barcelona", "Lisbon", "Porto", "Bali", "Jaipur",
        "North Carolina", "Pennsylvania", "Massachusetts", "Maine",
        "Vermont", "Tennessee", "Texas", "Detroit", "Seattle",
    }
)

# One place, one name. Only unambiguous identities, never a judgement.
MADE_IN_ALIASES: dict[str, str] = {
    "America": "USA",
    "United States": "USA",
    "Britain": "United Kingdom",
    "Great Britain": "United Kingdom",
    "South Korea": "Korea",
}


def _composition_terms(
    row: dict[str, Any]
) -> tuple[list[tuple[str, float]], list[str]]:
    """(recognized fibers, rejected percent-terms) for one row.

    Reads materials[] first (SSENSE ships the composition string there)
    and falls back to the description, which is where Shopify's
    body_html keeps it. The rejected list exists so the vocabulary's
    cost is auditable: a fiber this module does not know is a gap in
    FIBER_VOCABULARY, and it should be visible rather than absorbed.
    """
    texts: list[str] = []
    materials = row.get("materials")
    if materials:
        texts.extend(str(m) for m in materials)
    description = row.get("description")
    if description:
        texts.append(RX_MARKUP.sub(" ", str(description)))
    found: dict[str, float] = {}
    rejected: list[str] = []
    for text in texts:
        for pct, fiber in RX_FIBER_PCT.findall(text.lower()):
            words = fiber.split()
            if len(words) == 2 and words[0] not in FIBER_MODIFIERS:
                words = words[:1]
            head = FIBER_ALIASES.get(words[-1], words[-1])
            if head not in FIBER_VOCABULARY:
                rejected.append(" ".join(words))
                continue
            words[-1] = head
            name = " ".join(words)
            value = float(pct)
            if not 0 < value <= 100:
                rejected.append(name)
                continue
            # First statement wins: a body_html that repeats the shell
            # composition in a care note must not double a fiber.
            found.setdefault(name, value)
        if found:
            break
    ordered = sorted(found.items(), key=lambda item: (-item[1], item[0]))
    return ordered, rejected


def parse_composition(row: dict[str, Any]) -> list[tuple[str, float]]:
    """Fiber blend of one reference row, richest fiber first.

    Returns [] when nothing states a composition, or when the only
    percent-terms present are not fibers ("100% authentic", "10% off").
    Absence is reported as coverage by the callers, never filled in from
    the garment's name.
    """
    return _composition_terms(row)[0]


def blend_signature(composition: Sequence[tuple[str, float]]) -> str | None:
    """A blend as one comparable string, e.g. '82% cotton / 17% nylon'."""
    if not composition:
        return None
    return " / ".join(
        f"{pct:g}% {fiber}" for fiber, pct in composition
    )


def _resolve_place(capture: str) -> str | None:
    """Longest known place-name prefix of a 'made in' capture.

    "Portugal SIZE BODY LENGTH" is Portugal; "New Zealand" is New
    Zealand and not New; "Italy Archive Design" is Italy. A capture with
    no known prefix resolves to None and is counted as unrecognized --
    the module does not name a country it cannot recognise.
    """
    words = capture.split()
    for length in range(min(3, len(words)), 0, -1):
        candidate = " ".join(words[:length])
        if candidate in MADE_IN_PLACES:
            return MADE_IN_ALIASES.get(candidate, candidate)
    return None


def parse_made_in(row: dict[str, Any]) -> tuple[str | None, str | None]:
    """Country of manufacture and where it was read from.

    Returns (place, provenance) with provenance one of 'field' (the
    source stated it in its own column) or 'description' (parsed out of
    the product copy), so a report can say which. (None, None) when
    neither states it, or when the statement does not resolve to a known
    place: a garment whose origin is unstated is reported as unstated,
    because "probably China" is an opinion.
    """
    field = row.get("made_in")
    if field:
        return str(field).strip(), "field"
    description = row.get("description")
    if description:
        match = RX_MADE_IN.search(RX_MARKUP.sub(" ", str(description)))
        if match:
            place = _resolve_place(" ".join(match.group(1).split()))
            if place:
                return place, "description"
    return None, None


def rung_manufacturing(
    category_rows: Sequence[dict[str, Any]],
    rung: dict[str, Any],
    limit: int = 8,
) -> dict[str, Any]:
    """What the garments at one rung are made of, and where.

    The other half of the question -- "inspect the manufacturing and
    marketing against each other, just to provide references at each
    price point" -- with rung_references supplying the marketing half
    over the same rows.

    Coverage is reported before anything else and per tier, because only
    live_retail rows reliably carry composition and origin: a rung whose
    in-band rows are all seller_declared has no manufacturing read at
    all, and this must say so rather than describe the handful of rows
    that happen to mention a fiber. Rows from another macro-category are
    refused loudly, for the same reason rung_references refuses them.
    """
    if limit < 1:
        raise ValueError("limit must be at least 1")
    macro = rung["macro_category"]
    foreign = [
        r["macro_category"]
        for r in category_rows
        if r["macro_category"] != macro
    ]
    if foreign:
        raise ValueError(
            f"category_rows for rung {rung.get('label', macro)!r} contain "
            f"{len(foreign)} rows from other macro-categories "
            f"({sorted(set(foreign))}); pass the {macro!r} slice only"
        )
    in_band = [
        row
        for row in category_rows
        if rung["band_low"] <= row["retail_price"] <= rung["band_high"]
    ]

    blends: Counter[str] = Counter()
    fibers: Counter[str] = Counter()
    dominant: Counter[str] = Counter()
    countries: Counter[str] = Counter()
    origin_provenance: Counter[str] = Counter()
    with_composition = 0
    composition_by_tier: Counter[str] = Counter()
    origin_by_tier: Counter[str] = Counter()
    unrecognized: Counter[str] = Counter()
    for row in in_band:
        composition, rejected = _composition_terms(row)
        unrecognized.update(rejected)
        if composition:
            with_composition += 1
            composition_by_tier[row["quality_tier"]] += 1
            signature = blend_signature(composition)
            if signature:
                blends[signature] += 1
            dominant[composition[0][0]] += 1
            for fiber, _pct in composition:
                fibers[fiber] += 1
        country, provenance = parse_made_in(row)
        if country:
            countries[country] += 1
            origin_provenance[provenance] += 1
            origin_by_tier[row["quality_tier"]] += 1

    def _top(counter: Counter[str], key: str) -> list[dict[str, Any]]:
        return [
            {key: name, "n": n}
            for name, n in sorted(
                counter.items(), key=lambda item: (-item[1], item[0])
            )[:limit]
        ]

    return {
        "rung": rung["label"],
        "macro_category": macro,
        "n_in_band": len(in_band),
        "composition_coverage": {
            "rows_with_composition": with_composition,
            "rows_in_band": len(in_band),
            "by_tier": dict(composition_by_tier),
            "in_band_by_tier": tier_counts(in_band),
        },
        "top_blends": _top(blends, "blend"),
        "top_fibers": _top(fibers, "fiber"),
        "dominant_fibers": _top(dominant, "fiber"),
        # Percent-terms that were NOT read as fibers, so the cost of
        # FIBER_VOCABULARY is visible: mostly discount and
        # authentication copy, occasionally a real fiber the vocabulary
        # is missing, which is how the vocabulary gets extended.
        "unrecognized_terms": _top(unrecognized, "term"),
        "made_in": {
            "rows_with_origin": sum(countries.values()),
            "by_tier": dict(origin_by_tier),
            "read_from": dict(origin_provenance),
            "distribution": _top(countries, "country"),
        },
        "method": (
            "composition and origin as stated by the source, house "
            "method (percent-fiber parse; no fiber inferred from a "
            "garment name)"
        ),
    }
