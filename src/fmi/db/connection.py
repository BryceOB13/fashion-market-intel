"""Database connection management (DuckDB and PostgreSQL).

When PostgreSQL is configured (DATABASE_URL in environment), returns a
PostgreSQL connection. Otherwise returns a DuckDB connection as before.

Implements the cloud migration: system of record moves to PostgreSQL,
DuckDB remains the ephemeral analytical engine.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Union

from fmi.config import settings

if TYPE_CHECKING:
    import duckdb
    import psycopg

# Type alias for the union of supported connection types
DbConnection = Union["duckdb.DuckDBPyConnection", "PostgresConnectionAdapter"]


def _qmark_to_percent(sql: str) -> str:
    """Translate DuckDB-style ? placeholders to psycopg %s.

    Question marks inside quoted literals (including doubled '' escapes,
    which read as close-then-reopen) are left untouched.
    """
    out: list[str] = []
    quote: str | None = None
    for ch in sql:
        if quote:
            out.append(ch)
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
            out.append(ch)
        elif ch == "?":
            out.append("%s")
        else:
            out.append(ch)
    return "".join(out)


class PostgresConnectionAdapter:
    """psycopg connection with DuckDB-style execute ergonomics.

    Callers throughout the codebase use qmark placeholders and rely on
    DuckDB's per-statement autocommit; the adapter translates placeholders
    and the underlying connection is opened with autocommit=True so both
    engines behave alike. Explicit BEGIN/COMMIT statements still form
    transactions. Everything else proxies to the psycopg connection.
    """

    def __init__(self, conn: "psycopg.Connection") -> None:
        self._conn = conn

    def execute(self, sql: str, parameters=None):
        query = _qmark_to_percent(sql)
        if parameters is None:
            return self._conn.execute(query)
        return self._conn.execute(query, parameters)

    def executemany(self, sql: str, seq_of_parameters):
        """Batch-execute one statement over many parameter sets.

        Placeholder translation matters here as much as in execute(): without
        it __getattr__ would hand the qmark SQL straight to psycopg, which
        only speaks %s. psycopg batches these into a pipeline rather than one
        round trip per row, which is the whole point of using it for bulk
        loading rather than a loop over execute().
        """
        query = _qmark_to_percent(sql)
        cursor = self._conn.cursor()
        cursor.executemany(query, list(seq_of_parameters))
        return cursor

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _ensure_json_extension(conn: duckdb.DuckDBPyConnection) -> None:
    """Make the json extension available when the build needs loading.

    Most DuckDB Python builds link json statically, in which case LOAD
    is a no-op. If loading fails we try installing first; if that also
    fails we continue, because the JSON type may still be built in.
    """
    try:
        conn.execute("LOAD json")
    except duckdb.Error:
        try:
            conn.execute("INSTALL json")
            conn.execute("LOAD json")
        except duckdb.Error:
            pass


def _apply_schema(conn: DbConnection) -> None:
    """Apply the full schema (16 tables, comments, read views).

    Idempotent: tables use CREATE TABLE IF NOT EXISTS and views use
    CREATE OR REPLACE VIEW, so re-applying never destroys data.
    
    Supports both DuckDB and PostgreSQL dialects.
    """
    from fmi.db import ddl

    # Determine dialect based on connection type
    try:
        import duckdb
        if isinstance(conn, duckdb.DuckDBPyConnection):
            dialect = "duckdb"
        else:
            dialect = "postgresql"
    except ImportError:
        # DuckDB not available, assume PostgreSQL
        dialect = "postgresql"
    
    ddl_sql = ddl.build_ddl(dialect=dialect)
    conn.execute(ddl_sql)


# Public alias; connect() keeps apply_schema as a boolean parameter name
# per the cross-module interface, so the function needs a private name.
apply_schema = _apply_schema


def connect(
    path: str | Path = ":memory:",
    apply_schema: bool = False,
) -> DbConnection:
    """Open a database connection, optionally applying the schema.

    When PostgreSQL is configured (DATABASE_URL), returns a PostgreSQL
    connection to Neon. Otherwise returns a DuckDB connection as before.
    
    path is ":memory:" for an ephemeral DuckDB database or a filesystem path,
    whose parent directory is created if missing. Ignored for PostgreSQL.
    
    When apply_schema is true the table and view DDL is executed
    idempotently before the connection is returned.
    """
    if settings.use_postgres:
        # PostgreSQL connection
        try:
            import psycopg
            conn = PostgresConnectionAdapter(
                psycopg.connect(settings.postgres_dsn, autocommit=True)
            )
            if apply_schema:
                _apply_schema(conn)
            return conn
        except ImportError:
            raise ImportError(
                "PostgreSQL support requires psycopg package. "
                "Install with: pip install psycopg"
            )
    else:
        # DuckDB connection (original behavior)
        import duckdb
        path_str = str(path)
        if path_str != ":memory:":
            Path(path_str).expanduser().resolve().parent.mkdir(
                parents=True, exist_ok=True
            )
        conn = duckdb.connect(path_str)
        _ensure_json_extension(conn)
        if apply_schema:
            _apply_schema(conn)
        return conn
