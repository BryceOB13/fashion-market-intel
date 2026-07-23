"""DDL completeness and secondary-index tests.

Two regressions are pinned here. First, the PostgreSQL build once kept
only sqlglot.transpile()[0], so a Postgres schema apply created 1 of the
14 read views -- the build script must contain every view views.py
declares, in both dialects. Second, the hot-shape indexes in
fmi.db.indexes must ride the same apply path as the tables so a fresh
database gets its access paths, and re-applying must be a no-op.
"""

from __future__ import annotations

import duckdb
import pytest

from fmi.db import ddl, indexes
from fmi.db.views import VIEW_DDL


@pytest.mark.parametrize("dialect", ["duckdb", "postgresql"])
def test_build_ddl_contains_every_declared_view(dialect):
    script = ddl.build_ddl(dialect=dialect)
    for view in VIEW_DDL:
        assert f"CREATE OR REPLACE VIEW {view}" in script, (
            f"{dialect} DDL is missing view {view}; a schema apply would "
            "silently create a partial read surface"
        )


def test_postgres_ddl_has_one_create_per_view():
    # Guards against the [0]-only transpile bug in the other direction
    # too: each view exactly once, no duplicated statements.
    script = ddl.build_ddl(dialect="postgresql")
    for view in VIEW_DDL:
        # " AS" keeps v_listing_snapshots from matching its _latest twin.
        assert script.count(f"CREATE OR REPLACE VIEW {view} AS") == 1


@pytest.mark.parametrize("dialect", ["duckdb", "postgresql"])
def test_build_ddl_contains_every_index(dialect):
    script = ddl.build_ddl(dialect=dialect)
    for statement in indexes.index_ddl(dialect):
        assert statement in script


def test_index_ddl_statements_are_guarded():
    for statement in indexes.index_ddl():
        assert statement.startswith("CREATE INDEX IF NOT EXISTS "), (
            "index DDL must be idempotent; the schema-apply path runs on "
            "every connect(apply_schema=True)"
        )


def _apply_duckdb_schema() -> duckdb.DuckDBPyConnection:
    # duckdb.connect directly, not fmi.db.connection.connect: that helper
    # switches to Postgres whenever DATABASE_URL is set, and this test
    # must not depend on (or touch) the live database.
    conn = duckdb.connect(":memory:")
    conn.execute(ddl.build_ddl(dialect="duckdb"))
    return conn


def test_schema_apply_creates_indexes_and_is_idempotent():
    conn = _apply_duckdb_schema()
    try:
        # Second apply must not raise (IF NOT EXISTS everywhere).
        conn.execute(ddl.build_ddl(dialect="duckdb"))
        created = {
            row[0]
            for row in conn.execute(
                "SELECT index_name FROM duckdb_indexes()"
            ).fetchall()
        }
        expected = {
            "idx_listing_snapshots_source_status_observed",
            "idx_raw_observations_capture_id",
            "idx_resale_listings_brand_lower",
        }
        assert expected <= created
    finally:
        conn.close()


def test_apply_indexes_reports_per_index_timing():
    conn = _apply_duckdb_schema()
    try:
        timings = indexes.apply_indexes(conn)
        assert [name for name, _seconds in timings] == [
            "idx_listing_snapshots_source_status_observed",
            "idx_raw_observations_capture_id",
            "idx_resale_listings_brand_lower",
        ]
        assert all(seconds >= 0 for _name, seconds in timings)
        # Re-applying on an indexed database is a no-op, not an error.
        assert len(indexes.apply_indexes(conn)) == len(timings)
    finally:
        conn.close()
