"""Postgres-dialect contract tests, executed against a real engine.

The DuckDB suite proves our SQL is well-formed for DuckDB and nothing
else. Both defect classes this module encodes stay green in
DuckDB and failed only on PostgreSQL: the bare-column ON CONFLICT
ambiguity in the snapshot upsert, and the
sqlglot transpile truncation that created 1 of the 14 read views. So
these tests refuse to fake the engine -- they run only when
DATABASE_URL points at a real Postgres, and skip visibly (never
silently pass) everywhere else. CI provides a postgres:16 service
container for exactly this job.

Everything here happens inside a throwaway, uniquely named schema that
is dropped on teardown: pointing DATABASE_URL at a shared database
cannot touch canonical tables, because the unqualified DDL resolves
against the test schema via search_path.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest

pytestmark = pytest.mark.pg_dialect

_OBSERVED_AT = datetime(2026, 8, 1, 12, 0, 0, tzinfo=timezone.utc)


def _postgres_dsn() -> str | None:
    """The DATABASE_URL, but only when it names a Postgres engine.

    Reading the env var directly (rather than fmi.config.settings) keeps
    the skip decision inspectable: settings.use_postgres answers "will
    connect() pick Postgres", while this suite needs "did the operator
    intend a Postgres engine for THIS process" -- same source, but the
    test must not import config side effects to decide whether to run.
    """
    dsn = os.environ.get("DATABASE_URL", "")
    if dsn.startswith(("postgres://", "postgresql://")):
        return dsn
    return None


@pytest.fixture()
def pg():
    """A PostgresConnectionAdapter scoped to a fresh throwaway schema.

    apply_schema runs here, in the fixture, on purpose: it is itself the
    unit under test (test_apply_schema_creates_every_view asserts its
    output), and any dialect error in the generated DDL should fail
    every pg-dialect test loudly rather than be absorbed by one.
    """
    dsn = _postgres_dsn()
    if dsn is None:
        pytest.skip(
            "DATABASE_URL is unset or not a postgres:// DSN; "
            "pg-dialect tests require a real PostgreSQL engine"
        )
    psycopg = pytest.importorskip(
        "psycopg", reason="pg-dialect tests need psycopg (the 'cloud' extra)"
    )
    from fmi.db.connection import PostgresConnectionAdapter, apply_schema

    schema = f"fmi_ci_{uuid4().hex[:12]}"
    raw = psycopg.connect(dsn, autocommit=True)
    conn = PostgresConnectionAdapter(raw)
    try:
        conn.execute(f'CREATE SCHEMA "{schema}"')
        conn.execute(f'SET search_path TO "{schema}"')
        apply_schema(conn)
        yield conn, schema
    finally:
        try:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            raw.close()


def _snapshot_params(
    listing_id: str,
    *,
    asking_price: Decimal | None,
    original_price: Decimal | None,
    shipping_price: Decimal | None,
) -> list:
    """Parameter tuple matching merger._INSERT_SNAPSHOT_SQL column order.

    Built by hand rather than through merger._snapshot_params so the test
    pins the WIRE shape (17 placeholders, this order) -- a refactor that
    changes the statement and its helper together should still have to
    face this file.
    """
    return [
        "Grailed",
        listing_id,
        _OBSERVED_AT,  # same instant on purpose: the conflict path IS the test
        "sold",
        None,  # listed_at
        None,  # listed_at_precision
        None,  # updated_at
        None,  # sold_at
        None,  # sold_at_precision
        asking_price,
        original_price,
        Decimal("120.00"),  # sold_price
        shipping_price,
        "USD",
        3,  # likes_count
        0,  # comments_count
        None,  # image_urls
    ]


def test_snapshot_conflict_enriches_without_overwriting(pg):
    """Replays the bare-column ON CONFLICT shape on a real Postgres.

    The first insert is the sparse first pass (no asking price); the
    second is a re-capture of the same (source, listing_id, observed_at)
    instant carrying values for every money column. Postgres must take
    the ON CONFLICT DO UPDATE path -- where bare column names raised
    AmbiguousColumn on Postgres while every DuckDB test stays green --
    and the enrich-only contract must hold: NULLs fill in, recorded
    values never change.
    """
    # The statement's home moved on 2026-08-05: the merge mechanics were
    # extracted from the Grailed merger into merge_core so every bulk
    # source shares them. Accept either location while that refactor is
    # in flight; if both imports fail the statement is gone and this test
    # must fail loudly, not skip.
    try:
        from fmi.capture.ingestion.grailed.merger import _INSERT_SNAPSHOT_SQL
    except ImportError:
        from fmi.capture.ingestion.merge_core import _INSERT_SNAPSHOT_SQL

    conn, _schema = pg
    conn.execute(
        _INSERT_SNAPSHOT_SQL,
        _snapshot_params(
            "pgd-conflict",
            asking_price=None,
            original_price=Decimal("100.00"),
            shipping_price=None,
        ),
    )
    # The statement that failed in production. Merely not raising is the
    # regression check; the assertions below pin the COALESCE direction.
    conn.execute(
        _INSERT_SNAPSHOT_SQL,
        _snapshot_params(
            "pgd-conflict",
            asking_price=Decimal("80.00"),
            original_price=Decimal("999.00"),
            shipping_price=Decimal("10.00"),
        ),
    )
    rows = conn.execute(
        """
        SELECT asking_price, original_price, shipping_price
        FROM listing_snapshots
        WHERE source = ? AND listing_id = ?
        """,
        ["Grailed", "pgd-conflict"],
    ).fetchall()
    assert len(rows) == 1, "the conflict must merge into one row, never a second"
    asking, original, shipping = rows[0]
    assert asking == Decimal("80.00"), "NULL column must be enriched by the re-capture"
    assert original == Decimal("100.00"), "recorded value must never be overwritten"
    assert shipping == Decimal("10.00"), "NULL column must be enriched by the re-capture"


def test_apply_schema_creates_every_view(pg):
    """Every view views_ddl() yields must exist after apply-schema.

    The expected count is derived from the statement stream itself, not
    hardcoded, so adding a fifteenth view cannot silently pass while the
    transpile drops it again -- the truncation this guards against
    (sqlglot.transpile()[0]) created exactly one view and no error.
    """
    from fmi.db import views

    conn, schema = pg
    created = {
        row[0]
        for row in conn.execute(
            "SELECT table_name FROM information_schema.views WHERE table_schema = ?",
            [schema],
        ).fetchall()
    }
    missing = set(views.VIEW_DDL) - created
    assert not missing, f"apply-schema dropped view(s) on the Postgres path: {sorted(missing)}"
    statements_yielded = views.views_ddl().count("CREATE OR REPLACE VIEW")
    assert len(created) == statements_yielded, (
        f"{len(created)} views exist but views_ddl() yields "
        f"{statements_yielded} statements -- the transpile is dropping or "
        f"inventing statements"
    )


def test_adapter_translates_qmark_only_outside_literals(pg):
    """One representative round trip through PostgresConnectionAdapter.

    The two placeholders must become %s (psycopg speaks nothing else),
    while the ? inside the quoted literal must come back verbatim -- if
    the translator touched it, psycopg would see three parameters for a
    two-element list and refuse, so the shape of this query makes the
    boundary self-checking.
    """
    conn, _schema = pg
    conn.execute(
        """
        INSERT INTO listing_snapshots (source, listing_id, observed_at, status)
        VALUES (?, ?, ?, ?)
        """,
        ["Grailed", "pgd-qmark", _OBSERVED_AT, "active"],
    )
    row = conn.execute(
        """
        SELECT status, 'kept?verbatim'
        FROM listing_snapshots
        WHERE source = ? AND listing_id = ?
        """,
        ["Grailed", "pgd-qmark"],
    ).fetchone()
    assert row == ("active", "kept?verbatim")
