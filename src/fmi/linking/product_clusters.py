"""Infer product identity from noisy resale listing titles.

Grailed titles are seller-written free text -- "LV Archlight Platform Roman
Sandal 35.5 New" -- so there is no product key to join on. Measured on the
live corpus: 1,299,202 listings hold 959,973 distinct (brand, title) pairs,
and only 1.6% of titles contain anything resembling a style code. Regex
extraction is therefore not viable, and naive token normalisation collapses
just 1.14x while merging every Gucci shoulder bag into one bucket.

What works is treating this as entity resolution rather than parsing:

1. Block on (brand, category) so nothing is compared across unrelated groups.
   This turns one intractable 960k problem into ~1,575 small ones.
2. Inside a block, weight tokens by inverse document frequency. "marmont" and
   "dionysus" are rare and therefore discriminating; "bag" and "leather" are
   common and nearly worthless. This is precisely what a hand-written noise
   list gets wrong -- it removes junk and signal with equal enthusiasm.
3. Require price agreement as well as text agreement. Two listings of the same
   Marmont cluster tightly in price; a Marmont and a Dionysus do not. Price is
   what separates products that text alone confuses.
4. Emit a confidence from cluster cohesion, and leave weak clusters
   unresolved. A wrong product key is worse than a missing one, because
   everything downstream inherits it silently.

Nothing here mutates listing text. Callers persist the result alongside the
source rows so a better model can supersede it later.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Iterable, Sequence

# Tokens that describe the transaction rather than the product. Deliberately
# short: over-stripping is what produced "Gucci / bags shoulder" as a single
# 1,764-listing cluster. Anything not obviously about condition, sizing or
# sales patter is kept and left for the IDF weighting to judge.
_TRANSACTION_WORDS = frozenset(
    """
    new used worn rare authentic auth genuine real legit deadstock ds vnds
    nwt nwot bnib bnwt mint excellent great good fair condition
    size sz fits fit true tts eu us uk jp cm inch inches
    free ship shipping fast rush sale price drop firm obo offers offer
    steal grail grails hype fire heat clean crisp
    """.split()
)

_SPLIT = re.compile(r"[^a-z0-9]+")
_PURE_NUMBER = re.compile(r"^[0-9]+([.,][0-9]+)?$")
_SIZE_LIKE = re.compile(r"^(xxs|xs|s|m|l|xl|xxl|xxxl|[0-9]{1,2}(\.[05])?)$")

# A manufacturer style code: one token mixing letters and digits, long enough
# not to be a size or a year. Learned from the corpus rather than assumed --
# an AR4237-001 shaped pattern found 1.6% of Gucci titles, while this finds
# 12.1% because Gucci writes o1la5ras0426 and GG1954SA-001. Where a code is
# present it is the strongest identity signal available: those clusters score
# ~1.00 cohesion, because two sellers quoting the same code mean the same item.
_STYLE_CODE = re.compile(r"^(?=[a-z0-9]*[a-z])(?=[a-z0-9]*[0-9])[a-z0-9]{5,}$")

# Years and common non-code alphanumerics that would otherwise pass the test.
_CODE_STOPWORDS = frozenset(
    {"1of1", "100authentic", "2000s", "1990s", "1980s", "90s", "80s", "y2k"}
)


def extract_style_code(title: str) -> str | None:
    """The manufacturer style code in a title, if one is present.

    Returns the longest qualifying token: codes are usually the longest
    alphanumeric run, and length correlates with specificity.
    """
    best: str | None = None
    for token in _SPLIT.split((title or "").lower()):
        if token in _CODE_STOPWORDS or not _STYLE_CODE.match(token):
            continue
        if re.match(r"^(19|20)[0-9]{2}[a-z]{1,2}$", token):
            continue  # 1990s, 2013ss and similar era markers
        if best is None or len(token) > len(best):
            best = token
    return best


def tokenize(title: str, brand: str | None = None) -> list[str]:
    """Content tokens of a title, with the brand and transaction words removed.

    The brand is dropped because every listing in a block already shares it,
    so it carries no discriminating information -- and abbreviations ("LV")
    are handled by the caller supplying aliases.
    """
    text = (title or "").lower()
    brand_tokens = {part for part in _SPLIT.split((brand or "").lower()) if part}
    tokens: list[str] = []
    for token in _SPLIT.split(text):
        if not token or len(token) < 2:
            continue
        if token in brand_tokens or token in _TRANSACTION_WORDS:
            continue
        if _PURE_NUMBER.match(token) or _SIZE_LIKE.match(token):
            continue
        tokens.append(token)
    return tokens


@dataclass
class Listing:
    listing_id: str
    brand: str
    category: str | None
    title: str
    price: Decimal | float | None
    tokens: list[str] = field(default_factory=list)

    def block_key(self) -> tuple[str, str]:
        return (self.brand or "", self.category or "")


@dataclass
class ProductCluster:
    """A set of listings believed to describe one product."""

    cluster_key: str
    brand: str
    category: str | None
    listing_ids: list[str]
    label_tokens: list[str]
    confidence: float
    median_price: float | None

    @property
    def size(self) -> int:
        return len(self.listing_ids)


class _UnionFind:
    def __init__(self) -> None:
        self._parent: dict[int, int] = {}

    def find(self, item: int) -> int:
        parent = self._parent.setdefault(item, item)
        while parent != item:
            item, parent = parent, self._parent.setdefault(parent, parent)
        return item

    def union(self, left: int, right: int) -> None:
        left_root, right_root = self.find(left), self.find(right)
        if left_root != right_root:
            self._parent[left_root] = right_root


def _idf(blocks_tokens: Sequence[list[str]]) -> dict[str, float]:
    """Inverse document frequency across one block."""
    total = max(1, len(blocks_tokens))
    frequency: dict[str, int] = defaultdict(int)
    for tokens in blocks_tokens:
        for token in set(tokens):
            frequency[token] += 1
    return {
        token: math.log(total / count) for token, count in frequency.items()
    }


def _price_compatible(left: float | None, right: float | None, tolerance: float) -> bool:
    """Whether two asks are close enough to plausibly be the same product.

    Compared as a ratio rather than a difference: $40 vs $80 is a different
    product, $4000 vs $4040 is the same one at a different ask.
    """
    if left is None or right is None:
        return True  # absent price cannot contradict the text
    if left <= 0 or right <= 0:
        return True
    ratio = left / right if left >= right else right / left
    return ratio <= tolerance


def cluster_block(
    listings: Sequence[Listing],
    *,
    similarity_threshold: float = 0.55,
    price_tolerance: float = 3.0,
    max_candidates_per_token: int = 400,
    min_token_idf: float = 2.0,
    min_confidence: float = 0.45,
) -> list[ProductCluster]:
    """Resolve one (brand, category) block into product clusters."""
    if not listings:
        return []

    token_lists = [listing.tokens for listing in listings]
    idf = _idf(token_lists)

    # Invert on discriminating tokens only. A token present in most of the
    # block cannot separate anything and would generate O(n^2) candidate pairs
    # for no gain, which is what makes brute force intractable here.
    postings: dict[str, list[int]] = defaultdict(list)
    for index, tokens in enumerate(token_lists):
        ranked = sorted(set(tokens), key=lambda token: -idf.get(token, 0.0))
        for token in ranked[:6]:
            postings[token].append(index)

    weights = [
        sum(idf.get(token, 0.0) for token in set(tokens)) or 1e-9
        for tokens in token_lists
    ]
    union = _UnionFind()
    for index in range(len(listings)):
        union.find(index)

    seen_pairs: set[tuple[int, int]] = set()
    for token, members in postings.items():
        if len(members) > max_candidates_per_token:
            continue  # too common to be evidence of anything
        for position, left in enumerate(members):
            for right in members[position + 1 :]:
                pair = (left, right) if left < right else (right, left)
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
                shared = set(token_lists[left]) & set(token_lists[right])
                # One shared word is not evidence. Linking on a single token
                # let union-find chain unrelated listings transitively -- A~B
                # and B~C merged A with C -- and produced a single "jacket"
                # cluster holding 1,592 Gucci listings at 0.21 confidence.
                # Requiring two discriminating tokens breaks those chains.
                discriminating = [
                    item for item in shared if idf.get(item, 0.0) >= min_token_idf
                ]
                if len(discriminating) < 2:
                    continue
                overlap = sum(idf.get(item, 0.0) for item in shared)
                similarity = overlap / min(weights[left], weights[right])
                if similarity < similarity_threshold:
                    continue
                if not _price_compatible(
                    _as_float(listings[left].price),
                    _as_float(listings[right].price),
                    price_tolerance,
                ):
                    continue
                union.union(left, right)

    grouped: dict[int, list[int]] = defaultdict(list)
    for index in range(len(listings)):
        grouped[union.find(index)].append(index)

    clusters: list[ProductCluster] = []
    for members in grouped.values():
        cluster = _build_cluster(listings, token_lists, idf, members)
        # Dissolve clusters the cohesion score does not support. A wrong
        # product key propagates silently into every downstream join, so an
        # unresolved listing is strictly preferable to a confident mistake.
        if cluster.size > 1 and cluster.confidence < min_confidence:
            for index in members:
                clusters.append(
                    _build_cluster(listings, token_lists, idf, [index])
                )
            continue
        clusters.append(cluster)
    clusters.sort(key=lambda cluster: -cluster.size)
    return clusters


def _code_cluster(
    listings: Sequence[Listing], code: str, members: list[int]
) -> ProductCluster:
    """Identity from a shared manufacturer code, independent of category."""
    """A cluster whose identity comes from a shared manufacturer code.

    Confidence is high but not absolute for a lone listing: the code
    identifies the product, yet a single observation cannot corroborate that
    the code was transcribed correctly.
    """
    prices = sorted(
        p for p in (_as_float(listings[i].price) for i in members) if p
    )
    first = listings[members[0]]
    return ProductCluster(
        cluster_key=f"{first.brand or ''}|code|{code}",
        brand=first.brand,
        category=first.category,
        listing_ids=[listings[i].listing_id for i in members],
        label_tokens=[code],
        confidence=0.95 if len(members) > 1 else 0.75,
        median_price=prices[len(prices) // 2] if prices else None,
    )


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _build_cluster(
    listings: Sequence[Listing],
    token_lists: Sequence[list[str]],
    idf: dict[str, float],
    members: list[int],
) -> ProductCluster:
    prices = [p for p in (_as_float(listings[i].price) for i in members) if p]
    prices.sort()
    median = prices[len(prices) // 2] if prices else None

    shared_counts: dict[str, int] = defaultdict(int)
    for index in members:
        for token in set(token_lists[index]):
            shared_counts[token] += 1
    label = [
        token
        for token, count in sorted(
            shared_counts.items(),
            key=lambda item: (-item[1], -idf.get(item[0], 0.0)),
        )
        if count >= max(1, len(members) // 2)
    ][:4]

    confidence = _confidence(members, token_lists, shared_counts, prices)
    first = listings[members[0]]
    key = "|".join(
        [first.brand or "", first.category or "", "-".join(sorted(label))]
    )
    return ProductCluster(
        cluster_key=key,
        brand=first.brand,
        category=first.category,
        listing_ids=[listings[i].listing_id for i in members],
        label_tokens=label,
        confidence=confidence,
        median_price=median,
    )


def _confidence(
    members: list[int],
    token_lists: Sequence[list[str]],
    shared_counts: dict[str, int],
    prices: list[float],
) -> float:
    """How much to trust this cluster, from cohesion rather than size.

    A singleton is unresolved, not certain: one listing agrees with itself
    trivially. Confidence rewards members agreeing on vocabulary and on price,
    which is what distinguishes a real product from a coincidental match.
    """
    if len(members) < 2:
        return 0.0
    core = sum(1 for count in shared_counts.values() if count == len(members))
    vocabulary = core / max(1, len(set().union(*(set(token_lists[i]) for i in members))))
    if len(prices) >= 2:
        median = prices[len(prices) // 2]
        spread = [abs(p - median) / median for p in prices if median]
        price_agreement = max(0.0, 1.0 - (sum(spread) / len(spread)))
    else:
        price_agreement = 0.5
    return round(min(1.0, 0.6 * vocabulary + 0.4 * price_agreement), 3)


def cluster_listings(
    rows: Iterable[tuple[str, str, str | None, str, Any]],
    **kwargs: Any,
) -> list[ProductCluster]:
    """Cluster (listing_id, brand, category, title, price) rows block by block."""
    prepared: list[Listing] = []
    for listing_id, brand, category, title, price in rows:
        listing = Listing(
            listing_id=str(listing_id),
            brand=brand or "",
            category=category,
            title=title or "",
            price=price,
        )
        listing.tokens = tokenize(listing.title, listing.brand)
        prepared.append(listing)

    # A style code identifies a product outright, so it must not be split by
    # the category blocking used for statistical matching. Sellers file the
    # same item under different categories -- one Gucci code appeared as two
    # separate clusters of 128 and 66 purely because of that -- and letting
    # the block override the code discards the strongest evidence available.
    coded: dict[tuple[str, str], list[Listing]] = defaultdict(list)
    residual: list[Listing] = []
    for listing in prepared:
        code = extract_style_code(listing.title)
        if code:
            coded[(listing.brand or "", code)].append(listing)
        else:
            residual.append(listing)

    clusters: list[ProductCluster] = []
    for (brand, code), members in coded.items():
        clusters.append(
            _code_cluster(members, code, list(range(len(members))))
        )

    blocks: dict[tuple[str, str], list[Listing]] = defaultdict(list)
    for listing in residual:
        blocks[listing.block_key()].append(listing)
    for block in blocks.values():
        clusters.extend(cluster_block(block, **kwargs))
    clusters.sort(key=lambda cluster: -cluster.size)
    return clusters


__all__ = [
    "Listing",
    "ProductCluster",
    "cluster_block",
    "cluster_listings",
    "tokenize",
]
