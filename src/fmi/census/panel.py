"""Recording a census: the claim that a panel held exactly these listings.

A panel is any enumerable slice of a marketplace: a brand hub, a search
result set, an API query. panel_key identifies it stably across time so
successive censuses of the same panel are comparable. panel_state
separates an active-inventory panel from a sold-state panel of the same
brand, because the sold panel is what corroborates a sale.

Operational tables live here rather than in fmi.db.ddl, which is
generated from the Unified Schema sheet and must keep matching it field
for field. These are pipeline machinery, not canonical facts, so they are
created on demand by ensure_census_tables.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Iterable, Sequence

__all__ = [
    "CENSUS_MEMBER_COLUMNS",
    "CensusMember",
    "CensusResult",
    "census_history",
    "ensure_census_tables",
    "record_census",
]

CENSUS_RUNS_DDL = """
CREATE TABLE IF NOT EXISTS census_runs (
    census_id UUID PRIMARY KEY,
    source VARCHAR NOT NULL,
    panel_key VARCHAR NOT NULL,
    panel_state VARCHAR NOT NULL,
    captured_at TIMESTAMPTZ NOT NULL,
    member_count BIGINT NOT NULL,
    complete BOOLEAN NOT NULL,
    truncated_reason VARCHAR,
    capture_id UUID,
    notes VARCHAR
);
"""

CENSUS_MEMBERS_DDL = """
CREATE TABLE IF NOT EXISTS census_members (
    census_id UUID NOT NULL,
    source VARCHAR NOT NULL,
    panel_key VARCHAR NOT NULL,
    listing_id VARCHAR NOT NULL,
    captured_at TIMESTAMPTZ NOT NULL,
    asking_price DECIMAL(18,2),
    currency VARCHAR,
    status VARCHAR,
    position INTEGER,
    PRIMARY KEY (census_id, source, listing_id)
);
"""

# Index helps the exit derivation, which scans one panel across time.
CENSUS_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS census_members_panel_time
    ON census_members (source, panel_key, captured_at);
"""

CENSUS_MEMBER_COLUMNS = (
    "census_id",
    "source",
    "panel_key",
    "listing_id",
    "captured_at",
    "asking_price",
    "currency",
    "status",
    "position",
)

# A census of an active panel and a census of a sold panel mean different
# things when a listing disappears, so the distinction is explicit.
PANEL_STATES = ("active", "sold", "mixed")


@dataclass
class CensusMember:
    """One listing observed inside one census."""

    listing_id: str
    asking_price: Decimal | float | str | None = None
    currency: str | None = None
    status: str | None = None
    position: int | None = None


@dataclass
class CensusResult:
    """Outcome of recording one census."""

    census_id: str
    source: str
    panel_key: str
    panel_state: str
    captured_at: datetime
    member_count: int
    duplicates_dropped: int = 0
    complete: bool = True
    truncated_reason: str | None = None
    notes: list[str] = field(default_factory=list)


def ensure_census_tables(conn: Any) -> None:
    """Create the census tables if they are not present."""
    conn.execute(CENSUS_RUNS_DDL)
    conn.execute(CENSUS_MEMBERS_DDL)
    try:
        conn.execute(CENSUS_INDEX_DDL)
    except Exception:
        # An index is an optimization; a backend that rejects it must not
        # stop the pipeline from recording data.
        pass


def _as_member(row: Any) -> CensusMember:
    if isinstance(row, CensusMember):
        return row
    if isinstance(row, str):
        return CensusMember(listing_id=row)
    if isinstance(row, dict):
        listing_id = row.get("listing_id") or row.get("id")
        if listing_id is None:
            raise ValueError(f"census member has no listing_id: {row!r}")
        return CensusMember(
            listing_id=str(listing_id),
            asking_price=row.get("asking_price"),
            currency=row.get("currency"),
            status=row.get("status"),
            position=row.get("position"),
        )
    raise TypeError(f"cannot read a census member from {type(row).__name__}")


