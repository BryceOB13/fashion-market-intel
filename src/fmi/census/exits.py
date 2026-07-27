"""Deriving exits from consecutive censuses, without inventing sales.

A listing present in one complete census of a panel and absent from the
next complete census of that same panel has left the panel. That is the
only inference this module makes, and it is deliberately weak: leaving a
panel is not selling.

The Unified Schema is explicit that asks, supply and explicit sales are
separate facts and that a sale requires source support. So an exit is
classified as SOLD only when something independent corroborates it:

    sale_event         an explicit transaction row exists for the listing
    sold_panel         the listing turned up in a census of a sold-state
                       panel, which is the marketplace itself saying sold

Everything else is UNKNOWN_EXIT: it may have sold, been delisted, expired,
been hidden by the seller, or simply fallen outside the panel's filter
(a price edit can move a listing out of a price-banded panel without
anything happening to the item at all). Unknown exits are counted and
reported, never folded into a demand figure.

Exit timing is an interval by construction. All that is known is that the
listing was present at last_seen_at and missing at first_missed_at, so
both bounds are stored and precision is recorded as "interval", matching
the timestamp_precision vocabulary.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Sequence

from fmi.census.panel import census_history, ensure_census_tables

__all__ = [
    "EXIT_REASONS",
    "ExitRecord",
    "classify_exits",
    "derive_exits",
    "ensure_exit_table",
]

EXIT_REASONS = ("sale_event", "sold_panel", "unknown_exit")

EXITS_DDL = """
CREATE TABLE IF NOT EXISTS listing_exits (
    exit_id UUID PRIMARY KEY,
    source VARCHAR NOT NULL,
    panel_key VARCHAR NOT NULL,
    listing_id VARCHAR NOT NULL,
    first_seen_at TIMESTAMPTZ NOT NULL,
    last_seen_at TIMESTAMPTZ NOT NULL,
    first_missed_at TIMESTAMPTZ NOT NULL,
    exit_precision VARCHAR NOT NULL,
    exit_reason VARCHAR NOT NULL,
    confirmed_sold BOOLEAN NOT NULL,
    censuses_present BIGINT NOT NULL,
    last_asking_price DECIMAL(18,2),
    currency VARCHAR,
    as_of_at TIMESTAMPTZ NOT NULL
);
"""


@dataclass
class ExitRecord:
    """One listing's departure from one panel, with its evidence."""

    source: str
    panel_key: str
    listing_id: str
    first_seen_at: datetime
    last_seen_at: datetime
    first_missed_at: datetime
    exit_reason: str
    confirmed_sold: bool
    censuses_present: int
    last_asking_price: Any = None
    currency: str | None = None
    exit_precision: str = "interval"

    @property
    def dwell_days_lower(self) -> float:
        """Days from first sighting to last sighting: the certain minimum."""
        return (self.last_seen_at - self.first_seen_at).total_seconds() / 86400.0

    @property
    def dwell_days_upper(self) -> float:
        """Days from first sighting to first miss: the certain maximum."""
        return (self.first_missed_at - self.first_seen_at).total_seconds() / 86400.0


def ensure_exit_table(conn: Any) -> None:
    conn.execute(EXITS_DDL)


def _members_by_census(
    conn: Any, source: str, panel_key: str, census_ids: Sequence[str]
) -> dict[str, dict[str, dict[str, Any]]]:
    """listing rows per census id, for the given panel."""
    if not census_ids:
        return {}
    placeholders = ", ".join("?" for _ in census_ids)
    rows = conn.execute(
        "SELECT census_id, listing_id, captured_at, asking_price, currency, status "
        f"FROM census_members WHERE source = ? AND panel_key = ? "
        f"AND census_id IN ({placeholders})",
        [source, panel_key, *census_ids],
    ).fetchall()
    out: dict[str, dict[str, dict[str, Any]]] = {cid: {} for cid in census_ids}
    for census_id, listing_id, captured_at, price, currency, status in rows:
        out.setdefault(str(census_id), {})[str(listing_id)] = {
            "captured_at": captured_at,
            "asking_price": price,
            "currency": currency,
            "status": status,
        }
    return out


def _sold_corroboration(
    conn: Any, source: str, listing_ids: Sequence[str], as_of: datetime | None
) -> dict[str, str]:
    """Map listing_id to the reason a sale is corroborated, if any.

    Checks explicit sale events first, then membership in any sold-state
    panel census. Both are bounded at as_of so a later confirmation cannot
    leak backwards into an earlier evaluation.
    """
    if not listing_ids:
        return {}
    reasons: dict[str, str] = {}
    placeholders = ", ".join("?" for _ in listing_ids)

    sale_sql = (
        f"SELECT DISTINCT listing_id FROM sale_events "
        f"WHERE source = ? AND listing_id IN ({placeholders})"
    )
    params: list[Any] = [source, *listing_ids]
    if as_of is not None:
        sale_sql += " AND sold_at <= ?"
        params.append(as_of)
    try:
        for (listing_id,) in conn.execute(sale_sql, params).fetchall():
            reasons[str(listing_id)] = "sale_event"
    except Exception:
        # sale_events may be absent in a bare census-only database.
        pass

    sold_sql = (
        "SELECT DISTINCT m.listing_id FROM census_members AS m "
        "JOIN census_runs AS r ON r.census_id = m.census_id "
        f"WHERE m.source = ? AND r.panel_state = 'sold' "
        f"AND m.listing_id IN ({placeholders})"
    )
    params = [source, *listing_ids]
    if as_of is not None:
        sold_sql += " AND m.captured_at <= ?"
        params.append(as_of)
    for (listing_id,) in conn.execute(sold_sql, params).fetchall():
        reasons.setdefault(str(listing_id), "sold_panel")

    return reasons


