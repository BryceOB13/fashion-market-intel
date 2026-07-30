"""Local Reddit archive connector (Source Overview: Reddit archive).

Reads the existing owned parquet archive at settings.reddit_archive_dir
(capture_method local_archive, availability Local) with duckdb. The
archive layout is two parquet subdirectories, comments/ and
submissions/, as produced by the streetwear-trend-detector subset.

Rows are yielded in the fact_social_mention shape from the Source
Mappings sheet Reddit rows: event_id (existing archive key), created_at
(event time for no-lookahead joins), community, text (title/body, source
language preserved verbatim) and engagement (score and comment count as
event-time snapshot values).

The archive preserves the subreddit display case, so filters compare on
lower(subreddit). A missing archive directory is a normal condition:
available is False and every query returns an empty list rather than
raising, so pipelines degrade gracefully on machines without the data.
On cloud-synced machines, dataless placeholder files are excluded from the
DuckDB file list instead of blocking a query indefinitely; detector-status
reports the resulting materialized-file coverage explicitly.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fmi.config import settings
from fmi.integrations.streetwear_detector import is_materialized_file

SUBMISSIONS_DIR = "submissions"
COMMENTS_DIR = "comments"

# Candidate archive columns, probed per parquet directory so slightly
# different exports still map. Missing fields stay None, never guessed.
_ID_COLUMNS = ("id", "name")
_CREATED_EPOCH_COLUMNS = ("created_utc", "created")
_CREATED_TS_COLUMNS = ("created_at",)
_SCORE_COLUMNS = ("score", "ups")
_NUM_COMMENTS_COLUMNS = ("num_comments",)


def _quote(path: str) -> str:
    return "'" + path.replace("'", "''") + "'"


class RedditLocalArchive:
    """duckdb read helpers over the local parquet Reddit archive."""

    def __init__(self, archive_dir: str | Path | None = None) -> None:
        self.archive_dir = (
            Path(archive_dir) if archive_dir is not None else settings.reddit_archive_dir
        )
        self._conn = None

    # Availability -----------------------------------------------------

    def _kind_dir(self, kind: str) -> Path:
        return self.archive_dir / kind

    def _kind_available(self, kind: str) -> bool:
        return bool(self._paths(kind))

    @property
    def available(self) -> bool:
        """True when at least one parquet subdirectory has data."""
        return self._kind_available(SUBMISSIONS_DIR) or self._kind_available(COMMENTS_DIR)

    # duckdb plumbing ---------------------------------------------------

    def _connect(self):
        import duckdb

        if self._conn is None:
            self._conn = duckdb.connect(":memory:")
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _paths(self, kind: str) -> tuple[Path, ...]:
        directory = self._kind_dir(kind)
        if not directory.is_dir():
            return ()
        return tuple(
            path
            for path in sorted(directory.rglob("*.parquet"))
            if is_materialized_file(path)
        )

    def _read_argument(self, kind: str) -> str:
        paths = self._paths(kind)
        if len(paths) == 1:
            return _quote(str(paths[0]))
        return "[" + ", ".join(_quote(str(path)) for path in paths) + "]"

    def _schema(self, kind: str) -> dict[str, str]:
        conn = self._connect()
        described = conn.execute(
            f"DESCRIBE SELECT * FROM read_parquet({self._read_argument(kind)})"
        ).fetchall()
        return {str(row[0]): str(row[1]).upper() for row in described}

    def _columns(self, kind: str) -> list[str]:
        return list(self._schema(kind))

    @staticmethod
    def _first(available: list[str], candidates: tuple[str, ...]) -> str | None:
        for name in candidates:
            if name in available:
                return name
        return None

    def _query(
        self,
        kind: str,
        record_type: str,
        text_expr_builder,
        subreddits: str | list[str] | None,
        start: datetime | None,
        end: datetime | None,
        limit: int | None,
    ) -> list[dict]:
        if not self._kind_available(kind):
            return []
        schema = self._schema(kind)
        columns = list(schema)

        id_col = self._first(columns, _ID_COLUMNS)
        if id_col is None or "subreddit" not in columns:
            return []

        epoch_col = self._first(columns, _CREATED_EPOCH_COLUMNS)
        ts_col = self._first(columns, _CREATED_TS_COLUMNS)
        if epoch_col is not None:
            source_type = schema[epoch_col]
            if source_type.startswith("TIMESTAMP WITH TIME ZONE"):
                created_expr = epoch_col
            elif source_type.startswith("TIMESTAMP"):
                created_expr = f"({epoch_col} AT TIME ZONE 'UTC')"
            else:
                created_expr = f"to_timestamp({epoch_col})"
        elif ts_col is not None:
            source_type = schema[ts_col]
            created_expr = (
                ts_col
                if source_type.startswith("TIMESTAMP WITH TIME ZONE")
                else f"({ts_col} AT TIME ZONE 'UTC')"
            )
        else:
            return []

        score_col = self._first(columns, _SCORE_COLUMNS)
        num_comments_col = self._first(columns, _NUM_COMMENTS_COLUMNS)
        score_expr = score_col if score_col else "NULL"
        num_comments_expr = num_comments_col if num_comments_col else "NULL"
        text_expr = text_expr_builder(columns)

        sql = (
            f"SELECT {id_col} AS event_id, {created_expr} AS created_at, "
            f"subreddit AS community, {text_expr} AS text, "
            f"{score_expr} AS score, {num_comments_expr} AS num_comments "
            f"FROM read_parquet({self._read_argument(kind)})"
        )
        clauses: list[str] = []
        params: list[Any] = []
        if subreddits is not None:
            names = [subreddits] if isinstance(subreddits, str) else list(subreddits)
            placeholders = ", ".join("?" for _ in names)
            clauses.append(f"lower(subreddit) IN ({placeholders})")
            params.extend(name.lower() for name in names)
        if start is not None:
            clauses.append(f"{created_expr} >= ?")
            params.append(start)
        if end is not None:
            # Inclusive upper bound: a signal computed as of end may use
            # only events available by then (no lookahead).
            clauses.append(f"{created_expr} <= ?")
            params.append(end)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at, event_id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))

        conn = self._connect()
        out: list[dict] = []
        for event_id, created_at, community, text, score, num_comments in conn.execute(
            sql, params
        ).fetchall():
            if isinstance(created_at, datetime):
                created_at = (
                    created_at.replace(tzinfo=timezone.utc)
                    if created_at.tzinfo is None
                    else created_at.astimezone(timezone.utc)
                )
            engagement: dict[str, Any] = {}
            if score is not None:
                engagement["score"] = score
            if num_comments is not None:
                engagement["num_comments"] = num_comments
            out.append(
                {
                    "source": "Reddit",
                    "source_record_type": record_type,
                    "event_id": str(event_id),
                    "created_at": created_at,
                    "community": community,
                    "text": text,
                    "engagement": engagement,
                }
            )
        return out

    # Public read helpers ----------------------------------------------

    def submissions(
        self,
        subreddits: str | list[str] | None = None,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> list[dict]:
        """Submissions as fact_social_mention rows (record type post).

        Text keeps the source language verbatim: title and selftext
        joined with a blank line when both exist.
        """

        def text_expr(columns: list[str]) -> str:
            parts = [c for c in ("title", "selftext") if c in columns]
            if not parts:
                return "NULL"
            if len(parts) == 1:
                return parts[0]
            return (
                "concat_ws(chr(10) || chr(10), "
                + ", ".join(f"nullif({c}, '')" for c in parts)
                + ")"
            )

        return self._query(SUBMISSIONS_DIR, "post", text_expr, subreddits, start, end, limit)

    def comments(
        self,
        subreddits: str | list[str] | None = None,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> list[dict]:
        """Comments as fact_social_mention rows (record type comment)."""

        def text_expr(columns: list[str]) -> str:
            return "body" if "body" in columns else "NULL"

        return self._query(COMMENTS_DIR, "comment", text_expr, subreddits, start, end, limit)

    def mentions(
        self,
        subreddits: str | list[str] | None = None,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> list[dict]:
        """Submissions and comments merged, ordered by created_at."""
        rows = self.submissions(subreddits, start=start, end=end, limit=limit)
        rows += self.comments(subreddits, start=start, end=end, limit=limit)
        rows.sort(key=lambda r: (r["created_at"], r["event_id"]))
        if limit is not None:
            rows = rows[:limit]
        return rows
