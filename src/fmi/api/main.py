"""FastAPI service layer factory.

Implements the Architecture sheet "Service layer" row: FastAPI is the
typed API surface for queries, evidence, signals and agent tools, exposing
task-specific endpoints rather than raw database access. Analytical reads
go only through the read views in fmi.db.views.ALLOWLISTED_VIEWS and every
generated analytical query is re-validated by fmi.agent.sql_policy before
execution, so the service obeys the same allowlist as agent SQL.

The /traces endpoint is the one deliberate exception: it is a primary-key
lookup on the query_traces store (step 13 of the LLM + Exa sheet), which
is service state rather than an analytical fact and has no read view.

fastapi is imported inside create_app, so importing this module never
requires the 'service' extra.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from fmi.agent.sql_policy import validate_sql
from fmi.api.ask import run_ask
from fmi.db.views import ALLOWLISTED_VIEWS

DEFAULT_SIGNALS_WINDOW_DAYS = 90
DEFAULT_WATCHLIST_MIN_SCORE = 0.7

SIGNAL_COLUMNS = (
    "entity_id, region_id, signal_date, as_of_at, grain, active_supply, "
    "sold_volume, sell_through, median_sold_price, price_velocity, "
    "ask_sale_spread, volatility, term_momentum, chatter_momentum, "
    "breakout_score, resurgence_score, feature_version"
)


class AskRequest(BaseModel):
    """POST /ask body: the question plus optional reproducibility knobs."""

    question: str = Field(min_length=1)
    as_of: datetime | None = None
    persist: bool = True


def _escape(text: str) -> str:
    """Escape a user string for inlining into a SQL literal."""
    return text.replace("\\", "").replace("'", "''")


def _grain_values() -> list[str]:
    from fmi.vocab.controlled_values import SignalGrain

    return [g.value for g in SignalGrain]


def signals_sql(
    grain: str,
    entity_id: str | None,
    region: str | None,
    date_from: date,
    date_to: date,
    limit: int,
) -> str:
    """Bounded, allowlist-only SQL for GET /signals/{grain}.

    Always filters signal_date to the requested window, so the event-time
    policy check holds and no unbounded scan is possible.
    """
    conditions = [
        f"grain = '{_escape(grain)}'",
        f"signal_date >= DATE '{date_from.isoformat()}'",
        f"signal_date <= DATE '{date_to.isoformat()}'",
    ]
    if entity_id is not None:
        conditions.append(f"entity_id = '{_escape(entity_id)}'")
    if region is not None:
        conditions.append(f"region_id = '{_escape(region)}'")
    where = "\n  AND ".join(conditions)
    return (
        f"SELECT {SIGNAL_COLUMNS}\nFROM v_signals\nWHERE {where}\n"
        f"ORDER BY signal_date, entity_id, region_id\nLIMIT {limit}"
    )


def watchlist_sql(
    as_of: date,
    min_score: float,
    region: str | None = None,
    grain: str | None = None,
    limit: int = 50,
) -> str:
    """SQL for the Watchlist Cards data product (Product Model sheet).

    Grain is entity/collection by evaluation date: the latest feature row
    per entity, region and grain available at or before the as-of date,
    kept only when the no-lookahead breakout or resurgence score clears
    the confidence threshold. Both the signal_date and the row's own
    as_of_at are bounded, so a row computed with a later cutoff never
    appears (point-in-time correctness).
    """
    conditions = [
        f"signal_date <= DATE '{as_of.isoformat()}'",
        f"as_of_at <= TIMESTAMP '{as_of.isoformat()} 23:59:59'",
        f"(breakout_score >= {min_score:.6f} OR resurgence_score >= {min_score:.6f})",
    ]
    if region is not None:
        conditions.append(f"region_id = '{_escape(region)}'")
    if grain is not None:
        conditions.append(f"grain = '{_escape(grain)}'")
    where = "\n  AND ".join(conditions)
    return (
        f"SELECT {SIGNAL_COLUMNS}\nFROM v_signals\nWHERE {where}\n"
        "QUALIFY row_number() OVER ("
        "PARTITION BY entity_id, region_id, grain "
        "ORDER BY signal_date DESC) = 1\n"
        "ORDER BY greatest(coalesce(breakout_score, 0), "
        "coalesce(resurgence_score, 0)) DESC\n"
        f"LIMIT {limit}"
    )


def _card_kinds(row: dict[str, Any], min_score: float) -> list[str]:
    kinds: list[str] = []
    breakout = row.get("breakout_score")
    resurgence = row.get("resurgence_score")
    if breakout is not None and breakout >= min_score:
        kinds.append("breakout")
    if resurgence is not None and resurgence >= min_score:
        kinds.append("resurgence")
    return kinds


def create_app(db_path: str | Path | None = None, conn: Any | None = None):
    """Build the FastAPI application (Architecture sheet service layer).

    conn is an optional pre-opened DuckDB connection (tests inject an
    in-memory database); otherwise the app opens db_path, defaulting to
    settings.duckdb_path, with the schema applied idempotently. Requires
    the 'service' extra; importing this module does not.
    """
    try:
        from fastapi import Body, FastAPI, HTTPException, Query
    except ImportError as err:
        raise ImportError(
            "fastapi is required for the service layer; install the "
            "'service' extra (fastapi, uvicorn, streamlit)."
        ) from err

    if conn is None:
        from fmi.config import settings
        from fmi.db.connection import connect

        resolved_path = Path(db_path) if db_path is not None else settings.duckdb_path
        conn = connect(resolved_path, apply_schema=True)
        db_label = str(resolved_path)
    else:
        db_label = "injected connection"

    app = FastAPI(
        title="Fashion Market Intelligence",
        description=(
            "Task-specific endpoints over allowlisted read views; every "
            "analytical query is policy-validated and carries its as-of "
            "time for reproducibility."
        ),
        version="0.1.0",
    )
    app.state.conn = conn

    def _query(sql: str) -> tuple[list[dict[str, Any]], str]:
        """Policy-validate then execute service SQL on a fresh cursor.

        A violation here is a service bug (hand-written SQL must obey the
        same allowlist as agent SQL), reported as a 500 rather than
        silently executed.
        """
        report = validate_sql(sql)
        if not report.ok:
            raise HTTPException(
                status_code=500,
                detail={
                    "error": "internal query failed the read policy",
                    "violations": report.violations,
                },
            )
        cursor = app.state.conn.cursor()
        try:
            result = cursor.execute(report.final_sql)
            columns = [d[0] for d in result.description]
            rows = [dict(zip(columns, r)) for r in result.fetchall()]
        finally:
            cursor.close()
        return rows, report.final_sql

    @app.get("/health")
    def health() -> dict[str, Any]:
        """Liveness plus the allowlisted read surface the service uses."""
        return {
            "status": "ok",
            "database": db_label,
            "allowlisted_views": sorted(ALLOWLISTED_VIEWS),
        }

    @app.get("/signals/{grain}")
    def signals(
        grain: str,
        entity_id: str | None = Query(default=None),
        region: str | None = Query(default=None),
        date_from: date | None = Query(default=None),
        date_to: date | None = Query(default=None),
        limit: int = Query(default=500, ge=1, le=5000),
    ) -> dict[str, Any]:
        """Point-in-time signal rows from signals_daily at one grain.

        The window defaults to the trailing 90 days; both bounds are
        echoed back with the executed SQL so the response is reproducible.
        """
        valid_grains = _grain_values()
        if grain not in valid_grains:
            raise HTTPException(
                status_code=422,
                detail=f"unknown grain {grain!r}; valid grains: {valid_grains}",
            )
        if entity_id is not None:
            try:
                uuid.UUID(entity_id)
            except ValueError as err:
                raise HTTPException(
                    status_code=422, detail=f"entity_id is not a UUID: {err}"
                ) from err
        end = date_to or date.today()
        start = date_from or (end - timedelta(days=DEFAULT_SIGNALS_WINDOW_DAYS))
        rows, final_sql = _query(
            signals_sql(grain, entity_id, region, start, end, limit)
        )
        return {
            "grain": grain,
            "date_from": start,
            "date_to": end,
            "count": len(rows),
            "rows": rows,
            "sql": final_sql,
        }

    @app.get("/watchlist")
    def watchlist(
        as_of: date | None = Query(default=None),
        min_score: float = Query(
            default=DEFAULT_WATCHLIST_MIN_SCORE, ge=0.0, le=1.0
        ),
        region: str | None = Query(default=None),
        grain: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=500),
    ) -> dict[str, Any]:
        """Watchlist Cards: high-confidence breakouts and resurgences.

        Product Model sheet, "Watchlist Cards": surfaces high-confidence
        breakouts and resurgences at entity/collection by evaluation date
        grain, with the reproducible SQL and as-of time on the response.
        """
        cutoff = as_of or date.today()
        rows, final_sql = _query(
            watchlist_sql(cutoff, min_score, region, grain, limit)
        )
        cards = [
            {**row, "kinds": _card_kinds(row, min_score)} for row in rows
        ]
        return {
            "as_of": cutoff,
            "min_score": min_score,
            "count": len(cards),
            "cards": cards,
            "sql": final_sql,
        }

    @app.post("/ask")
    def ask(request: AskRequest = Body(...)) -> dict[str, Any]:
        """Natural-language research through the offline stub pipeline.

        Runs intent stub, planner and policy validation, executes the
        validated SQL and returns the AnswerBundle with its trace id.
        Policy violations degrade to a low-confidence bundle with named
        caveats instead of an error status.
        """
        outcome = run_ask(
            request.question,
            conn=app.state.conn.cursor(),
            now=request.as_of,
            persist=request.persist,
        )
        return {
            "query_trace_id": outcome.trace.query_trace_id
            if outcome.trace is not None
            else None,
            "policy": {
                "ok": outcome.report.ok,
                "violations": outcome.report.violations,
                "final_sql": outcome.report.final_sql,
                "ast_sha256": outcome.report.ast_sha256,
            },
            "intent": outcome.intent.model_dump(mode="json"),
            "plan": outcome.plan.model_dump(mode="json"),
            "answer": outcome.bundle.model_dump(mode="json"),
            "rows": outcome.rows,
            "notes": outcome.notes,
        }

    @app.get("/traces/{trace_id}")
    def trace(trace_id: str) -> dict[str, Any]:
        """One persisted query trace by id (step 13 reproducibility record).

        Primary-key lookup on the query_traces store; not agent SQL, so it
        reads the base table directly with a bound parameter.
        """
        try:
            uuid.UUID(trace_id)
        except ValueError as err:
            raise HTTPException(
                status_code=422, detail=f"trace_id is not a UUID: {err}"
            ) from err
        cursor = app.state.conn.cursor()
        try:
            result = cursor.execute(
                "SELECT * FROM query_traces WHERE query_trace_id = ?",
                [trace_id],
            )
            columns = [d[0] for d in result.description]
            row = result.fetchone()
        finally:
            cursor.close()
        if row is None:
            raise HTTPException(status_code=404, detail="trace not found")
        return dict(zip(columns, row))

    return app
