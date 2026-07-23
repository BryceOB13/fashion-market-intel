"""Analytics model: signals_daily.

Implements the Unified Schema and Table Model sheets for the point-in-time
signal store. Each row is one entity, region and date at one grain, and
as_of_at records the latest permissible source timestamp used in the
feature row, enforcing point-in-time correctness: a signal computed as of
a date may only use observations available by that date, with no
lookahead.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

from pydantic import AwareDatetime, model_validator

from fmi.models._base import JsonData, TableModel
from fmi.vocab.controlled_values import SignalGrain


class SignalDaily(TableModel):
    """One point-in-time signal row (signals_daily table).

    The features_json and feature_version fields are required so every row
    carries its complete feature vector and the metric definition version,
    which the sheet requires for backtests and comparisons.
    """

    entity_id: uuid.UUID
    region_id: str
    signal_date: date
    as_of_at: AwareDatetime
    grain: SignalGrain
    active_supply: int | None = None
    sold_volume: float | None = None
    sell_through: float | None = None
    median_sold_price: Decimal | None = None
    price_velocity: float | None = None
    ask_sale_spread: float | None = None
    volatility: float | None = None
    term_momentum: float | None = None
    chatter_momentum: float | None = None
    breakout_score: float | None = None
    resurgence_score: float | None = None
    features_json: JsonData
    feature_version: str

    @model_validator(mode="after")
    def _no_lookahead(self) -> "SignalDaily":
        """Unified Schema (signals_daily.as_of_at): enforces point-in-time correctness.

        The signal date may not lie after the as_of_at date, because a
        signal computed as of a date may only use observations available by
        that date; lookahead is never allowed.
        """
        if self.signal_date > self.as_of_at.date():
            raise ValueError(
                "Unified Schema (signals_daily.as_of_at): point-in-time "
                f"correctness requires signal_date ({self.signal_date.isoformat()}) "
                f"to be on or before the as_of_at date "
                f"({self.as_of_at.date().isoformat()}); no lookahead, ever."
            )
        return self