def derive_exits(
    conn: Any,
    source: str,
    panel_key: str,
    as_of: datetime | None = None,
    *,
    persist: bool = True,
) -> list[ExitRecord]:
    """Find listings that left a panel between consecutive censuses.

    Only COMPLETE censuses are compared. A partial enumeration cannot
    support an absence claim: a listing missing from page one of a
    paginated hub was never shown to be gone. Skipping them is what keeps
    this from manufacturing exits out of pagination.

    At least two complete censuses are required; with fewer, there is no
    before-and-after to compare and the result is an empty list rather
    than a guess.

    Point-in-time throughout: censuses after as_of are invisible, and sale
    corroboration is bounded at as_of too.
    """
    ensure_census_tables(conn)
    if persist:
        ensure_exit_table(conn)

    history = census_history(
        conn, source, panel_key, as_of, panel_state="active", complete_only=True
    )
    if len(history) < 2:
        return []

    census_ids = [h["census_id"] for h in history]
    members = _members_by_census(conn, source, panel_key, census_ids)

    first_seen: dict[str, datetime] = {}
    last_seen: dict[str, datetime] = {}
    present_count: dict[str, int] = {}
    last_row: dict[str, dict[str, Any]] = {}
    exits: list[ExitRecord] = []
    open_ids: set[str] = set()

    for position, entry in enumerate(history):
        census_id = entry["census_id"]
        captured_at = entry["captured_at"]
        current = members.get(census_id, {})
        current_ids = set(current)

        for listing_id, row in current.items():
            first_seen.setdefault(listing_id, captured_at)
            last_seen[listing_id] = captured_at
            present_count[listing_id] = present_count.get(listing_id, 0) + 1
            last_row[listing_id] = row

        if position > 0:
            gone = open_ids - current_ids
            for listing_id in sorted(gone):
                exits.append(
                    ExitRecord(
                        source=source,
                        panel_key=panel_key,
                        listing_id=listing_id,
                        first_seen_at=first_seen[listing_id],
                        last_seen_at=last_seen[listing_id],
                        first_missed_at=captured_at,
                        exit_reason="unknown_exit",
                        confirmed_sold=False,
                        censuses_present=present_count[listing_id],
                        last_asking_price=last_row[listing_id].get("asking_price"),
                        currency=last_row[listing_id].get("currency"),
                    )
                )
        open_ids = current_ids

    classify_exits(conn, exits, as_of=as_of)

    if persist and exits:
        stamp = as_of or history[-1]["captured_at"]
        conn.execute(
            "DELETE FROM listing_exits WHERE source = ? AND panel_key = ?",
            [source, panel_key],
        )
        for record in exits:
            conn.execute(
                "INSERT INTO listing_exits (exit_id, source, panel_key, listing_id, "
                "first_seen_at, last_seen_at, first_missed_at, exit_precision, "
                "exit_reason, confirmed_sold, censuses_present, last_asking_price, "
                "currency, as_of_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    str(uuid.uuid4()),
                    record.source,
                    record.panel_key,
                    record.listing_id,
                    record.first_seen_at,
                    record.last_seen_at,
                    record.first_missed_at,
                    record.exit_precision,
                    record.exit_reason,
                    record.confirmed_sold,
                    record.censuses_present,
                    record.last_asking_price,
                    record.currency,
                    stamp,
                ],
            )

    return exits


def classify_exits(
    conn: Any, exits: Sequence[ExitRecord], as_of: datetime | None = None
) -> Sequence[ExitRecord]:
    """Mark which exits are corroborated sales. Mutates and returns exits.

    Without corroboration an exit stays unknown_exit with confirmed_sold
    False. This is the guard that keeps a delisting, an expiry, or a price
    edit that moved a listing out of a filtered panel from being counted
    as demand.
    """
    if not exits:
        return exits
    by_source: dict[str, list[str]] = {}
    for record in exits:
        by_source.setdefault(record.source, []).append(record.listing_id)

    reasons: dict[tuple[str, str], str] = {}
    for source, listing_ids in by_source.items():
        for listing_id, reason in _sold_corroboration(
            conn, source, listing_ids, as_of
        ).items():
            reasons[(source, listing_id)] = reason

    for record in exits:
        reason = reasons.get((record.source, record.listing_id))
        if reason:
            record.exit_reason = reason
            record.confirmed_sold = True
        else:
            record.exit_reason = "unknown_exit"
            record.confirmed_sold = False
    return exits
