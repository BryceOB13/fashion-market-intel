"""Market position from attention crossed with demand.

THE IDEA

Attention alone cannot tell you what is luxury. A garment everyone is
talking about might be appreciating (scarce and wanted) or sliding
(commoditising as it reaches the general consumer). Price alone cannot
tell you either: a quiet appreciation and a hyped run look identical on a
price chart. Crossing the two is what separates them, and that cross is
the product:

                     price rising        price falling
    attention up     PREMIUM_HEATING     MAINSTREAMING
    attention down   QUIET_PREMIUM       DECLINING

  PREMIUM_HEATING   talked about more AND holding or gaining value. The
                    market is treating it as luxury. Scarcity is winning.
  MAINSTREAMING     talked about more but worth less. Attention is being
                    converted into supply faster than into willingness to
                    pay: it is being pushed to the general consumer. For a
                    manufacturer this is the volume opportunity and the
                    premium-positioning trap at the same time.
  QUIET_PREMIUM     appreciating without chatter. Connoisseur or archive
                    demand ahead of the conversation, which is the most
                    interesting quadrant for early positioning.
  DECLINING         losing both. No story left.

WHAT JOINS THE TWO SIDES

Attention is measured at CONCEPT level (boat shoes, boxy fit, camo) from
community text. Demand is measured at ITEM level (a listing, a sale). They
join on the concept, not the item: an item contributes to a concept when
its title or description carries that concept's language. That is what the
vocabulary layer exists for, and it means the join is only as good as the
term matching, which is why match counts are reported on every row.

RULES THIS MODULE WILL NOT BREAK

- A quadrant is never assigned when either signal is missing. Half the
  cross is not a position, it is an unknown, and it is labelled UNKNOWN.
- Both signals are compared over the SAME two windows, equal length, so a
  trend cannot be an artefact of different periods.
- Attention is a rate per million documents, never a raw count, because
  the underlying corpora grow and shrink.
- Sample counts travel with every row and low_sample is set rather than a
  thin result being presented as a finding.
- Demand uses realized sale prices when available and asking prices
  otherwise, and says which, because an ask is not a sale.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from statistics import median
from typing import Iterable, Sequence

__all__ = [
    "DEFAULT_MIN_MATCHES",
    "DEFAULT_TREND_BAND",
    "DemandBasis",
    "Position",
    "PositionRow",
    "classify_position",
    "cross_attention_and_demand",
    "trend_ratio",
]

# Inside this band a change counts as flat rather than a direction. Without
# a dead zone every concept looks like it is moving and the quadrants
# become noise.
DEFAULT_TREND_BAND = 0.10

# Below this many matched items a demand figure is not a market signal.
DEFAULT_MIN_MATCHES = 5


class Position(str, Enum):
    PREMIUM_HEATING = "premium_heating"
    MAINSTREAMING = "mainstreaming"
    QUIET_PREMIUM = "quiet_premium"
    DECLINING = "declining"
    STABLE = "stable"
    UNKNOWN = "unknown"


class DemandBasis(str, Enum):
    """Which price the demand side used. An ask is not a sale."""

    REALIZED_SALE = "realized_sale"
    ASKING_PRICE = "asking_price"


@dataclass
class PositionRow:
    """One concept's market position with everything needed to audit it."""

    concept: str
    position: Position
    attention_recent: float | None = None
    attention_prior: float | None = None
    attention_ratio: float | None = None
    price_recent: float | None = None
    price_prior: float | None = None
    price_ratio: float | None = None
    demand_basis: DemandBasis | None = None
    matched_items_recent: int = 0
    matched_items_prior: int = 0
    low_sample: bool = False
    reason: str = ""

    def as_row(self) -> dict:
        return {
            "concept": self.concept,
            "position": self.position.value,
            "attention_recent": self.attention_recent,
            "attention_prior": self.attention_prior,
            "attention_ratio": self.attention_ratio,
            "price_recent": self.price_recent,
            "price_prior": self.price_prior,
            "price_ratio": self.price_ratio,
            "demand_basis": self.demand_basis.value if self.demand_basis else None,
            "matched_items_recent": self.matched_items_recent,
            "matched_items_prior": self.matched_items_prior,
            "low_sample": self.low_sample,
            "reason": self.reason,
        }


def trend_ratio(recent: float | None, prior: float | None) -> float | None:
    """recent / prior, or None when it cannot be computed.

    A zero or missing prior yields None rather than infinity: something
    that did not exist before has no trend, it has a beginning, and the
    caller must handle that as a different case.
    """
    if recent is None or prior is None:
        return None
    if prior <= 0:
        return None
    return recent / prior


