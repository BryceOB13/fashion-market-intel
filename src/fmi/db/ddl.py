"""Runtime DDL generation for the 16 canonical tables (DuckDB/PostgreSQL).

Implements the Unified Schema sheet (199 canonical fields, columns in
sheet order, DuckDB types verbatim) and the Table Model sheet (grain and
primary keys). The DDL is generated from fmi.spec at call time so that a
workbook re-extraction changes the database schema without code edits.

Rules applied here:

- required == "yes" becomes NOT NULL. "no" and "conditional" stay
  nullable; conditional rules are enforced in the pydantic models, not
  in DDL.
- Primary keys come from the Table Model sheet. Descriptive keys such
  as "source + listing_id + observed_at" are split on "+" and mapped to
  column tuples; single generated ids become a single-column key.
- Every column carries its workbook definition as a COMMENT ON COLUMN
  statement, queryable through duckdb_columns().comment.
- Statements use CREATE TABLE IF NOT EXISTS so applying the schema is
  idempotent.

Supports both DuckDB and PostgreSQL dialects with type mapping.
"""

from __future__ import annotations

from typing import Literal

from fmi import spec


def _quote_literal(text: str) -> str:
    """Return text as a single-quoted SQL string literal."""
    return "'" + text.replace("'", "''") + "'"


def primary_key_columns(table: str) -> list[str]:
    """Map the Table Model primary_key text to a list of column names.

    The sheet writes composite keys as "a + b + c". Each part must name
    a real column of the table; anything else is a spec error and raises
    ValueError rather than silently producing a keyless table.
    """
    raw = spec.primary_key(table)
    if not raw:
        raise ValueError(f"table_model has no primary key for table {table!r}")
    columns = [part.strip() for part in raw.split("+")]
    known = {row["field"] for row in spec.tables().get(table, [])}
    unknown = [c for c in columns if c not in known]
    if unknown:
        raise ValueError(
            f"primary key column(s) {unknown!r} for table {table!r} are not "
            f"columns in the Unified Schema"
        )
    return columns


def _map_dialect_type(duckdb_type: str, dialect: Literal["duckdb", "postgresql"]) -> str:
    """Map DuckDB types to PostgreSQL equivalent."""
    if dialect == "duckdb":
        return duckdb_type
    
    # PostgreSQL type mapping
    type_map = {
        "VARCHAR": "TEXT",
        "JSON": "JSONB",
        "DOUBLE": "DOUBLE PRECISION",
        "TIMESTAMP": "TIMESTAMPTZ",  # PostgreSQL prefers TIMESTAMPTZ for timezone-aware timestamps
        "TIMESTAMP WITH TIME ZONE": "TIMESTAMPTZ",
        "TIMESTAMP WITHOUT TIME ZONE": "TIMESTAMP",
        "DATE": "DATE",
        "BOOLEAN": "BOOLEAN",
        "BIGINT": "BIGINT",
        "INTEGER": "INTEGER",
        "DECIMAL": "DECIMAL",
        "UUID": "UUID",
    }
    
    # Handle type with size/precision (e.g., VARCHAR(255), DECIMAL(10,2))
    base_type = duckdb_type.split("(")[0].upper()
    suffix = duckdb_type[len(base_type):]  # Includes parentheses and precision
    
    if base_type in type_map:
        return type_map[base_type] + suffix
    elif base_type == "VARCHAR" and suffix:
        # VARCHAR(n) → TEXT in PostgreSQL (size limit not needed)
        return "TEXT"
    else:
        # Unknown type - pass through
        return duckdb_type


def _create_table_sql(table: str, rows: list[dict], dialect: Literal["duckdb", "postgresql"] = "duckdb") -> str:
    """CREATE TABLE statement for one table, columns in sheet order."""
    lines: list[str] = []
    for row in rows:
        null_sql = " NOT NULL" if row["required"] == "yes" else ""
        sql_type = _map_dialect_type(row['duckdb_type'], dialect)
        lines.append(f"    {row['field']} {sql_type}{null_sql}")
    pk = primary_key_columns(table)
    lines.append(f"    PRIMARY KEY ({', '.join(pk)})")
    body = ",\n".join(lines)
    if dialect == "postgresql":
        # PostgreSQL uses CREATE TABLE IF NOT EXISTS
        return f"CREATE TABLE IF NOT EXISTS {table} (\n{body}\n);"
    else:
        return f"CREATE TABLE IF NOT EXISTS {table} (\n{body}\n);"


def _comment_sql(table: str, rows: list[dict], dialect: Literal["duckdb", "postgresql"] = "duckdb") -> list[str]:
    """COMMENT ON COLUMN statements carrying each field definition."""
    statements: list[str] = []
    for row in rows:
        definition = (row.get("definition") or "").strip()
        if not definition:
            continue
        if dialect == "postgresql":
            # PostgreSQL COMMENT ON COLUMN syntax
            statements.append(
                f"COMMENT ON COLUMN {table}.{row['field']} IS "
                f"{_quote_literal(definition)};"
            )
        else:
            # DuckDB uses the same syntax
            statements.append(
                f"COMMENT ON COLUMN {table}.{row['field']} IS "
                f"{_quote_literal(definition)};"
            )
    return statements


def table_ddl(dialect: Literal["duckdb", "postgresql"] = "duckdb") -> dict[str, str]:
    """Per-table DDL (CREATE TABLE plus column comments), in sheet order.

    Keys are the 16 canonical table names from the Unified Schema sheet.
    """
    out: dict[str, str] = {}
    for table, rows in spec.tables().items():
        parts = [_create_table_sql(table, rows, dialect)]
        parts.extend(_comment_sql(table, rows, dialect))
        out[table] = "\n".join(parts)
    return out


def build_ddl(dialect: Literal["duckdb", "postgresql"] = "duckdb") -> str:
    """Full CREATE script: 16 tables, then read views, then indexes.

    Table statements use CREATE TABLE IF NOT EXISTS, views use CREATE OR
    REPLACE VIEW and indexes use CREATE INDEX IF NOT EXISTS, so executing
    the script repeatedly is safe.

    For PostgreSQL, the views DDL needs to be transpiled from DuckDB SQL.
    """
    from fmi.db import indexes, views

    sections = list(table_ddl(dialect).values())

    if dialect == "postgresql":
        # sqlglot.transpile returns ONE list entry PER STATEMENT. Taking
        # only [0] here once created 1 of the 14 views on Postgres while
        # the DuckDB path got all of them -- every entry must be kept.
        # Each statement comes back without a trailing semicolon, which
        # the multi-statement script needs to separate statements.
        try:
            import sqlglot
        except ImportError as exc:
            # sqlglot is a core dependency (pyproject line: sqlglot>=25.0).
            # Emitting DuckDB view syntax at Postgres would fail later at
            # execute time with a worse error (QUALIFY is not Postgres),
            # so refuse here with the actionable cause instead.
            raise ImportError(
                "building PostgreSQL DDL requires sqlglot to transpile the "
                "DuckDB view definitions; install project dependencies "
                "(python -m pip install -e .)"
            ) from exc
        transpiled = sqlglot.transpile(
            views.views_ddl(),
            read="duckdb",
            write="postgres",
            pretty=True,
        )
        sections.extend(statement.rstrip().rstrip(";") + ";" for statement in transpiled)
    else:
        sections.append(views.views_ddl())

    # Secondary indexes ride the same apply path so a fresh database gets
    # its access paths with its tables; each statement is IF NOT EXISTS so
    # re-applying on an indexed database is a no-op.
    sections.extend(indexes.index_ddl(dialect))

    return "\n\n".join(sections) + "\n"
