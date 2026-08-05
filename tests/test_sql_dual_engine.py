"""Dual-engine proof for the analytics/metrics/dedup SQL layer.

Three layers of guarantee, weakest to strongest:

1. Syntactic contract: every packaged template threads qmark placeholders
   with /*name*/ markers and contains no QUALIFY and no $-named
   parameters (the DuckDB-only forms the 2026-08 rewrite removed).
2. DuckDB result preservation: every template, executed through the
   production loader path over the shared fixture, reproduces the golden
   rows captured from the PRE-rewrite templates byte-for-byte (calibrated
   2026-08-05 against the $-named QUALIFY originals). This is the
   "results provably unchanged" obligation.
3. PostgreSQL execution (marker pg_dialect): the same templates, same
   binds, same fixture, executed against a live PostgreSQL through the
   connection adapter, reproduce the same rows. Fixture data lives in
   session-scoped TEMP tables, which shadow any real tables on the
   search_path, so the test writes nothing durable to a shared database.

The Postgres comparison is unordered and float-tolerant because the two
engines legitimately disagree on NULL placement under DESC ordering and
on the last ulp of float aggregates; it also drops golden rows carrying
IEEE NaN, because DuckDB's corr() yields NaN where PostgreSQL yields NULL
for zero-variance input, and the HAVING filter turns that into row
presence. Those are engine semantics, not rewrite regressions.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from sql_layer_cases import (
    CASES,
    LISTING_DUPLICATES_DDL_PG,
    assert_rows_equal,
    canonicalize,
    load_case_sql,
    seed,
)

GOLDEN_DIR = Path(__file__).parent / "golden_sql"
SQL_DIRS = [
    Path(__file__).parent.parent / "src" / "fmi" / "analytics" / "sql",
    Path(__file__).parent.parent / "src" / "fmi" / "metrics" / "sql",
    Path(__file__).parent.parent / "src" / "fmi" / "dedup" / "sql",
]

CASE_IDS = [c.case_id for c in CASES]

# Tables the fixture populates, in insert order (parents before children
# does not matter here: no FK constraints in the canonical DDL).
FIXTURE_TABLES = [
    "fashion_entities", "resale_listings", "listing_snapshots", "sale_events",
    "entity_links", "cultural_documents", "evidence_spans", "capture_runs",
    "raw_observations", "fashion_relationships", "collections", "signals_daily",
]


def _golden(case_id: str) -> list[dict]:
    path = GOLDEN_DIR / f"{case_id}.json"
    assert path.exists(), (
        f"missing golden file {path.name}; goldens are captured from the "
        "pre-rewrite templates and must never be regenerated from the "
        "rewritten ones"
    )
    return json.loads(path.read_text(encoding="utf-8"))


def _run_case(conn, case) -> list[dict]:
    """Execute one case through the same call path production uses."""
    sql = load_case_sql(case)
    binds = case.binds()
    if case.package == "analytics":
        from fmi.analytics.clusters import fetch_rows
    elif case.package == "dedup":
        from fmi.dedup.exact import fetch_rows
    else:  # metrics: signals._rows and marts delegate to qmark directly
        from fmi.db.qmark import fetch_rows
    return canonicalize(fetch_rows(conn, sql, binds))


# --- 1. syntactic contract -------------------------------------------------


def test_templates_are_dialect_neutral_and_fully_marked():
    from fmi.db import qmark

    banned = ("QUALIFY", "TRY_CAST", "list_avg", "list_contains",
              "json_extract_string", "UNPIVOT", " MEDIAN(", "to_days(",
              "date_diff(", "epoch(")
    seen = 0
    for sql_dir in SQL_DIRS:
        for path in sorted(sql_dir.glob("*.sql")):
            seen += 1
            text = path.read_text(encoding="utf-8")
            code_lines = [
                line for line in text.splitlines()
                if not line.lstrip().startswith("--")
            ]
            code = "\n".join(code_lines)
            assert "$" not in code, f"{path.name}: $-named parameter survives"
            for token in banned:
                assert token.lower() not in code.lower(), (
                    f"{path.name}: DuckDB-only construct {token!r} survives"
                )
            # Every ? must carry a /*name*/ marker; bind_names raises if not.
            qmark.bind_names(text)
    assert seen == 27, f"expected 27 packaged templates, found {seen}"


def test_qmark_threading_is_strict():
    from fmi.db import qmark

    sql = "SELECT ? /*a*/, x FROM t WHERE y = ? /*b*/ AND z = ? /*a*/"
    assert qmark.bind_names(sql) == ("a", "b", "a")
    assert qmark.positional_binds(sql, {"a": 1, "b": 2}) == [1, 2, 1]
    with pytest.raises(KeyError):
        qmark.positional_binds(sql, {"a": 1})
    with pytest.raises(ValueError):
        qmark.positional_binds(sql, {"a": 1, "b": 2, "extra": 3})
    with pytest.raises(ValueError):
        qmark.bind_names("SELECT ? FROM t")
    # A ? inside a string literal or a line comment is not a placeholder.
    assert qmark.bind_names("SELECT '?' -- really?\n, ? /*only*/") == ("only",)


# --- 2. DuckDB: results provably unchanged ---------------------------------


@pytest.fixture(scope="module")
def duck_conn():
    import duckdb

    from fmi.db.connection import apply_schema
    from fmi.dedup.exact import ensure_duplicates_table

    conn = duckdb.connect(":memory:")
    apply_schema(conn)
    ensure_duplicates_table(conn)
    seed(conn)
    yield conn
    conn.close()


# Exact equality everywhere except lead_lag: replacing UNPIVOT with
# LATERAL VALUES changes the row order corr() streams over, and float
# summation is not associative. Measured drift on the fixture is 2 ulp
# (0.9972330715210669 -> ...67, calibrated 2026-08-05); the tolerance is
# nine orders of magnitude below any decision threshold downstream.
_DUCKDB_FLOAT_TOL = {
    "metrics__lead_lag": 1e-12,
    # One ulp at the 16th digit between macOS and Linux libm
    # (0.006467788148471338 vs ...37, CI 2026-08-17).
    "metrics__price_velocity": 1e-12,
}


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
def test_duckdb_results_match_pre_rewrite_golden(duck_conn, case):
    actual = _run_case(duck_conn, case)
    assert_rows_equal(
        _golden(case.case_id),
        actual,
        ordered=True,
        float_tol=_DUCKDB_FLOAT_TOL.get(case.case_id, 0.0),
    )


# --- 3. PostgreSQL: same rows through the adapter --------------------------


def _pg_dsn() -> str | None:
    dsn = os.environ.get("DATABASE_URL", "")
    return dsn if dsn.startswith(("postgres://", "postgresql://")) else None


@pytest.fixture(scope="module")
def pg_conn():
    dsn = _pg_dsn()
    if dsn is None:
        pytest.skip(
            "pg_dialect: DATABASE_URL is not a postgres DSN in this "
            "environment (export it, e.g. from .env, to run)"
        )
    psycopg = pytest.importorskip("psycopg")
    from fmi.db import ddl
    from fmi.db.connection import PostgresConnectionAdapter

    conn = PostgresConnectionAdapter(psycopg.connect(dsn, autocommit=True))
    # TEMP tables shadow same-named permanent tables for unqualified
    # references, so the fixture never touches shared data. Everything
    # runs inside ONE explicit transaction that is rolled back: behind a
    # pooled DSN (Neon -pooler) that pins the whole fixture to a single
    # backend session, and the rollback guarantees nothing durable is
    # written even if the run dies mid-flight. The pre-drop is
    # pg_temp-qualified so a stale temp table from a recycled pooler
    # backend is removed while the permanent table is unreachable by
    # construction. COMMENT statements are stripped: they would resolve
    # against permanent tables, which this test must never modify.
    conn.execute("BEGIN")
    per_table = ddl.table_ddl("postgresql")
    for table in FIXTURE_TABLES:
        conn.execute(f"DROP TABLE IF EXISTS pg_temp.{table}")
        create = per_table[table].split(");", 1)[0] + ");"
        create = create.replace(
            f"CREATE TABLE IF NOT EXISTS {table} (", f"CREATE TEMP TABLE {table} ("
        )
        conn.execute(create)
    conn.execute("DROP TABLE IF EXISTS pg_temp.listing_duplicates")
    conn.execute(LISTING_DUPLICATES_DDL_PG)
    # Canary before seeding: every unqualified name must now resolve to
    # the empty temp table. If any resolves to a populated permanent
    # table (a pooler backend that lost the transaction pin, or a DDL
    # step that silently failed), refuse loudly BEFORE writing a row
    # anywhere near shared data.
    for table in FIXTURE_TABLES + ["listing_duplicates"]:
        count = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        assert count == 0, (
            f"pg fixture safety canary: {table} resolves to a non-empty "
            "relation before seeding; aborting to protect shared data"
        )
    seed(conn)
    yield conn
    conn.execute("ROLLBACK")
    conn.close()


@pytest.mark.pg_dialect
@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
def test_postgres_results_match_duckdb_golden(pg_conn, case):
    actual = _run_case(pg_conn, case)
    expected = [
        row for row in _golden(case.case_id)
        if not any(v == "NaN" for v in row.values())
    ]
    assert_rows_equal(expected, actual, ordered=False, float_tol=1e-9)
