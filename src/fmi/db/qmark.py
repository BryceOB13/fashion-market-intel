"""Qmark placeholder threading for the packaged SQL templates.

Why qmark and not named parameters: DuckDB executes ? natively and the
PostgreSQL adapter (fmi.db.connection._qmark_to_percent) translates only
?, so qmark is the single placeholder style that reaches both engines.
The $-named style the templates used before 2026-08 was DuckDB-only and
failed on Postgres before the first row.

Positional placeholders normally cost readability and invite ordering
bugs, so the templates are required to annotate every placeholder with
its name in an adjacent block comment:

    WHERE s.observed_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)

bind_names() derives the bind order mechanically from those markers.
Callers keep passing name-keyed dicts; nothing hand-maintains an
ordering that could drift from the statement text, and a template with a
bare, unnamed ? is rejected loudly rather than bound by guesswork.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

_MARKER = re.compile(r"\?\s*/\*\s*([A-Za-z_][A-Za-z0-9_]*)\s*\*/")


def _strip_literals_and_line_comments(sql: str) -> str:
    """Blank out quoted literals and -- comments, keeping /*...*/ markers.

    A ? inside a string literal (or a question mark in prose inside a line
    comment) is text, not a placeholder; blanking those regions with
    spaces preserves every offset so marker positions still line up with
    the original statement.
    """
    out = list(sql)
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch in ("'", '"'):
            quote = ch
            out[i] = " "
            i += 1
            while i < n:
                out[i] = " "
                if sql[i] == quote:
                    # Doubled quote reads as close-then-reopen; blanking
                    # both keeps the scan correct either way.
                    i += 1
                    break
                i += 1
        elif ch == "-" and i + 1 < n and sql[i + 1] == "-":
            while i < n and sql[i] != "\n":
                out[i] = " "
                i += 1
        else:
            i += 1
    return "".join(out)


def strip_comments(sql: str) -> str:
    """Return the statement with -- and /*...*/ comments removed.

    Comments never reach the engine, only humans: the Postgres adapter's
    quote scanner reads a prose apostrophe inside a comment as a string
    opener and then swallows real ? placeholders, and psycopg's own
    format parser rejects a literal % in the statement text. Both are
    comment-only hazards, so execution strips comments after bind_names
    has read the /*name*/ markers from the raw template. Quoted literals
    pass through untouched.
    """
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                out.append(sql[i])
                if sql[i] == quote:
                    i += 1
                    break
                i += 1
        elif ch == "-" and i + 1 < n and sql[i + 1] == "-":
            while i < n and sql[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
            i += 2
            while i + 1 < n and not (sql[i] == "*" and sql[i + 1] == "/"):
                i += 1
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def bind_names(sql: str) -> tuple[str, ...]:
    """Placeholder names in statement order, one entry per occurrence.

    Raises ValueError for any ? that lacks a /*name*/ marker: an unnamed
    positional placeholder in a shared template is exactly the silent
    ordering hazard this module exists to prevent.
    """
    stripped = _strip_literals_and_line_comments(sql)
    names: list[str] = []
    for match in re.finditer(r"\?", stripped):
        marker = _MARKER.match(stripped, match.start())
        if marker is None:
            line = stripped.count("\n", 0, match.start()) + 1
            raise ValueError(
                f"unnamed ? placeholder at line {line}; every template "
                "placeholder must carry a /*name*/ marker"
            )
        names.append(marker.group(1))
    return tuple(names)


def positional_binds(sql: str, binds: Mapping[str, Any]) -> list[Any]:
    """Thread a name-keyed bind dict into the template's positional order.

    Strict in both directions, matching how DuckDB treated named
    parameters: a name the template needs but the dict lacks raises
    KeyError, and a dict key no placeholder consumes raises ValueError,
    because a silently ignored bind is almost always a caller bug.
    """
    names = bind_names(sql)
    missing = sorted(set(names) - set(binds))
    if missing:
        raise KeyError(f"template placeholders without binds: {missing}")
    unused = sorted(set(binds) - set(names))
    if unused:
        raise ValueError(f"binds without template placeholders: {unused}")
    return [binds[name] for name in names]


_DOLLAR_PARAM = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*")


def fetch_rows(
    conn: Any, sql: str, binds: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Execute one template with named binds and return dict rows.

    Two template protocols are recognized, explicitly, per statement:

    - qmark with /*name*/ markers: threaded positionally; runs on both
      engines. This is the target protocol for every packaged template.
    - $-named parameters (transitional, 2026-08): executed with the dict
      as DuckDB named parameters, exactly as before the qmark migration.
      fmi.rank still authors its templates this way and imports this
      function through fmi.analytics.clusters, so removing the path here
      would break a package this module does not own. The path stays
      DuckDB-only -- Postgres rejects $name -- which is precisely the
      limitation the qmark protocol removes; convert, don't extend.

    A template that mixes both styles is refused loudly.

    The Postgres adapter translates qmark at its connection-level
    execute() only; a raw cursor obtained through attribute proxying
    would hand untranslated ? to psycopg. So on the adapter this executes
    through the connection, while on DuckDB it keeps the historical
    its-own-cursor behavior so an in-flight result on the caller's
    connection is never clobbered.
    """
    from fmi.db.connection import PostgresConnectionAdapter

    names = bind_names(sql)
    dollar_named = bool(_DOLLAR_PARAM.search(_strip_literals_and_line_comments(sql)))
    if names and dollar_named:
        raise ValueError(
            "template mixes qmark /*name*/ markers with $-named parameters; "
            "use one protocol per statement"
        )

    if dollar_named:
        cursor = conn.cursor()
        try:
            result = cursor.execute(sql, dict(binds))
            columns = [d[0] for d in result.description]
            return [dict(zip(columns, row)) for row in result.fetchall()]
        finally:
            cursor.close()

    params = positional_binds(sql, binds)
    sql = strip_comments(sql)
    if isinstance(conn, PostgresConnectionAdapter):
        cursor = conn.execute(sql, params) if params else conn.execute(sql)
        try:
            columns = [d[0] for d in cursor.description]
            return [dict(zip(columns, row)) for row in cursor.fetchall()]
        finally:
            cursor.close()
    cursor = conn.cursor()
    try:
        result = cursor.execute(sql, params) if params else cursor.execute(sql)
        columns = [d[0] for d in result.description]
        return [dict(zip(columns, row)) for row in result.fetchall()]
    finally:
        cursor.close()