def classify_position(
    attention_ratio: float | None,
    price_ratio: float | None,
    band: float = DEFAULT_TREND_BAND,
) -> tuple[Position, str]:
    """Cross the two trends into a quadrant, with the reason recorded.

    Returns UNKNOWN whenever either side is missing: half a cross is not a
    market position.
    """
    if attention_ratio is None and price_ratio is None:
        return (Position.UNKNOWN, "neither attention nor price could be measured")
    if attention_ratio is None:
        return (Position.UNKNOWN, "no attention signal; a price move alone is not a position")
    if price_ratio is None:
        return (Position.UNKNOWN, "no demand signal; attention alone cannot say luxury")

    hi, lo = 1.0 + band, 1.0 - band
    attention_up = attention_ratio >= hi
    attention_down = attention_ratio <= lo
    price_up = price_ratio >= hi
    price_down = price_ratio <= lo

    if not (attention_up or attention_down) and not (price_up or price_down):
        return (Position.STABLE, "both signals inside the flat band")
    if attention_up and price_up:
        return (
            Position.PREMIUM_HEATING,
            "attention and price both rising: the market is treating it as luxury",
        )
    if attention_up and price_down:
        return (
            Position.MAINSTREAMING,
            "attention rising while price falls: converting into supply faster "
            "than into willingness to pay, moving to the general consumer",
        )
    if attention_down and price_up:
        return (
            Position.QUIET_PREMIUM,
            "price rising without chatter: demand is ahead of the conversation",
        )
    if attention_down and price_down:
        return (Position.DECLINING, "attention and price both falling")
    # Exactly one side moved; the other sat in the band.
    if attention_up:
        return (Position.PREMIUM_HEATING,
                "attention rising on a flat price: interest without repricing yet")
    if attention_down:
        return (Position.DECLINING, "attention falling on a flat price")
    if price_up:
        return (Position.QUIET_PREMIUM, "price rising on flat attention")
    return (Position.MAINSTREAMING, "price falling on flat attention")


def cross_attention_and_demand(
    attention: Iterable[tuple[str, str, float]],
    demand: Iterable[tuple[str, str, float]],
    recent_periods: Sequence[str],
    prior_periods: Sequence[str],
    *,
    demand_basis: DemandBasis = DemandBasis.ASKING_PRICE,
    band: float = DEFAULT_TREND_BAND,
    min_matches: int = DEFAULT_MIN_MATCHES,
) -> list[PositionRow]:
    """Cross concept attention rates against concept price levels.

    attention rows are (concept, period, rate_per_million).
    demand rows are (concept, period, item_price); one row per matched item,
    so counts are real match counts and the median is over items.

    recent_periods and prior_periods must be equal length, because a trend
    computed over windows of different sizes is not a trend.
    """
    if len(recent_periods) != len(prior_periods):
        raise ValueError(
            f"windows must be equal length so the comparison is fair; got "
            f"recent={len(recent_periods)} prior={len(prior_periods)}"
        )
    recent_set, prior_set = set(recent_periods), set(prior_periods)
    overlap = recent_set & prior_set
    if overlap:
        raise ValueError(
            f"recent and prior windows must not overlap; shared periods: "
            f"{sorted(overlap)[:5]}"
        )

    att_recent: dict[str, list[float]] = {}
    att_prior: dict[str, list[float]] = {}
    for concept, period, rate in attention:
        if period in recent_set:
            att_recent.setdefault(concept, []).append(float(rate))
        elif period in prior_set:
            att_prior.setdefault(concept, []).append(float(rate))

    dem_recent: dict[str, list[float]] = {}
    dem_prior: dict[str, list[float]] = {}
    for concept, period, price in demand:
        if price is None:
            continue
        if period in recent_set:
            dem_recent.setdefault(concept, []).append(float(price))
        elif period in prior_set:
            dem_prior.setdefault(concept, []).append(float(price))

    concepts = set(att_recent) | set(att_prior) | set(dem_recent) | set(dem_prior)
    rows: list[PositionRow] = []
    for concept in sorted(concepts):
        ar = sum(att_recent.get(concept, [])) / len(att_recent[concept]) if att_recent.get(concept) else None
        ap = sum(att_prior.get(concept, [])) / len(att_prior[concept]) if att_prior.get(concept) else None
        dr_items = dem_recent.get(concept, [])
        dp_items = dem_prior.get(concept, [])
        pr = median(dr_items) if dr_items else None
        pp = median(dp_items) if dp_items else None

        # A price built on too few items is not a market level. Withhold it
        # rather than letting it drive a quadrant.
        thin = len(dr_items) < min_matches or len(dp_items) < min_matches
        price_ratio = None if thin else trend_ratio(pr, pp)
        attention_ratio = trend_ratio(ar, ap)
        position, reason = classify_position(attention_ratio, price_ratio, band)
        if thin and (dr_items or dp_items):
            reason = (
                f"demand withheld: {len(dr_items)} recent and {len(dp_items)} prior "
                f"matched items, below min_matches={min_matches}. " + reason
            )
        rows.append(
            PositionRow(
                concept=concept,
                position=position,
                attention_recent=ar,
                attention_prior=ap,
                attention_ratio=attention_ratio,
                price_recent=pr,
                price_prior=pp,
                price_ratio=price_ratio,
                demand_basis=demand_basis if price_ratio is not None else None,
                matched_items_recent=len(dr_items),
                matched_items_prior=len(dp_items),
                low_sample=thin,
                reason=reason,
            )
        )
    return rows
