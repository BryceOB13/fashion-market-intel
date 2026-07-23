"""Create the DuckDB database file with the full canonical schema.

Implements the Architecture sheet bootstrap step: applies the Unified
Schema tables and the read views to settings.duckdb_path (or a path
given with --path) and prints a table and column count summary.

Usage:
    uv run --no-sync python scripts/init_db.py [--path data/fmi.duckdb]
"""

from __future__ import annotations

import argparse

from fmi.config import settings
from fmi.db.connection import connect
from fmi.db.views import ALLOWLISTED_VIEWS


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Create the FMI DuckDB database with the full schema."
    )
    parser.add_argument(
        "--path",
        default=str(settings.duckdb_path),
        help="Database file path (default: settings.duckdb_path).",
    )
    args = parser.parse_args()

    conn = connect(args.path, apply_schema=True)
    try:
        rows = conn.execute(
            """
            SELECT t.table_name, count(c.column_name) AS n_columns
            FROM information_schema.tables AS t
            JOIN information_schema.columns AS c
                ON c.table_catalog = t.table_catalog
               AND c.table_schema = t.table_schema
               AND c.table_name = t.table_name
            WHERE t.table_type = 'BASE TABLE' AND t.table_schema = 'main'
            GROUP BY t.table_name
            ORDER BY t.table_name
            """
        ).fetchall()
        n_views = conn.execute(
            """
            SELECT count(*)
            FROM information_schema.tables
            WHERE table_type = 'VIEW' AND table_schema = 'main'
            """
        ).fetchone()[0]
    finally:
        conn.close()

    print(f"Database: {args.path}")
    width = max(len(name) for name, _ in rows)
    for name, n_columns in rows:
        print(f"  {name:<{width}}  {n_columns} columns")
    total_columns = sum(n for _, n in rows)
    print(f"Tables: {len(rows)}  Columns: {total_columns}")
    print(f"Views: {n_views} (allowlisted: {len(ALLOWLISTED_VIEWS)})")


if __name__ == "__main__":
    main()
