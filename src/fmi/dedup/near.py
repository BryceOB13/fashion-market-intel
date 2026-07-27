"""Similarity-based duplicate detection: same garment, and relisting chains.

The two duplicate classes here cannot be decided from an id, so neither is
ever decided silently:

3. SAME GARMENT, DIFFERENT LISTING (dup_class 'same_garment'). Two
   genuinely distinct listings that offer the same physical or catalog
   item, within one source or ACROSS sources. Detection is
   blocking-plus-scoring so it scales with the Poshmark-scale intake this
   warehouse is built for: candidates are bucketed on (normalized brand,
   category, size_normalized) so every comparison happens inside a small
   bucket, and only in-bucket pairs are scored. The work is linear in the
   number of blocks times the square of a small bounded block, not
   quadratic in the corpus; NearDupResult.comparisons exposes the count so
   the property is testable rather than asserted in prose.

   Scoring is cheap and deterministic: token Jaccard over a normalized
   title, character trigram similarity, price proximity inside a tolerance,
   and SKU or style-code equality as a strong signal. Output is CANDIDATE
   pairs with a bounded confidence and the evidence that produced them.
   Nothing is merged. A pair at or above the documented auto-link
   threshold, and carrying a second signal, may be auto-linked; everything
   else stays a candidate for human review. This mirrors how the workbook
   treats collection attribution (fmi.linking.collection_attribution):
   retain multiple candidates, require evidence, leave ambiguity to human
   QA (Collection Standard step 16).

4. RELISTING CHAIN (dup_class 'relisting_chain'). One item disappearing
   and reappearing over time: the same seller, a near-identical title, a
   similar ask, and active windows that do not overlap. Chains are
   reported with the explicit, unavoidable statement that a relisting is
   NOT a sale. The workbook forbids deriving a sale from an ask, a status
   label or a delisting, so a predecessor that actually sold (a sold status
   or a sale_events row) ENDS its chain instead of continuing it.

Every threshold is a named field on NearDupParams or RelistingParams with
a documented meaning. NearDupParams validates on construction that its
cheap pre-filter can never skip a pair that could have reached the
candidate threshold, so the efficiency short-circuit cannot quietly cost
recall.

Pure DuckDB SQL plus the standard library: no scikit-learn, no rapidfuzz,
no embeddings.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence

from fmi.dedup.exact import (
    DEDUP_VERSION,
    DUP_CLASS_RELISTING_CHAIN,
    DUP_CLASS_SAME_GARMENT,
    DedupeReport,
    DuplicateRow,
    as_of_timestamp,
    ensure_duplicates_table,
    fetch_rows,
    fold_key,
    fold_text,
    load_sql,
    stable_group_id,
    write_duplicate_rows,
)

# decided_by for the one machine decision this module is allowed to make.
# Candidates below the auto-link threshold carry decided_by NULL, which is
# what keeps them out of any supply exclusion until a human accepts them.
DECIDED_BY_SAME_GARMENT_AUTO = f"dedup.near.same_garment_auto_link@{DEDUP_VERSION}"
DECIDED_BY_RELISTING_CHAIN = f"dedup.near.relisting_chain@{DEDUP_VERSION}"

# Sentinel for a missing attribute inside a blocking key. Folding can never
# produce it, so "brand unknown" cannot collide with a brand named "*".
MISSING = "*"

# Statuses a near-duplicate sweep looks at by default. The question this
# package answers is "flag the duplicates among the ACTIVE listings", so
# the default candidate set is active supply.
DEFAULT_CANDIDATE_STATUSES: tuple[str, ...] = ("active",)

# Title tokens that describe the transaction rather than the garment. They
# are dropped before token comparison because two listings of the same item
# should not look similar merely because both say "free shipping", and two
# different items should not look similar because both say "excellent
# condition".
TITLE_NOISE_TOKENS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "authentic",
        "bnwt",
        "brand",
        "condition",
        "euc",
        "for",
        "free",
        "htf",
        "in",
        "like",
        "mens",
        "new",
        "nwot",
        "nwt",
        "of",
        "or",
        "price",
        "rare",
        "ship",
        "shipping",
        "size",
        "sz",
        "the",
        "to",
        "used",
        "vgc",
        "with",
        "womens",
    }
)

# Length of the character n-grams used for the fuzzy string component.
TRIGRAM_SIZE = 3

NOT_A_SALE_NOTE = (
    "A relisting chain is a supply-side identity fact only. A listing that "
    "disappears and reappears is NOT evidence of a sale: the workbook forbids "
    "deriving a sale or a sold price from an ask, a status label or a "
    "delisting. Sales come only from explicit sale_events rows or a "
    "source-supported sold status, and a predecessor that actually sold ends "
    "its chain rather than continuing it."
)

NEVER_MERGED_NOTE = (
    "Candidate pair, not a merge. Both listings remain in resale_listings "
    "with their own evidence; this row only flags the later-observed member "
    "so a supply count can choose to count the pair once."
)


# --- parameters ------------------------------------------------------------


@dataclass(frozen=True)
class NearDupParams:
    """Named thresholds for same-garment detection (duplicate class 3).

    weight_* are the relative weights of the three graded similarity
    components. They are renormalized over whichever components are
    available for a pair, so a listing with no price is not penalised for
    the missing field (the workbook rule is that a missing field stays
    missing and is never guessed).

    token_jaccard_floor is a cheap pre-filter only: a pair below it is not
    scored at all. __post_init__ proves the filter is safe, that is, that
    even a pair at the floor with a perfect trigram and a perfect price
    match could not reach candidate_threshold. Raising the floor above that
    bound is a recall bug and is rejected loudly.

    trigram_floor is not a filter. It is the second-signal requirement for
    an automatic link: a pair may only be auto-linked without an id-level
    signal when its trigram similarity also clears this floor.

    price_tolerance_ratio is the relative price gap at which the price
    component reaches zero; inside it the component decays linearly from 1.

    candidate_threshold is the score at which a pair is worth a human's
    attention. auto_link_threshold is the documented high threshold at
    which a pair may be linked by machine; between the two a pair stays a
    candidate with decided_by NULL.

    block_overflow_size and overflow_subblock_tokens bound the work inside
    one bucket: a bucket larger than block_overflow_size is subdivided on
    the alphabetically first overflow_subblock_tokens title tokens, which
    keeps a pathological bucket (a huge single-brand block) from turning
    the sweep quadratic. max_comparisons is the absolute circuit breaker;
    hitting it truncates the sweep and records a note rather than running
    for hours.
    """

    weight_title_jaccard: float = 0.50
    weight_title_trigram: float = 0.30
    weight_price_proximity: float = 0.20
    token_jaccard_floor: float = 0.20
    trigram_floor: float = 0.45
    price_tolerance_ratio: float = 0.20
    candidate_threshold: float = 0.62
    auto_link_threshold: float = 0.92
    sku_match_confidence: float = 0.98
    product_id_match_confidence: float = 0.95
    drop_brand_tokens: bool = True
    block_overflow_size: int = 200
    overflow_subblock_tokens: int = 1
    max_comparisons: int = 5_000_000

    def __post_init__(self) -> None:
        weights = (
            self.weight_title_jaccard,
            self.weight_title_trigram,
            self.weight_price_proximity,
        )
        total = sum(weights)
        if total <= 0 or min(weights) < 0:
            raise ValueError("component weights must be non-negative and sum above 0")
        for name, value in (
            ("token_jaccard_floor", self.token_jaccard_floor),
            ("trigram_floor", self.trigram_floor),
            ("price_tolerance_ratio", self.price_tolerance_ratio),
            ("candidate_threshold", self.candidate_threshold),
            ("auto_link_threshold", self.auto_link_threshold),
        ):
            if not 0.0 <= value <= 1.0:
                raise ValueError(f"{name} must be within 0..1, got {value!r}")
        if self.auto_link_threshold < self.candidate_threshold:
            raise ValueError(
                "auto_link_threshold must be at or above candidate_threshold"
            )
        # Safety of the cheap pre-filter: the best score a pair below the
        # Jaccard floor could possibly reach, with every other component
        # perfect, must stay under candidate_threshold.
        best_skipped = (
            self.weight_title_jaccard * self.token_jaccard_floor
            + self.weight_title_trigram
            + self.weight_price_proximity
        ) / total
        if best_skipped >= self.candidate_threshold:
            raise ValueError(
                "token_jaccard_floor is too high to be a safe pre-filter: a pair "
                f"at the floor could still score {best_skipped:.4f}, at or above "
                f"candidate_threshold {self.candidate_threshold}. Lower the floor "
                "or raise the threshold."
            )
        if self.block_overflow_size < 2:
            raise ValueError("block_overflow_size must be at least 2")
        if self.overflow_subblock_tokens < 1:
            raise ValueError("overflow_subblock_tokens must be at least 1")
        if self.max_comparisons < 1:
            raise ValueError("max_comparisons must be at least 1")


DEFAULT_NEAR_PARAMS = NearDupParams()


@dataclass(frozen=True)
class RelistingParams:
    """Named thresholds for relisting-chain detection (duplicate class 4).

    A link from an earlier listing to a later one requires, all of them:
    the same source; the same seller when require_seller_match is set; the
    same normalized size when require_size_match is set and both sizes are
    known; title similarity at or above title_similarity_floor; asks within
    price_tolerance_ratio when both asks are comparable; active windows that
    do not overlap, separated by at least min_gap_days and at most
    max_gap_days; and a predecessor that did NOT sell.

    terminal_statuses_ending_chain lists the statuses that end a chain
    instead of continuing it. 'sold' is there because a sold listing is a
    sale, and the successor is then a different unit of supply, not the
    same item returning.

    max_forward_scan bounds how far ahead of a listing the builder looks
    for its successor inside one seller's timeline, which keeps chain
    building linear rather than quadratic for a seller with thousands of
    listings.
    """

    title_similarity_floor: float = 0.85
    price_tolerance_ratio: float = 0.30
    min_gap_days: float = 0.0
    max_gap_days: float = 365.0
    require_seller_match: bool = True
    require_size_match: bool = True
    terminal_statuses_ending_chain: tuple[str, ...] = ("sold",)
    max_forward_scan: int = 25

    def __post_init__(self) -> None:
        for name, value in (
            ("title_similarity_floor", self.title_similarity_floor),
            ("price_tolerance_ratio", self.price_tolerance_ratio),
        ):
            if not 0.0 <= value <= 1.0:
                raise ValueError(f"{name} must be within 0..1, got {value!r}")
        if self.min_gap_days < 0 or self.max_gap_days < self.min_gap_days:
            raise ValueError("gap bounds must satisfy 0 <= min_gap_days <= max_gap_days")
        if self.max_forward_scan < 1:
            raise ValueError("max_forward_scan must be at least 1")


DEFAULT_RELISTING_PARAMS = RelistingParams()


# --- cheap deterministic similarity ---------------------------------------


def normalize_title(text: Any) -> str:
    """Folded title text: casefolded, accent-stripped, single-spaced."""
    return fold_text(text)


def title_tokens(
    text: Any,
    brand: Any = None,
    noise_tokens: Iterable[str] = TITLE_NOISE_TOKENS,
) -> frozenset[str]:
    """Discriminating tokens of a title.

    Noise tokens are dropped, and so are the brand's own tokens when a
    brand is given: brand is part of the blocking key, so inside a block it
    carries no information and would inflate every in-block pair equally.
    """
    drop = {token for token in noise_tokens}
    if brand:
        drop |= set(normalize_title(brand).split())
    return frozenset(
        token for token in normalize_title(text).split() if token and token not in drop
    )


def token_jaccard(left: Iterable[str], right: Iterable[str]) -> float:
    """Jaccard index of two token sets. Empty against anything is 0.0."""
    left_set, right_set = frozenset(left), frozenset(right)
    if not left_set or not right_set:
        return 0.0
    union = left_set | right_set
    return len(left_set & right_set) / len(union)


def trigrams(text: Any, size: int = TRIGRAM_SIZE) -> frozenset[str]:
    """Character n-grams of a normalized string, padded at both ends.

    Padding makes the first and last characters count, so "ramones" and
    "amone" are not treated as sharing their whole boundary.
    """
    normalized = normalize_title(text)
    if not normalized:
        return frozenset()
    padded = " " * (size - 1) + normalized + " " * (size - 1)
    return frozenset(
        padded[i : i + size] for i in range(len(padded) - size + 1)
    )


def trigram_similarity(left: Any, right: Any, size: int = TRIGRAM_SIZE) -> float:
    """Jaccard index over character trigram sets of two strings."""
    left_set, right_set = trigrams(left, size), trigrams(right, size)
    if not left_set or not right_set:
        return 0.0
    return len(left_set & right_set) / len(left_set | right_set)


def price_proximity(
    left_price: Any,
    right_price: Any,
    tolerance_ratio: float,
    left_currency: Any = None,
    right_currency: Any = None,
    same_source: bool = False,
) -> float | None:
    """Graded price agreement, or None when the prices are not comparable.

    Returns 1.0 for identical prices, decaying linearly to 0.0 at a
    relative gap of tolerance_ratio and staying 0.0 beyond it. A price gap
    beyond tolerance lowers the score; it never vetoes a pair on its own,
    because a seller can reprice the same garment freely.

    None (component unavailable) is returned when either price is missing
    or non-positive, or when the two prices are not in a comparable
    currency. Two known currencies must be equal. Two unknown currencies
    are assumed comparable only inside one source, which is the only place
    that assumption is safe; a cross-source pair with unknown currencies is
    left uncompared rather than converted, since no FX rate is available
    here and a guessed conversion would be a fabricated value.
    """
    try:
        left = float(left_price)
        right = float(right_price)
    except (TypeError, ValueError):
        return None
    if left <= 0 or right <= 0:
        return None
    left_ccy = str(left_currency).upper() if left_currency else None
    right_ccy = str(right_currency).upper() if right_currency else None
    if left_ccy and right_ccy:
        if left_ccy != right_ccy:
            return None
    elif not (left_ccy is None and right_ccy is None and same_source):
        return None
    if tolerance_ratio <= 0:
        return 1.0 if left == right else 0.0
    ratio = abs(left - right) / max(left, right)
    if ratio >= tolerance_ratio:
        return 0.0
    return 1.0 - ratio / tolerance_ratio


def blocking_key(
    brand: Any,
    category: Any,
    size_normalized: Any,
) -> str:
    """Bucket key for candidate generation: brand, category, size.

    Two listings are only ever compared inside one bucket, which is what
    makes the sweep linear in the corpus for a realistic key distribution.
    A missing attribute folds to MISSING rather than being dropped, so
    listings with unknown brands bucket together instead of matching
    everything.

    The key deliberately excludes source, so the same garment listed on two
    marketplaces lands in one bucket and cross-source duplicates are found.
    """
    parts = [
        fold_key(brand) or MISSING,
        fold_key(category) or MISSING,
        fold_key(size_normalized) or MISSING,
    ]
    return "|".join(parts)


# --- pair scoring ----------------------------------------------------------


@dataclass(frozen=True)
class PairScore:
    """Score of one candidate pair with the evidence that produced it."""

    score: float
    components: dict[str, float | None]
    evidence: tuple[str, ...]
    strong_signal: str | None = None

    @property
    def has_strong_signal(self) -> bool:
        return self.strong_signal is not None


def _get(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, Mapping):
        return row.get(key, default)
    return getattr(row, key, default)


@dataclass(frozen=True)
class RowFeatures:
    """Everything about ONE row that pair comparison needs, computed once.

    The pair loops in find_near_duplicates are O(k^2) inside each block
    (k bounded by block_overflow_size), and before this structure existed
    every comparison re-ran title normalization, tokenization and trigram
    extraction on both rows -- the featureization cost was quadratic even
    though the features are a property of a single row. Computing them once
    per row makes featureization O(n) and leaves the pair loop with set
    intersections only.

    base_tokens deliberately keeps the brand tokens: which brand gets
    dropped is a PAIR decision (the left row's brand, falling back to the
    right's), so the drop is a set difference at pair time rather than a
    baked-in choice that would change scores. brand_tokens/has_brand carry
    exactly what that pair-time decision needs. Noise tokens ARE dropped
    here, because subtracting the brand from noise-free tokens equals the
    original noise-plus-brand filter: removing elements a set does not
    contain is a no-op.
    """

    base_tokens: frozenset[str]  # title tokens minus noise; brand kept
    brand_tokens: frozenset[str]  # this row's own brand, normalized and split
    has_brand: bool  # raw-value truthiness, mirroring `left or right`
    trigram_set: frozenset[str]
    sku_fold: str
    product_fold: str
    source_fold: str


def compute_row_features(row: Any) -> RowFeatures:
    """Build the per-row comparison features. The only featureization site.

    cheap_reject, score_pair, the sub-blocking of oversized buckets and the
    cross-source flag all read from the result, so a call-count spy on this
    function (or on title_tokens/trigrams, which nothing else in the sweep
    calls) can prove featureization stays linear in the row count.
    """
    brand = _get(row, "brand")
    title = _get(row, "item_name")
    return RowFeatures(
        base_tokens=title_tokens(title),
        brand_tokens=(
            frozenset(normalize_title(brand).split()) if brand else frozenset()
        ),
        has_brand=bool(brand),
        trigram_set=trigrams(title),
        sku_fold=fold_key(_get(row, "sku_style_code")),
        product_fold=fold_key(_get(row, "product_id")),
        source_fold=fold_key(_get(row, "source")),
    )


def _pair_token_sets(
    left: RowFeatures, right: RowFeatures, params: NearDupParams
) -> tuple[frozenset[str], frozenset[str]]:
    """Both sides' discriminating tokens under the pair's brand choice.

    Reproduces the original per-pair call exactly: the dropped brand is the
    left row's when it has one, otherwise the right's, and no drop happens
    when params.drop_brand_tokens is off or neither row carries a brand.
    """
    if not params.drop_brand_tokens:
        return left.base_tokens, right.base_tokens
    drop = left.brand_tokens if left.has_brand else right.brand_tokens
    if not drop:
        return left.base_tokens, right.base_tokens
    return left.base_tokens - drop, right.base_tokens - drop


def _strong_id_signal(
    left: RowFeatures, right: RowFeatures, params: NearDupParams
) -> tuple[str | None, float]:
    """Id-level agreement that alone makes two listings the same garment.

    A shared SKU or manufacturer style code is the strongest evidence
    available without images, and fmi.linking.entity_resolution already
    treats it as an exact key. A shared native product_id is nearly as
    strong but only inside one source, because product id spaces are not
    comparable across marketplaces. Reads precomputed folds so the check
    costs two string comparisons per pair instead of six fold_key calls.
    """
    if left.sku_fold and left.sku_fold == right.sku_fold:
        return f"sku_style_code_equal:{left.sku_fold}", params.sku_match_confidence
    if (
        left.source_fold == right.source_fold
        and left.product_fold
        and left.product_fold == right.product_fold
    ):
        return (
            f"product_id_equal:{left.product_fold}",
            params.product_id_match_confidence,
        )
    return None, 0.0


def cheap_reject(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
    params: NearDupParams = DEFAULT_NEAR_PARAMS,
    *,
    left_features: RowFeatures | None = None,
    right_features: RowFeatures | None = None,
) -> bool:
    """True when a pair is not worth scoring.

    The only filter is the token Jaccard floor, and NearDupParams proves on
    construction that a pair below the floor could not have reached
    candidate_threshold even with a perfect trigram and price match. A pair
    with an id-level signal is never rejected.

    left_features/right_features are an optimization handle for callers
    that compare one row many times (the sweep's pair loops): pass the
    RowFeatures of the SAME rows and no featureization happens here.
    Omitted, they are derived on the spot, so the two call shapes score
    identically; features computed from different rows are a caller bug
    this function cannot detect without redoing the work it exists to skip.
    """
    if left_features is None:
        left_features = compute_row_features(left)
    if right_features is None:
        right_features = compute_row_features(right)
    strong, _ = _strong_id_signal(left_features, right_features, params)
    if strong is not None:
        return False
    left_tokens, right_tokens = _pair_token_sets(left_features, right_features, params)
    return token_jaccard(left_tokens, right_tokens) < params.token_jaccard_floor


def score_pair(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
    params: NearDupParams = DEFAULT_NEAR_PARAMS,
    *,
    left_features: RowFeatures | None = None,
    right_features: RowFeatures | None = None,
) -> PairScore:
    """Score two listings as the same garment. Always computes everything.

    The score is a weighted mean of the available graded components (token
    Jaccard over the discriminating title tokens, character trigram
    similarity over the whole normalized title, price proximity), with the
    weights renormalized over what is available so a missing price does not
    look like a disagreement.

    An id-level signal (shared SKU or style code, or a shared product id
    inside one source) raises the score to that signal's floor: the strings
    may differ freely once the codes agree.

    The result is a bounded, explainable, versioned score, not a fitted
    posterior probability. It is treated as a confidence for triage, and
    human QA resolves everything between the candidate and auto-link
    thresholds.

    left_features/right_features carry the same contract as in
    cheap_reject: precomputed features of the SAME rows skip
    featureization, omitted features are derived here, and either shape
    produces an identical PairScore.
    """
    if left_features is None:
        left_features = compute_row_features(left)
    if right_features is None:
        right_features = compute_row_features(right)
    left_tokens, right_tokens = _pair_token_sets(left_features, right_features, params)
    jaccard = token_jaccard(left_tokens, right_tokens)
    # token_jaccard IS trigram_similarity once the sets exist: both are a
    # plain Jaccard with empty-set-means-0.0. Reusing it keeps one identity.
    trigram = token_jaccard(left_features.trigram_set, right_features.trigram_set)
    same_source = left_features.source_fold == right_features.source_fold
    price = price_proximity(
        _get(left, "asking_price"),
        _get(right, "asking_price"),
        params.price_tolerance_ratio,
        _get(left, "currency"),
        _get(right, "currency"),
        same_source=same_source,
    )

    weighted = [
        (params.weight_title_jaccard, jaccard),
        (params.weight_title_trigram, trigram),
        (params.weight_price_proximity, price),
    ]
    available = [(weight, value) for weight, value in weighted if value is not None]
    total_weight = sum(weight for weight, _ in available)
    score = (
        sum(weight * value for weight, value in available) / total_weight
        if total_weight > 0
        else 0.0
    )

    evidence: list[str] = [
        f"title_token_jaccard={jaccard:.4f}",
        f"title_trigram_similarity={trigram:.4f}",
    ]
    if price is None:
        evidence.append("price_proximity=unavailable")
    else:
        evidence.append(f"price_proximity={price:.4f}")
    evidence.append("cross_source" if not same_source else "same_source")
    if left_tokens & right_tokens:
        evidence.append(
            "shared_title_tokens=" + ",".join(sorted(left_tokens & right_tokens))
        )

    strong, floor = _strong_id_signal(left_features, right_features, params)
    if strong is not None:
        evidence.append(strong)
        score = max(score, floor)

    return PairScore(
        score=round(min(1.0, max(0.0, score)), 6),
        components={
            "title_token_jaccard": round(jaccard, 6),
            "title_trigram_similarity": round(trigram, 6),
            "price_proximity": None if price is None else round(price, 6),
        },
        evidence=tuple(evidence),
        strong_signal=strong,
    )


# --- class 3: same garment, different listing -----------------------------


@dataclass(frozen=True)
class NearDupPair:
    """One candidate same-garment pair, ordered canonically."""

    block_key: str
    canonical_source: str
    canonical_listing_id: str
    duplicate_source: str
    duplicate_listing_id: str
    score: float
    components: dict[str, float | None]
    evidence: tuple[str, ...]
    cross_source: bool
    auto_linked: bool

    @property
    def members(self) -> tuple[str, str]:
        return (
            f"{self.canonical_source}:{self.canonical_listing_id}",
            f"{self.duplicate_source}:{self.duplicate_listing_id}",
        )

    @property
    def group_id(self) -> str:
        return stable_group_id(
            "|".join([DUP_CLASS_SAME_GARMENT, *sorted(self.members)])
        )


@dataclass
class NearDupResult:
    """Outcome of one same-garment sweep, including the work it did."""

    pairs: list[NearDupPair] = field(default_factory=list)
    scanned: int = 0
    blocks: int = 0
    comparisons: int = 0
    scored: int = 0
    largest_block: int = 0
    subdivided_blocks: int = 0
    truncated: bool = False
    notes: list[str] = field(default_factory=list)

    @property
    def auto_linked_pairs(self) -> list[NearDupPair]:
        return [pair for pair in self.pairs if pair.auto_linked]

    @property
    def review_pairs(self) -> list[NearDupPair]:
        return [pair for pair in self.pairs if not pair.auto_linked]


def _canonical_first(
    left: Mapping[str, Any], right: Mapping[str, Any]
) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    """Order a pair: earliest first observation wins, then source and id.

    The earlier-observed listing is the one a supply count keeps, so the
    later arrival is the row that gets flagged. Deterministic ordering
    matters because group_id is derived from the member keys.
    """

    def key(row: Mapping[str, Any]) -> tuple[Any, ...]:
        first_observed = _get(row, "first_observed_at")
        return (
            first_observed is None,
            first_observed or datetime.max.replace(tzinfo=timezone.utc),
            str(_get(row, "source")),
            str(_get(row, "listing_id")),
        )

    return (left, right) if key(left) <= key(right) else (right, left)


def _subblock_key(features: RowFeatures, token_count: int) -> str:
    """Sub-bucket label for an oversized block.

    The alphabetically first token_count discriminating title tokens. Sorted
    rather than positional so word order does not split a bucket, and
    alphabetical rather than hashed so the split is reproducible and
    explainable. Reads the precomputed features (base tokens minus the
    row's own brand, exactly what title_tokens(title, brand) produced) so
    subdividing a block never re-tokenizes its members.
    """
    tokens = sorted(features.base_tokens - features.brand_tokens)
    return "|".join(tokens[:token_count]) if tokens else MISSING


def find_near_duplicates(
    conn: Any,
    as_of: Any = None,
    params: NearDupParams = DEFAULT_NEAR_PARAMS,
    statuses: Sequence[str] = DEFAULT_CANDIDATE_STATUSES,
    exclude_platform_duplicates: bool = True,
) -> NearDupResult:
    """Find candidate same-garment pairs by blocking and then scoring.

    Candidates come from sql/near_dup_candidates.sql, point-in-time bounded
    at as_of. They are bucketed on blocking_key (brand, category, size,
    deliberately not source) and only in-bucket pairs are considered, so
    comparisons stay proportional to the blocks rather than to the square
    of the corpus. Oversized buckets are subdivided; the absolute
    comparison budget is params.max_comparisons.

    Returns candidate pairs. Nothing is written and nothing is merged;
    persist_near_duplicates writes the flags.
    """
    ensure_duplicates_table(conn)
    cutoff = as_of_timestamp(as_of)
    rows = fetch_rows(
        conn,
        load_sql("near_dup_candidates"),
        {
            "as_of": cutoff.isoformat(),
            "statuses": list(statuses),
            "exclude_platform_duplicates": bool(exclude_platform_duplicates),
        },
    )

    # Featureization happens HERE, once per row, never inside the pair
    # loops below: the loops are O(k^2) per block and re-deriving token and
    # trigram sets per comparison made the featureization cost quadratic
    # too. The features ride next to their row so a pair hands both to
    # cheap_reject/score_pair and the loop body is set arithmetic only.
    blocks: dict[str, list[tuple[dict[str, Any], RowFeatures]]] = {}
    for row in rows:
        key = blocking_key(
            row.get("brand"), row.get("category"), row.get("size_normalized")
        )
        blocks.setdefault(key, []).append((row, compute_row_features(row)))

    result = NearDupResult(scanned=len(rows), blocks=len(blocks))
    for block_key in sorted(blocks):
        members = blocks[block_key]
        result.largest_block = max(result.largest_block, len(members))
        if len(members) > params.block_overflow_size:
            groups: dict[str, list[tuple[dict[str, Any], RowFeatures]]] = {}
            for member in members:
                groups.setdefault(
                    _subblock_key(member[1], params.overflow_subblock_tokens), []
                ).append(member)
            subblocks = [groups[key] for key in sorted(groups)]
            result.subdivided_blocks += 1
            result.notes.append(
                f"block {block_key!r} held {len(members)} listings, above "
                f"block_overflow_size={params.block_overflow_size}; subdivided into "
                f"{len(subblocks)} sub-blocks on the first "
                f"{params.overflow_subblock_tokens} title token(s)"
            )
        else:
            subblocks = [members]

        for group in subblocks:
            for i in range(len(group)):
                for j in range(i + 1, len(group)):
                    if result.comparisons >= params.max_comparisons:
                        result.truncated = True
                        result.notes.append(
                            "comparison budget max_comparisons="
                            f"{params.max_comparisons} exhausted; sweep truncated"
                        )
                        return result
                    result.comparisons += 1
                    (left, left_feat), (right, right_feat) = group[i], group[j]
                    if cheap_reject(
                        left,
                        right,
                        params,
                        left_features=left_feat,
                        right_features=right_feat,
                    ):
                        continue
                    result.scored += 1
                    scored = score_pair(
                        left,
                        right,
                        params,
                        left_features=left_feat,
                        right_features=right_feat,
                    )
                    if scored.score < params.candidate_threshold:
                        continue
                    canonical, duplicate = _canonical_first(left, right)
                    # Auto-link needs the high score AND a second signal:
                    # either id-level agreement or a trigram similarity
                    # clearing trigram_floor. A high score built on token
                    # overlap alone stays a candidate for review.
                    trigram = scored.components["title_trigram_similarity"] or 0.0
                    second_signal = (
                        scored.has_strong_signal or trigram >= params.trigram_floor
                    )
                    auto_linked = (
                        scored.score >= params.auto_link_threshold and second_signal
                    )
                    result.pairs.append(
                        NearDupPair(
                            block_key=block_key,
                            canonical_source=str(canonical["source"]),
                            canonical_listing_id=str(canonical["listing_id"]),
                            duplicate_source=str(duplicate["source"]),
                            duplicate_listing_id=str(duplicate["listing_id"]),
                            score=scored.score,
                            components=dict(scored.components),
                            evidence=scored.evidence,
                            cross_source=left_feat.source_fold
                            != right_feat.source_fold,
                            auto_linked=auto_linked,
                        )
                    )
    return result


def persist_near_duplicates(
    conn: Any,
    result: NearDupResult,
    params: NearDupParams = DEFAULT_NEAR_PARAMS,
    replace: bool = True,
) -> DedupeReport:
    """Write same-garment pairs as flags. Never merges, never deletes.

    One row per pair, naming the later-observed member as the duplicate and
    the earlier one as the canonical survivor inside evidence_json. Pairs at
    or above params.auto_link_threshold (with a second signal) carry a
    machine decided_by; everything else carries decided_by NULL, which
    keeps it out of any supply exclusion until a human accepts it
    (Collection Standard step 16, human QA for ambiguous records).
    """
    decided_at = datetime.now(timezone.utc)
    flags: list[DuplicateRow] = []
    for pair in result.pairs:
        flags.append(
            DuplicateRow(
                group_id=pair.group_id,
                source=pair.duplicate_source,
                listing_id=pair.duplicate_listing_id,
                dup_class=DUP_CLASS_SAME_GARMENT,
                confidence=pair.score,
                evidence={
                    "reason": "similarity_score",
                    "block_key": pair.block_key,
                    "members": list(pair.members),
                    "canonical_member": pair.members[0],
                    "duplicate_member": pair.members[1],
                    "cross_source": pair.cross_source,
                    "components": pair.components,
                    "signals": list(pair.evidence),
                    "score": pair.score,
                    "thresholds": {
                        "candidate_threshold": params.candidate_threshold,
                        "auto_link_threshold": params.auto_link_threshold,
                        "token_jaccard_floor": params.token_jaccard_floor,
                        "trigram_floor": params.trigram_floor,
                        "price_tolerance_ratio": params.price_tolerance_ratio,
                    },
                    "auto_linked": pair.auto_linked,
                    "dedup_version": DEDUP_VERSION,
                    "note": NEVER_MERGED_NOTE,
                },
                decided_by=DECIDED_BY_SAME_GARMENT_AUTO if pair.auto_linked else None,
                decided_at=decided_at if pair.auto_linked else None,
            )
        )
    report = DedupeReport(
        dup_class=DUP_CLASS_SAME_GARMENT,
        scanned=result.scanned,
        groups=len({row.group_id for row in flags}),
        flagged=len(flags),
        kept=len({row.evidence["canonical_member"] for row in flags}),
        comparisons=result.comparisons,
        notes=list(result.notes),
        rows=flags,
    )
    report.persisted = write_duplicate_rows(
        conn,
        flags,
        replace_classes=[DUP_CLASS_SAME_GARMENT] if replace else [],
    )
    return report


# --- class 4: relisting chain ---------------------------------------------


@dataclass(frozen=True)
class RelistingLink:
    """One predecessor-to-successor link inside a relisting chain."""

    predecessor: str
    successor: str
    gap_days: float
    title_similarity: float
    price_ratio: float | None
    evidence: tuple[str, ...]
    score: float


@dataclass(frozen=True)
class RelistingChain:
    """One item relisted over time: two or more listings, in order.

    is_sale_evidence is False and immutable. A chain says a seller took a
    listing down and put it back up; it says nothing whatsoever about a
    sale, and the builder refuses to link past a listing that did sell.
    """

    chain_id: str
    source: str
    seller_id: str | None
    members: tuple[str, ...]
    links: tuple[RelistingLink, ...]
    is_sale_evidence: bool = False
    note: str = NOT_A_SALE_NOTE

    @property
    def confidence(self) -> float:
        """The weakest link in the chain."""
        return min((link.score for link in self.links), default=0.0)


def _row_key(row: Mapping[str, Any]) -> str:
    return f"{row['source']}:{row['listing_id']}"


def _predecessor_sold(row: Mapping[str, Any], params: RelistingParams) -> str | None:
    """Reason this listing ends a chain instead of continuing it, or None."""
    if int(row.get("sale_event_count") or 0) > 0:
        return "predecessor_has_sale_event"
    if int(row.get("sold_status_count") or 0) > 0:
        return "predecessor_observed_sold"
    terminal = row.get("terminal_status")
    if terminal and str(terminal) in params.terminal_statuses_ending_chain:
        return f"predecessor_terminal_status_{terminal}"
    return None


def _relisting_link(
    earlier: Mapping[str, Any],
    later: Mapping[str, Any],
    params: RelistingParams,
) -> RelistingLink | None:
    """Link two listings as one item relisted, or None with no link."""
    if _predecessor_sold(earlier, params) is not None:
        return None
    if params.require_seller_match:
        left_seller, right_seller = fold_key(earlier.get("seller_id")), fold_key(
            later.get("seller_id")
        )
        if not left_seller or left_seller != right_seller:
            return None
    if params.require_size_match:
        left_size, right_size = fold_key(earlier.get("size_normalized")), fold_key(
            later.get("size_normalized")
        )
        if left_size and right_size and left_size != right_size:
            return None

    last_active = earlier.get("last_active_at")
    first_active = later.get("first_active_at")
    if last_active is None or first_active is None:
        return None
    if first_active <= last_active + timedelta(days=params.min_gap_days):
        return None
    gap = first_active - last_active
    gap_days = gap.total_seconds() / 86400.0
    if gap_days > params.max_gap_days:
        return None

    brand = earlier.get("brand") or later.get("brand")
    similarity = max(
        token_jaccard(
            title_tokens(earlier.get("item_name"), brand),
            title_tokens(later.get("item_name"), brand),
        ),
        trigram_similarity(earlier.get("item_name"), later.get("item_name")),
    )
    if similarity < params.title_similarity_floor:
        return None

    left_price = earlier.get("active_asking_price")
    right_price = later.get("active_asking_price")
    price_ratio: float | None = None
    evidence = [
        f"non_overlapping_active_windows gap_days={gap_days:.4f}",
        f"title_similarity={similarity:.4f}",
        f"predecessor_terminal_status={earlier.get('terminal_status')}",
        "predecessor_not_sold",
    ]
    if left_price is not None and right_price is not None:
        try:
            left_value, right_value = float(left_price), float(right_price)
        except (TypeError, ValueError):
            left_value = right_value = 0.0
        if left_value > 0 and right_value > 0:
            price_ratio = abs(left_value - right_value) / max(left_value, right_value)
            if price_ratio > params.price_tolerance_ratio:
                return None
            evidence.append(f"ask_gap_ratio={price_ratio:.4f}")
    if price_ratio is None:
        evidence.append("ask_comparison=unavailable")

    # Chain confidence is the title agreement, tempered by how far the ask
    # moved inside the allowed tolerance. Deliberately conservative: a
    # chain is persisted for review, not accepted as a merge.
    price_factor = 1.0 if price_ratio is None else 1.0 - (
        price_ratio / params.price_tolerance_ratio
        if params.price_tolerance_ratio > 0
        else 0.0
    )
    score = round(min(1.0, max(0.0, 0.7 * similarity + 0.3 * price_factor)), 6)
    return RelistingLink(
        predecessor=_row_key(earlier),
        successor=_row_key(later),
        gap_days=round(gap_days, 6),
        title_similarity=round(similarity, 6),
        price_ratio=None if price_ratio is None else round(price_ratio, 6),
        evidence=tuple(evidence),
        score=score,
    )


def find_relisting_chains(
    conn: Any,
    as_of: Any = None,
    params: RelistingParams = DEFAULT_RELISTING_PARAMS,
) -> list[RelistingChain]:
    """Detect items that disappeared and came back (duplicate class 4).

    Listings are grouped by (source, seller) when require_seller_match is
    set, otherwise by (source, blocking key), so the forward scan for a
    successor stays inside a small timeline. Each listing takes at most one
    successor and each successor belongs to at most one chain, so the
    result is a set of disjoint chains ordered in time.

    A relisting is NOT a sale. Every chain carries is_sale_evidence False
    and NOT_A_SALE_NOTE, and a predecessor that sold (explicit sale_events
    row, an observed sold status, or a terminal status in
    params.terminal_statuses_ending_chain) is never linked forward.
    """
    cutoff = as_of_timestamp(as_of)
    rows = fetch_rows(
        conn, load_sql("relisting_windows"), {"as_of": cutoff.isoformat()}
    )

    timelines: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        if params.require_seller_match:
            seller = fold_key(row.get("seller_id"))
            if not seller:
                continue
            group_key = (str(row["source"]), seller)
        else:
            group_key = (
                str(row["source"]),
                blocking_key(
                    row.get("brand"), row.get("category"), row.get("size_normalized")
                ),
            )
        timelines.setdefault(group_key, []).append(row)

    chains: list[RelistingChain] = []
    for group_key in sorted(timelines):
        members = sorted(
            timelines[group_key],
            key=lambda r: (r["first_active_at"], str(r["listing_id"])),
        )
        by_key = {_row_key(row): row for row in members}
        successor: dict[str, RelistingLink] = {}
        taken: set[str] = set()
        for index, earlier in enumerate(members):
            earlier_key = _row_key(earlier)
            if earlier_key in successor:
                continue
            window = members[index + 1 : index + 1 + params.max_forward_scan]
            for later in window:
                later_key = _row_key(later)
                if later_key in taken:
                    continue
                link = _relisting_link(earlier, later, params)
                if link is None:
                    continue
                successor[earlier_key] = link
                taken.add(later_key)
                break

        heads = [
            _row_key(row)
            for row in members
            if _row_key(row) in successor and _row_key(row) not in taken
        ]
        for head in heads:
            ordered_keys = [head]
            links: list[RelistingLink] = []
            cursor = head
            while cursor in successor:
                link = successor[cursor]
                links.append(link)
                ordered_keys.append(link.successor)
                cursor = link.successor
            if len(ordered_keys) < 2:
                continue
            chains.append(
                RelistingChain(
                    chain_id=stable_group_id(
                        "|".join([DUP_CLASS_RELISTING_CHAIN, *ordered_keys])
                    ),
                    source=str(by_key[head]["source"]),
                    seller_id=by_key[head].get("seller_id"),
                    members=tuple(ordered_keys),
                    links=tuple(links),
                )
            )
    return chains


def persist_relisting_chains(
    conn: Any,
    chains: Sequence[RelistingChain],
    auto_decide: bool = False,
    replace: bool = True,
) -> DedupeReport:
    """Write relisting chains as flags on every member after the first.

    The first listing in a chain is the surviving identity of the item and
    is not flagged, so excluding the flagged rows counts the item once.

    auto_decide is False by default: a chain is inferred from timing and
    text, not from an id, so it is persisted as a candidate with decided_by
    NULL and stays inside every supply count until a human accepts it.
    Whatever the decision, the evidence records that the chain is not a
    sale.
    """
    decided_at = datetime.now(timezone.utc)
    flags: list[DuplicateRow] = []
    for chain in chains:
        for link in chain.links:
            source, _, listing_id = link.successor.partition(":")
            flags.append(
                DuplicateRow(
                    group_id=chain.chain_id,
                    source=source,
                    listing_id=listing_id,
                    dup_class=DUP_CLASS_RELISTING_CHAIN,
                    confidence=link.score,
                    evidence={
                        "reason": "relisting_chain",
                        "chain_members": list(chain.members),
                        "canonical_member": chain.members[0],
                        "predecessor": link.predecessor,
                        "successor": link.successor,
                        "seller_id": chain.seller_id,
                        "gap_days": link.gap_days,
                        "title_similarity": link.title_similarity,
                        "ask_gap_ratio": link.price_ratio,
                        "signals": list(link.evidence),
                        "is_sale_evidence": False,
                        "dedup_version": DEDUP_VERSION,
                        "note": chain.note,
                    },
                    decided_by=DECIDED_BY_RELISTING_CHAIN if auto_decide else None,
                    decided_at=decided_at if auto_decide else None,
                )
            )
    report = DedupeReport(
        dup_class=DUP_CLASS_RELISTING_CHAIN,
        scanned=sum(len(chain.members) for chain in chains),
        groups=len(chains),
        flagged=len(flags),
        kept=len(chains),
        notes=[NOT_A_SALE_NOTE],
        rows=flags,
    )
    report.persisted = write_duplicate_rows(
        conn,
        flags,
        replace_classes=[DUP_CLASS_RELISTING_CHAIN] if replace else [],
    )
    return report
