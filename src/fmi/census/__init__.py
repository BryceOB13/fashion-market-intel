"""Repeat-census panel tracking: the primitive the lifecycle metrics need.

Three of the workbook's metrics cannot be computed from listing snapshots
alone, no matter how many you collect:

    Price velocity          needs the SAME listing priced repeatedly
    Sell-through            needs to observe a listing LEAVE the market
    Inventory age           needs a listing's first sighting and its last

A snapshot table can only record what was seen. It can never say that
something is gone, because a listing that vanished simply keeps its last
"active" row forever. That is a real defect in any supply figure derived
this way: delisted and sold inventory stays counted as active
indefinitely, so supply is overstated and sell-through understated.

A CENSUS fixes this. A census is a stronger claim than a snapshot: it
asserts that at time T, panel P consisted of EXACTLY this set of
listings. Absence from a later census of the same panel is then evidence,
not silence, and the lifecycle metrics become computable.

Why this design also survives the access problem: a census is cheap. One
hub or search page load enumerates tens of listings at once, so a daily
panel costs one request per panel per day rather than one per listing.
The engine is deliberately source-agnostic; it accepts a census from any
route that can enumerate a panel, whether an official API, an authorized
export, or a permitted page capture.

HARD RULES, carried from the Unified Schema and enforced in code here:

- An exit is NOT a sale. A listing leaving a panel may have sold, been
  delisted, been hidden, expired, or been edited out of the panel's
  filter. Exits are classified as SOLD only with corroboration (an
  explicit sale event, or membership in a sold-state panel). Everything
  else is an unknown exit, reported separately and never folded into a
  demand number.
- Exit time is an INTERVAL, never an instant. All that is known is that
  the listing was present at last_seen_at and missing at first_missed_at.
  Both bounds are stored and the precision is recorded as "interval".
- Every figure carries its sample count, and a panel with too few
  censuses is flagged rather than silently reported as a trend.
"""

from fmi.census.panel import (
    CENSUS_MEMBER_COLUMNS,
    CensusMember,
    CensusResult,
    census_history,
    ensure_census_tables,
    record_census,
)
from fmi.census.exits import (
    EXIT_REASONS,
    ExitRecord,
    classify_exits,
    derive_exits,
)
from fmi.census.lifecycle import (
    active_supply_series,
    inventory_age,
    price_velocity,
    sell_through,
)

__all__ = [
    "CENSUS_MEMBER_COLUMNS",
    "EXIT_REASONS",
    "CensusMember",
    "CensusResult",
    "ExitRecord",
    "active_supply_series",
    "census_history",
    "classify_exits",
    "derive_exits",
    "ensure_census_tables",
    "inventory_age",
    "price_velocity",
    "record_census",
    "sell_through",
]
