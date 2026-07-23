"""SQL policy validation for the research agent.

Implements step 5 of the LLM + Exa sheet: "Parse AST, reject writes or
unknown tables, require time bounds and row limits, then dry-run." The
Architecture sheet assigns the responsibility to SQLGlot: allowlist tables
and functions, inject row limits, reject writes and log the final query.

The validator is intentionally strict. The agent may only run a single
SELECT statement against allowlisted read views. Anything else, including
writes hidden inside common table expressions, table functions that touch
the filesystem or environment, and queries over event-time views without an
explicit time predicate, is rejected with a named violation.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

DEFAULT_ROW_LIMIT = 1000

_VIEW_NAME_RULE = re.compile(r"v_[A-Za-z0-9_]+\Z")

# Statement or expression types that can change state. A valid query is a
# single SELECT, so none of these may appear anywhere in the tree, including
# inside CTE definitions or subqueries.
_WRITE_NODE_NAMES = (
    "Insert",
    "Update",
    "Delete",
    "Create",
    "Drop",
    "Alter",
    "AlterTable",
    "Merge",
    "TruncateTable",
    "Copy",
    "Attach",
    "Detach",
    "Pragma",
    "Set",
    "Command",
    "Grant",
    "Use",
    "Transaction",
    "Commit",
    "Rollback",
)
_WRITE_NODES: tuple[type[exp.Expression], ...] = tuple(
    getattr(exp, name) for name in _WRITE_NODE_NAMES if hasattr(exp, name)
)

# DuckDB functions that read the filesystem, the environment or session
# configuration. None of them are legitimate inside an analytics query over
# allowlisted views.
DANGEROUS_FUNCTIONS: frozenset[str] = frozenset(
    {
        "read_csv",
        "read_csv_auto",
        "read_parquet",
        "parquet_scan",
        "csv_scan",
        "read_json",
        "read_json_auto",
        "read_json_objects",
        "read_json_objects_auto",
        "read_ndjson",
        "read_ndjson_auto",
        "read_ndjson_objects",
        "read_text",
        "read_blob",
        "read_xlsx",
        "sniff_csv",
        "glob",
        "getenv",
        "current_setting",
        "load_extension",
        "install",
        "force_install",
    }
)

# Read views over event-time facts, named as in fmi.db.views.VIEW_DDL.
# Queries touching these must carry an explicit time predicate so results
# are bounded and point-in-time safe. v_listing_snapshots_latest and
# v_active_supply answer "now" questions by construction and are excluded.
DEFAULT_EVENT_TIME_VIEWS: frozenset[str] = frozenset(
    {
        "v_listing_snapshots",
        "v_sales",
        "v_market_quotes",
        "v_documents",
        "v_social_mentions",
        "v_signals",
    }
)

# Column names that count as a time bound when they appear in a WHERE
# predicate of a query over an event-time view.
TIME_PREDICATE_COLUMNS: frozenset[str] = frozenset(
    {
        "observed_at",
        "observed_date",
        "sold_at",
        "sold_date",
        "listed_at",
        "published_at",
        "signal_date",
        "as_of_date",
        "as_of_at",
        "retrieved_at",
        "captured_at",
        "created_at",
        "started_at",
        "event_date",
        "date",
    }
)


@dataclass
class PolicyReport:
    """Outcome of validate_sql, persisted with the query trace (step 13)."""

    ok: bool
    violations: list[str] = field(default_factory=list)
    final_sql: str = ""
    ast_sha256: str = ""
    notes: list[str] = field(default_factory=list)
    injected_limit: bool = False


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _default_allowlist() -> set[str] | None:
    """Allowlisted view names from fmi.db.views when available.

    Returns None when the views module is not importable yet; the caller
    then falls back to the v_* naming rule.
    """
    try:
        from fmi.db.views import ALLOWLISTED_VIEWS  # type: ignore[import-not-found]
    except Exception:
        return None
    return set(ALLOWLISTED_VIEWS)


def _default_event_time_views() -> frozenset[str]:
    """Event-time view names, preferring fmi.db.views when it declares them."""
    try:
        from fmi.db.views import EVENT_TIME_VIEWS  # type: ignore[attr-defined]
    except Exception:
        return DEFAULT_EVENT_TIME_VIEWS
    return frozenset(EVENT_TIME_VIEWS)


def _function_name(node: exp.Func) -> str:
    """Lowercased callable name for both typed and anonymous functions."""
    if isinstance(node, exp.Anonymous):
        return node.name.lower()
    try:
        return node.sql_name().lower()
    except Exception:
        return type(node).__name__.lower()


def _table_is_allowed(name: str, allowlist: set[str] | None) -> bool:
    if allowlist is not None:
        return name in allowlist
    return _VIEW_NAME_RULE.fullmatch(name) is not None


def _is_time_column(node: exp.Expression | None, time_columns: set[str]) -> bool:
    return isinstance(node, exp.Column) and node.name.lower() in time_columns


def _has_time_upper_bound(stmt: exp.Expression, time_columns: set[str]) -> bool:
    """True when the statement upper-bounds an event-time column.

    Point-in-time correctness needs an UPPER bound: the query must not read
    past its as-of cutoff. The bare presence of a time column (for example
    ``sold_at IS NOT NULL`` or ``sold_at = sold_at``), or a lower bound
    alone, does not count. Recognized forms, found anywhere in the tree
    (WHERE, HAVING, QUALIFY or JOIN ON): ``time_col < x``, ``time_col <= x``,
    ``x > time_col``, ``x >= time_col`` and ``time_col BETWEEN lo AND hi``.

    The check is statement-wide: an upper bound on any event-time column
    satisfies it even when several event-time views are joined. Resolving a
    bound to the specific view it constrains is not reliable under
    ``SELECT *`` with unqualified columns, so this is a deliberate, sound
    simplification; the injected LIMIT remains a second-line row cap.
    """
    tc = {c.lower() for c in time_columns}
    for between in stmt.find_all(exp.Between):
        if _is_time_column(between.this, tc):
            return True
    for node in stmt.find_all(exp.LT, exp.LTE):
        if _is_time_column(node.this, tc) and not _is_time_column(
            node.expression, tc
        ):
            return True
    for node in stmt.find_all(exp.GT, exp.GTE):
        if _is_time_column(node.expression, tc) and not _is_time_column(
            node.this, tc
        ):
            return True
    return False


def validate_sql(
    sql: str,
    allowlist: set[str] | None = None,
    *,
    event_time_views: set[str] | frozenset[str] | None = None,
    time_columns: set[str] | frozenset[str] | None = None,
    default_limit: int = DEFAULT_ROW_LIMIT,
) -> PolicyReport:
    """Validate candidate agent SQL against the step 5 policy.

    Returns a PolicyReport. report.ok is True only when every check passes;
    report.final_sql always carries an explicit LIMIT (injected when the
    input had none) and report.ast_sha256 is a hash of the canonical SQL
    regenerated from the AST, so it is stable across whitespace and keyword
    case changes. The hash feeds query_traces.sql_ast_sha256.

    allowlist defaults to fmi.db.views.ALLOWLISTED_VIEWS when that module is
    importable, otherwise to the naming rule that read views are the only
    referencable relations and are named v_*.
    """
    violations: list[str] = []
    notes: list[str] = []

    try:
        statements = [s for s in sqlglot.parse(sql, read="duckdb") if s is not None]
    except sqlglot.errors.ParseError as err:
        return PolicyReport(
            ok=False,
            violations=[f"SQL failed to parse as DuckDB: {err}"],
            final_sql=sql,
            ast_sha256=_sha256(sql.strip()),
        )

    if len(statements) != 1:
        return PolicyReport(
            ok=False,
            violations=[
                f"exactly one statement is allowed, found {len(statements)}"
            ],
            final_sql=sql,
            ast_sha256=_sha256(sql.strip()),
        )

    stmt = statements[0]

    if not isinstance(stmt, exp.Select):
        return PolicyReport(
            ok=False,
            violations=[
                "top-level statement must be a single SELECT, "
                f"got {type(stmt).__name__}"
            ],
            final_sql=stmt.sql(dialect="duckdb"),
            ast_sha256=_sha256(stmt.sql(dialect="duckdb")),
        )

    if stmt.args.get("into") is not None:
        violations.append("SELECT INTO is a write and is not allowed")

    # Reject any write or state-changing node anywhere in the tree. This
    # also covers writes hidden inside CTE definitions or subqueries.
    for node_type in _WRITE_NODES:
        found = stmt.find(node_type)
        if found is not None:
            violations.append(
                f"write or state-changing expression is not allowed: "
                f"{type(found).__name__}"
            )

    # Collect CTE names. The names themselves are legal table references;
    # their definitions were already scanned for writes above and their
    # inner table references are scanned below.
    cte_names = {cte.alias_or_name for cte in stmt.find_all(exp.CTE)}

    if allowlist is None:
        allowlist = _default_allowlist()

    referenced: set[str] = set()
    for table in stmt.find_all(exp.Table):
        source = table.this
        if not isinstance(source, exp.Identifier):
            violations.append(
                "only plain view references are allowed in FROM, got: "
                f"{table.sql(dialect='duckdb')}"
            )
            continue
        if table.db or table.catalog:
            violations.append(
                f"qualified table reference is not allowed: "
                f"{table.sql(dialect='duckdb')}"
            )
            continue
        name = table.name
        if name in cte_names:
            continue
        referenced.add(name)
        if not _table_is_allowed(name, allowlist):
            violations.append(f"table is not on the read allowlist: {name}")

    for func in stmt.find_all(exp.Func):
        fname = _function_name(func)
        if fname in DANGEROUS_FUNCTIONS:
            violations.append(f"function is not allowed: {fname}")

    if event_time_views is None:
        event_time_views = _default_event_time_views()
    if time_columns is None:
        time_columns = TIME_PREDICATE_COLUMNS

    event_views_used = sorted(referenced & set(event_time_views))
    if event_views_used and not _has_time_upper_bound(stmt, set(time_columns)):
        violations.append(
            "query touches event-time views without an explicit upper time "
            f"bound (point-in-time cutoff): {', '.join(event_views_used)}"
        )

    injected_limit = False
    if stmt.args.get("limit") is None:
        stmt = stmt.limit(default_limit)
        injected_limit = True
        notes.append(f"LIMIT {default_limit} injected; no row limit supplied")

    final_sql = stmt.sql(dialect="duckdb")
    return PolicyReport(
        ok=not violations,
        violations=violations,
        final_sql=final_sql,
        ast_sha256=_sha256(final_sql),
        notes=notes,
        injected_limit=injected_limit,
    )