def record_census(
    conn: Any,
    source: str,
    panel_key: str,
    members: Iterable[Any],
    captured_at: datetime | None = None,
    *,
    panel_state: str = "active",
    complete: bool = True,
    truncated_reason: str | None = None,
    capture_id: str | None = None,
    notes: Sequence[str] | None = None,
) -> CensusResult:
    """Record one census of one panel.

    complete=False marks a census that did not enumerate the whole panel,
    for example a paginated hub where only the first page was captured.
    An incomplete census must never be used to infer an exit, because a
    listing missing from a partial enumeration was not necessarily gone;
    derive_exits enforces that by skipping incomplete censuses entirely.
    Recording it is still worthwhile for supply and price observations, so
    it is stored with the flag rather than rejected.

    captured_at defaults to now in UTC and must be timezone aware, since
    every downstream comparison is an event-time comparison.
    """
    if panel_state not in PANEL_STATES:
        raise ValueError(
            f"panel_state must be one of {PANEL_STATES}; got {panel_state!r}"
        )
    if not source or not panel_key:
        raise ValueError("source and panel_key are required to identify a panel")

    moment = captured_at or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        raise ValueError("captured_at must be timezone aware (UTC)")

    ensure_census_tables(conn)

    seen: dict[str, CensusMember] = {}
    duplicates = 0
    for raw in members:
        member = _as_member(raw)
        key = str(member.listing_id)
        if key in seen:
            duplicates += 1
            continue
        seen[key] = member

    census_id = str(uuid.uuid4())
    note_list = list(notes or [])
    if duplicates:
        note_list.append(
            f"{duplicates} duplicate listing ids appeared in this enumeration and "
            "were collapsed; a panel cannot contain the same listing twice"
        )
    if not complete and not truncated_reason:
        truncated_reason = "enumeration marked incomplete without a stated reason"

    conn.execute(
        "INSERT INTO census_runs (census_id, source, panel_key, panel_state, "
        "captured_at, member_count, complete, truncated_reason, capture_id, notes) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            census_id,
            source,
            panel_key,
            panel_state,
            moment,
            len(seen),
            bool(complete),
            truncated_reason,
            capture_id,
            "; ".join(note_list) if note_list else None,
        ],
    )

    for index, (listing_id, member) in enumerate(seen.items()):
        price = member.asking_price
        if isinstance(price, str):
            try:
                price = Decimal(price)
            except Exception:
                price = None
        conn.execute(
            "INSERT INTO census_members (census_id, source, panel_key, listing_id, "
            "captured_at, asking_price, currency, status, position) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                census_id,
                source,
                panel_key,
                listing_id,
                moment,
                price,
                member.currency,
                member.status,
                member.position if member.position is not None else index,
            ],
        )

    return CensusResult(
        census_id=census_id,
        source=source,
        panel_key=panel_key,
        panel_state=panel_state,
        captured_at=moment,
        member_count=len(seen),
        duplicates_dropped=duplicates,
        complete=bool(complete),
        truncated_reason=truncated_reason,
        notes=note_list,
    )


def census_history(
    conn: Any,
    source: str,
    panel_key: str,
    as_of: datetime | None = None,
    *,
    panel_state: str | None = "active",
    complete_only: bool = True,
) -> list[dict[str, Any]]:
    """Censuses of one panel in capture order, bounded at as_of.

    complete_only defaults to True because the exit logic may only reason
    over complete enumerations. Point-in-time: nothing captured after
    as_of is returned, so a historical run can never see a later census.
    """
    ensure_census_tables(conn)
    clauses = ["source = ?", "panel_key = ?"]
    params: list[Any] = [source, panel_key]
    if panel_state is not None:
        clauses.append("panel_state = ?")
        params.append(panel_state)
    if complete_only:
        clauses.append("complete")
    if as_of is not None:
        clauses.append("captured_at <= ?")
        params.append(as_of)
    sql = (
        "SELECT census_id, captured_at, member_count, complete, panel_state, "
        "truncated_reason FROM census_runs WHERE "
        + " AND ".join(clauses)
        + " ORDER BY captured_at, census_id"
    )
    rows = conn.execute(sql, params).fetchall()
    return [
        {
            "census_id": str(r[0]),
            "captured_at": r[1],
            "member_count": r[2],
            "complete": r[3],
            "panel_state": r[4],
            "truncated_reason": r[5],
        }
        for r in rows
    ]
