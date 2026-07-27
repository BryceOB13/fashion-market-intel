"""Read-only command line access to the market analytics layer."""

from __future__ import annotations

from dataclasses import asdict
from decimal import Decimal
from typing import Any

import typer

from fmi.analytics.market_metrics import (
    brand_leaderboard,
    condition_premium,
    price_distribution,
    seller_concentration,
)
from fmi.config import settings

app = typer.Typer(add_completion=False, help="Read-only fashion market analytics.")


def _open_connection():
    from fmi.db.connection import connect

    return connect(settings.duckdb_path, apply_schema=False)


def _display(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, Decimal):
        return format(value, ".2f")
    return str(value)


def _table(headers: list[str], rows: list[list[Any]]) -> str:
    rendered = [[_display(value) for value in row] for row in rows]
    widths = [len(header) for header in headers]
    for row in rendered:
        widths = [max(width, len(value)) for width, value in zip(widths, row)]
    line = "  ".join(header.ljust(width) for header, width in zip(headers, widths))
    rule = "  ".join("-" * width for width in widths)
    body = ["  ".join(value.ljust(width) for value, width in zip(row, widths)) for row in rendered]
    return "\n".join([line, rule, *body])


@app.command("brands")
def brands_command(
    limit: int = typer.Option(20, min=0, help="Maximum brands to return."),
    as_of: str | None = typer.Option(None, help="ISO point-in-time cutoff."),
) -> None:
    """Rank brands by latest-snapshot listing supply."""
    conn = _open_connection()
    try:
        rows = brand_leaderboard(conn, limit=limit, as_of=as_of)
    finally:
        conn.close()
    typer.echo(
        _table(
            ["brand", "listings", "median ask", "p75/p25", "sellers"],
            [
                [
                    row.brand,
                    row.listing_count,
                    row.median_ask,
                    row.price_dispersion,
                    row.distinct_sellers,
                ]
                for row in rows
            ],
        )
    )


@app.command("distribution")
def distribution_command(
    brand: str | None = typer.Option(None, help="Restrict to one brand."),
    category: str | None = typer.Option(None, help="Restrict to one category path."),
    as_of: str | None = typer.Option(None, help="ISO point-in-time cutoff."),
) -> None:
    """Show the latest-snapshot ask-price distribution."""
    conn = _open_connection()
    try:
        result = price_distribution(conn, brand=brand, category=category, as_of=as_of)
    finally:
        conn.close()
    values = asdict(result)
    typer.echo(
        _table(
            ["metric", "value"],
            [[name, value] for name, value in values.items()],
        )
    )


@app.command("sellers")
def sellers_command(
    brand: str | None = typer.Option(None, help="Restrict to one brand."),
    as_of: str | None = typer.Option(None, help="ISO point-in-time cutoff."),
) -> None:
    """Seller concentration: Gini and top-seller shares of active supply."""
    conn = _open_connection()
    try:
        result = seller_concentration(conn, brand=brand, as_of=as_of)
    finally:
        conn.close()
    values = asdict(result)
    typer.echo(
        _table(
            ["metric", "value"],
            [[name, value] for name, value in values.items()],
        )
    )


@app.command("conditions")
def conditions_command(
    brand: str = typer.Argument(..., help="Brand to break down by condition."),
    as_of: str | None = typer.Option(None, help="ISO point-in-time cutoff."),
) -> None:
    """Median ask per condition and its premium over the brand median."""
    conn = _open_connection()
    try:
        rows = condition_premium(conn, brand, as_of=as_of)
    finally:
        conn.close()
    typer.echo(
        _table(
            ["condition", "listings", "median ask", "brand median", "premium"],
            [
                [
                    row.condition_raw,
                    row.listing_count,
                    row.median_ask,
                    row.overall_median,
                    row.premium_ratio,
                ]
                for row in rows
            ],
        )
    )


if __name__ == "__main__":
    app()
