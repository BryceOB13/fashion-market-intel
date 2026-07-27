"""One concept is several markets. Segment before you measure.

WHY A SINGLE MEDIAN IS THE WRONG ANSWER

"Cargo pants" is not a market. On a resale marketplace the phrase covers a
luxury house cutting them at 900 dollars, a contemporary label at 250, and
a mass manufacturer at 45, all at once, and the same garment appears again
at a third of its price because it is thrashed rather than because the
market moved. A median across that mixture answers no question anybody
asked: it moves when the MIX changes even if every individual tier is
perfectly stable.

Worse, the mix changing IS usually the story. When cheap cargo pants flood
the listings while the luxury tier holds its price, a single median falls
and reads as "cargo pants are cooling" when what actually happened is
"cargo pants went mainstream at the bottom while the top stayed intact".
Those two readings imply opposite decisions for a manufacturer.

So this module segments first and measures second.

THE THREE AXES, KEPT SEPARATE ON PURPOSE

  price tier   value / mid / premium, cut from the concept's OWN price
               distribution. Relative by design: premium cargo pants are
               premium relative to cargo pants, not relative to handbags.
  condition    a separate dimension, never folded into price. A beaten
               archive piece is cheap for reasons that have nothing to do
               with the brand's market position, and mixing the two makes
               condition damage look like a price signal.
  saturation   how many listings sit in each cell, and how that share is
               moving. This is the supply side, and it is what tells you
               WHERE the flooding is happening rather than that an average
               drifted.

WHAT A CALLER GETS

A cell per (concept, price tier, condition band) carrying its own count,
median, share of the concept's listings, and the shift in that share. A
concept therefore yields several positions rather than one, and the caller
can say "premium tier holding, value tier saturating" instead of a single
misleading number.

Every cell reports its own n, and thin cells are flagged rather than
quietly averaged into a story.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from statistics import median
from typing import Iterable, Sequence

__all__ = [
    "DEFAULT_MIN_CELL",
    "DEFAULT_TIER_EDGES",
    "ConditionBand",
    "PriceTier",
    "SaturationShift",
    "SegmentCell",
    "condition_band",
    "segment_concept",
    "saturation_shift",
    "tier_boundaries",
]

# Quantile cuts for value / mid / premium within a concept.
DEFAULT_TIER_EDGES: tuple[float, float] = (0.33, 0.66)

# Below this a cell is reported but flagged; it is not a market level.
DEFAULT_MIN_CELL = 5


class PriceTier(str, Enum):
    VALUE = "value"
    MID = "mid"
    PREMIUM = "premium"
    UNKNOWN = "unknown"


class ConditionBand(str, Enum):
    """Coarse condition, deliberately few buckets.

    Source condition vocabularies differ per marketplace, so this folds
    them to three bands plus unknown. Unknown is never silently treated as
    good: it is its own band, because guessing condition upward inflates
    the apparent price of damaged goods.
    """

    NEW = "new"
    USED = "used"
    DAMAGED = "damaged"
    UNKNOWN = "unknown"


# Source-native condition strings folded to bands. Matched as substrings
# on a lowercased value, longest first so "not new" cannot match "new".
_CONDITION_MAP: tuple[tuple[str, ConditionBand], ...] = (
    ("new with tags", ConditionBand.NEW),
    ("new without tags", ConditionBand.NEW),
    ("is_new", ConditionBand.NEW),
    ("deadstock", ConditionBand.NEW),
    ("bnwt", ConditionBand.NEW),
    ("nwt", ConditionBand.NEW),
    ("brand new", ConditionBand.NEW),
    ("very good", ConditionBand.USED),
    ("gently used", ConditionBand.USED),
    ("is_gently_used", ConditionBand.USED),
    ("excellent", ConditionBand.USED),
    ("good condition", ConditionBand.USED),
    ("pre-owned", ConditionBand.USED),
    ("preowned", ConditionBand.USED),
    ("used", ConditionBand.USED),
    ("worn", ConditionBand.USED),
    ("fair", ConditionBand.DAMAGED),
    ("poor", ConditionBand.DAMAGED),
    ("distressed", ConditionBand.DAMAGED),
    ("damaged", ConditionBand.DAMAGED),
    ("thrashed", ConditionBand.DAMAGED),
    ("beat", ConditionBand.DAMAGED),
    ("as-is", ConditionBand.DAMAGED),
    ("as is", ConditionBand.DAMAGED),
    ("is_used", ConditionBand.USED),
)


def condition_band(raw: str | None) -> ConditionBand:
    """Fold a source condition string to a coarse band.

    Returns UNKNOWN for anything unrecognised rather than assuming the
    item is fine, because an unknown-condition item priced low is
    ambiguous and must not be read as a market signal.
    """
    if not raw:
        return ConditionBand.UNKNOWN
    text = str(raw).strip().lower()
    if not text:
        return ConditionBand.UNKNOWN
    for needle, band in _CONDITION_MAP:
        if needle in text:
            return band
    return ConditionBand.UNKNOWN


def tier_boundaries(
    prices: Sequence[float], tier_edges: tuple[float, float] = DEFAULT_TIER_EDGES
) -> tuple[float, float] | None:
    """The two price cuts that split this concept into three tiers.

    Cuts come from the concept's own distribution, so they adapt to the
    category instead of imposing absolute bands that would call every
    handbag premium and every t-shirt value. Returns None when there is
    not enough spread to cut meaningfully.

    Quantiles are taken over DISTINCT price levels, not over rows, and that
    choice is load-bearing. Row quantiles collapse precisely when they are
    needed most: 90 listings at 50 dollars and 10 at 900 puts both the 33rd
    and 66th row percentile at 50, so lo == hi, tiering fails, and the
    flood that motivated the measurement becomes invisible. Worse, row
    quantiles let the boundary drift with volume, so a wave of cheap stock
    silently redefines "value" downward and reports no change. Volume at a
    level is what saturation_shift measures; the boundary must stay put
    while it does.
    """
    lo_q, hi_q = tier_edges
    if not (0.0 < lo_q < hi_q < 1.0):
        raise ValueError(
            f"tier_edges must be increasing and inside (0,1); got {tier_edges}"
        )
    clean = sorted(float(p) for p in prices if p is not None and float(p) > 0)
    if len(clean) < 3:
        return None
    levels = sorted(set(clean))
    if len(levels) < 2:
        # Genuinely one price point: nothing to tier.
        return None

    def q(values: Sequence[float], frac: float) -> float:
        if len(values) == 1:
            return values[0]
        pos = frac * (len(values) - 1)
        low = int(pos)
        high = min(low + 1, len(values) - 1)
        return values[low] + (values[high] - values[low]) * (pos - low)

    lo, hi = q(levels, lo_q), q(levels, hi_q)
    if lo == hi:
        # Two adjacent levels can still be separated: cut between them so
        # the cheaper level is value and the dearer is premium.
        lo = hi = (levels[0] + levels[-1]) / 2.0
        if levels[0] == levels[-1]:
            return None
        return (levels[0], hi)
    return (lo, hi)


def _tier_of(price: float | None, cuts: tuple[float, float] | None) -> PriceTier:
    if price is None or cuts is None or price <= 0:
        return PriceTier.UNKNOWN
    lo, hi = cuts
    if price <= lo:
        return PriceTier.VALUE
    if price <= hi:
        return PriceTier.MID
    return PriceTier.PREMIUM


@dataclass
class SegmentCell:
    """One (concept, tier, condition) cell with its own evidence."""

    concept: str
    tier: PriceTier
    condition: ConditionBand
    count: int
    median_price: float | None
    share_of_concept: float
    low_sample: bool
    brands: tuple[str, ...] = ()

    def as_row(self) -> dict:
        return {
            "concept": self.concept,
            "tier": self.tier.value,
            "condition": self.condition.value,
            "count": self.count,
            "median_price": self.median_price,
            "share_of_concept": round(self.share_of_concept, 4),
            "low_sample": self.low_sample,
            "brands": list(self.brands),
        }


def segment_concept(
    listings: Iterable[tuple[float | None, str | None, str | None]],
    concept: str,
    *,
    tier_edges: tuple[float, float] = DEFAULT_TIER_EDGES,
    min_cell: int = DEFAULT_MIN_CELL,
) -> tuple[list[SegmentCell], tuple[float, float] | None]:
    """Split one concept's listings into price tier x condition cells.

    listings are (price, condition_raw, brand). Returns the cells plus the
    tier cuts used, so a caller can report the boundaries that produced
    the segmentation rather than treating them as hidden magic.
    """
    rows = list(listings)
    prices = [p for p, _c, _b in rows if p is not None and float(p) > 0]
    cuts = tier_boundaries(prices, tier_edges)

    buckets: dict[tuple[PriceTier, ConditionBand], list[tuple[float | None, str | None]]] = {}
    for price, cond_raw, brand in rows:
        tier = _tier_of(None if price is None else float(price), cuts)
        band = condition_band(cond_raw)
        buckets.setdefault((tier, band), []).append(
            (None if price is None else float(price), brand)
        )

    total = len(rows)
    cells: list[SegmentCell] = []
    for (tier, band), members in buckets.items():
        cell_prices = [p for p, _b in members if p is not None]
        brands = tuple(sorted({b for _p, b in members if b})[:6])
        cells.append(
            SegmentCell(
                concept=concept,
                tier=tier,
                condition=band,
                count=len(members),
                median_price=median(cell_prices) if cell_prices else None,
                share_of_concept=(len(members) / total) if total else 0.0,
                low_sample=len(members) < min_cell,
                brands=brands,
            )
        )
    order = {PriceTier.PREMIUM: 0, PriceTier.MID: 1, PriceTier.VALUE: 2, PriceTier.UNKNOWN: 3}
    cells.sort(key=lambda c: (order[c.tier], c.condition.value))
    return cells, cuts


@dataclass
class SaturationShift:
    """How a tier's share of listings moved between two windows.

    A rising share means supply is concentrating there: that tier is
    saturating. Falling share means it is thinning out. This is the supply
    signal that a median cannot express.
    """

    concept: str
    tier: PriceTier
    share_recent: float
    share_prior: float
    count_recent: int
    count_prior: int
    median_recent: float | None = None
    median_prior: float | None = None
    low_sample: bool = False
    note: str = ""

    @property
    def share_change(self) -> float:
        return self.share_recent - self.share_prior

    @property
    def saturating(self) -> bool:
        """Share of listings growing by more than a trivial amount."""
        return self.share_change > 0.05

    def as_row(self) -> dict:
        return {
            "concept": self.concept,
            "tier": self.tier.value,
            "share_recent": round(self.share_recent, 4),
            "share_prior": round(self.share_prior, 4),
            "share_change": round(self.share_change, 4),
            "saturating": self.saturating,
            "count_recent": self.count_recent,
            "count_prior": self.count_prior,
            "median_recent": self.median_recent,
            "median_prior": self.median_prior,
            "low_sample": self.low_sample,
            "note": self.note,
        }


def saturation_shift(
    recent: Iterable[tuple[float | None, str | None, str | None]],
    prior: Iterable[tuple[float | None, str | None, str | None]],
    concept: str,
    *,
    tier_edges: tuple[float, float] = DEFAULT_TIER_EDGES,
    min_cell: int = DEFAULT_MIN_CELL,
) -> list[SaturationShift]:
    """Where within a concept is supply growing, and at what price.

    Both windows are tiered against the SAME cuts, taken from the combined
    distribution. Tiering each window separately would move the boundaries
    with the data and hide the very shift being measured: if cheap stock
    floods in, per-window cuts would simply redefine "value" downward and
    report no change.
    """
    recent_rows, prior_rows = list(recent), list(prior)
    combined = [p for p, _c, _b in recent_rows + prior_rows if p is not None and float(p) > 0]
    cuts = tier_boundaries(combined, tier_edges)

    def tally(rows):
        out: dict[PriceTier, list[float]] = {}
        for price, _cond, _brand in rows:
            tier = _tier_of(None if price is None else float(price), cuts)
            out.setdefault(tier, [])
            if price is not None:
                out[tier].append(float(price))
        return out

    r_t, p_t = tally(recent_rows), tally(prior_rows)
    r_counts = {t: len(v) for t, v in r_t.items()}
    p_counts = {t: len(v) for t, v in p_t.items()}
    # Counts must include price-less rows, so recount from the raw rows.
    r_all: dict[PriceTier, int] = {}
    for price, _c, _b in recent_rows:
        r_all[_tier_of(None if price is None else float(price), cuts)] = r_all.get(
            _tier_of(None if price is None else float(price), cuts), 0) + 1
    p_all: dict[PriceTier, int] = {}
    for price, _c, _b in prior_rows:
        p_all[_tier_of(None if price is None else float(price), cuts)] = p_all.get(
            _tier_of(None if price is None else float(price), cuts), 0) + 1

    n_recent, n_prior = len(recent_rows), len(prior_rows)
    shifts: list[SaturationShift] = []
    for tier in (PriceTier.PREMIUM, PriceTier.MID, PriceTier.VALUE, PriceTier.UNKNOWN):
        cr, cp = r_all.get(tier, 0), p_all.get(tier, 0)
        if cr == 0 and cp == 0:
            continue
        thin = cr < min_cell or cp < min_cell
        note = ""
        if cuts is None:
            note = "no tier cuts: the combined distribution had no usable spread"
        elif thin:
            note = f"thin cell: {cr} recent and {cp} prior listings"
        shifts.append(
            SaturationShift(
                concept=concept,
                tier=tier,
                share_recent=(cr / n_recent) if n_recent else 0.0,
                share_prior=(cp / n_prior) if n_prior else 0.0,
                count_recent=cr,
                count_prior=cp,
                median_recent=median(r_t[tier]) if r_t.get(tier) else None,
                median_prior=median(p_t[tier]) if p_t.get(tier) else None,
                low_sample=thin,
                note=note,
            )
        )
    _ = (r_counts, p_counts)
    return shifts
