"""Tests for the local Reddit archive connector (Source Overview: Reddit archive).

The tests write a synthetic parquet archive with duckdb COPY, so they
run anywhere without the real streetwear-trend-detector dataset. Covers
lower(subreddit) filtering, the fact_social_mention row shape, the
inclusive no-lookahead end bound and graceful missing-directory behavior.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from fmi.capture.imports.reddit_local import RedditLocalArchive


def _utc(*args) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


T_S1 = _utc(2026, 6, 1, 12, 0, 0)
T_C1 = _utc(2026, 6, 1, 13, 0, 0)
T_S2 = _utc(2026, 6, 2, 12, 0, 0)
T_C2 = _utc(2026, 6, 2, 13, 0, 0)
T_S3 = _utc(2026, 6, 3, 12, 0, 0)


def _epoch(dt: datetime) -> int:
    return int(dt.timestamp())


@pytest.fixture()
def archive_dir(tmp_path: Path) -> Path:
    import duckdb

    root = tmp_path / "archive"
    (root / "submissions").mkdir(parents=True)
    (root / "comments" / "nested").mkdir(parents=True)

    con = duckdb.connect()
    submissions_sql = f"""
        SELECT * FROM (VALUES
            ('s1', 'Streetwear', {_epoch(T_S1)}, 'Raf Simons bomber',
             'found at a flea market', 42, 7),
            ('s2', 'FashionReps', {_epoch(T_S2)}, 'QC thread', '', 5, 1),
            ('s3', 'Streetwear', {_epoch(T_S3)}, 'Archive grail', NULL, 9, 0)
        ) AS t(id, subreddit, created_utc, title, selftext, score, num_comments)
    """
    comments_sql = f"""
        SELECT * FROM (VALUES
            ('t1_c1', 'Streetwear', {_epoch(T_C1)}, 'grail status', 12),
            ('t1_c2', 'supremeclothing', {_epoch(T_C2)}, 'retro heat', 3)
        ) AS t(id, subreddit, created_utc, body, score)
    """
    con.execute(
        f"COPY ({submissions_sql}) TO '{root / 'submissions' / 'part.parquet'}' "
        "(FORMAT PARQUET)"
    )
    # Nested file exercises the recursive glob.
    con.execute(
        f"COPY ({comments_sql}) TO '{root / 'comments' / 'nested' / 'part.parquet'}' "
        "(FORMAT PARQUET)"
    )
    con.close()
    return root


# Graceful degradation ---------------------------------------------------


def test_missing_directory_is_a_normal_condition(tmp_path):
    archive = RedditLocalArchive(tmp_path / "does-not-exist")
    assert archive.available is False
    assert archive.submissions() == []
    assert archive.comments() == []
    assert archive.mentions() == []


def test_empty_directories_report_unavailable(tmp_path):
    root = tmp_path / "archive"
    (root / "submissions").mkdir(parents=True)
    (root / "comments").mkdir(parents=True)
    archive = RedditLocalArchive(root)
    assert archive.available is False
    assert archive.mentions() == []


def test_dataless_placeholders_are_excluded(monkeypatch, archive_dir):
    """Cloud-sync placeholders never enter DuckDB's file list."""
    from fmi.capture.imports import reddit_local

    actual = reddit_local.is_materialized_file
    monkeypatch.setattr(
        reddit_local,
        "is_materialized_file",
        lambda path: actual(path) and "submissions" not in path.parts,
    )
    archive = RedditLocalArchive(archive_dir)
    # submissions/part.parquet is treated as offloaded, while the nested
    # comments partition remains locally readable.
    assert archive.submissions() == []
    assert [row["event_id"] for row in archive.comments()] == ["t1_c1", "t1_c2"]


# Row shape --------------------------------------------------------------


def test_submissions_map_to_fact_social_mention_shape(archive_dir):
    rows = RedditLocalArchive(archive_dir).submissions()
    assert [r["event_id"] for r in rows] == ["s1", "s2", "s3"]
    row = rows[0]
    assert row["source"] == "Reddit"
    assert row["source_record_type"] == "post"
    assert row["community"] == "Streetwear"
    assert row["created_at"] == T_S1
    assert row["created_at"].tzinfo is not None
    assert row["text"] == "Raf Simons bomber\n\nfound at a flea market"
    assert row["engagement"] == {"score": 42, "num_comments": 7}


def test_submission_text_falls_back_to_title_alone(archive_dir):
    rows = RedditLocalArchive(archive_dir).submissions()
    by_id = {r["event_id"]: r for r in rows}
    # Empty-string and NULL selftext both collapse to the title verbatim.
    assert by_id["s2"]["text"] == "QC thread"
    assert by_id["s3"]["text"] == "Archive grail"


def test_comments_map_with_body_and_partial_engagement(archive_dir):
    rows = RedditLocalArchive(archive_dir).comments()
    assert [r["event_id"] for r in rows] == ["t1_c1", "t1_c2"]
    row = rows[0]
    assert row["source_record_type"] == "comment"
    assert row["text"] == "grail status"
    # No num_comments column in the comments export: the key is absent,
    # never guessed.
    assert row["engagement"] == {"score": 12}


# Subreddit filtering ----------------------------------------------------


def test_subreddit_filter_compares_on_lowercase(archive_dir):
    archive = RedditLocalArchive(archive_dir)
    for query in ("streetwear", "STREETWEAR", "Streetwear"):
        rows = archive.submissions(query)
        assert [r["event_id"] for r in rows] == ["s1", "s3"], query
    # The archive's display case is preserved in the output.
    assert {r["community"] for r in archive.submissions("streetwear")} == {"Streetwear"}
    assert [r["event_id"] for r in archive.comments("SUPREMEclothing")] == ["t1_c2"]


def test_subreddit_filter_accepts_a_list(archive_dir):
    rows = RedditLocalArchive(archive_dir).mentions(["STREETWEAR", "FashionReps"])
    assert [r["event_id"] for r in rows] == ["s1", "t1_c1", "s2", "s3"]


# Time bounds and limits -------------------------------------------------


def test_end_bound_is_inclusive_and_blocks_lookahead(archive_dir):
    archive = RedditLocalArchive(archive_dir)
    rows = archive.submissions(end=T_S2)
    # An event exactly at the as-of instant is available; anything later
    # never leaks into a point-in-time query.
    assert [r["event_id"] for r in rows] == ["s1", "s2"]


def test_start_bound(archive_dir):
    rows = RedditLocalArchive(archive_dir).submissions(start=T_S2)
    assert [r["event_id"] for r in rows] == ["s2", "s3"]


def test_limit(archive_dir):
    rows = RedditLocalArchive(archive_dir).submissions(limit=1)
    assert [r["event_id"] for r in rows] == ["s1"]


def test_mentions_merges_and_orders_by_created_at(archive_dir):
    rows = RedditLocalArchive(archive_dir).mentions()
    assert [r["event_id"] for r in rows] == ["s1", "t1_c1", "s2", "t1_c2", "s3"]
    assert [r["event_id"] for r in RedditLocalArchive(archive_dir).mentions(limit=3)] == [
        "s1",
        "t1_c1",
        "s2",
    ]


# Schema probing ---------------------------------------------------------


def test_alternate_columns_name_and_created_at_timestamp(tmp_path):
    import duckdb

    root = tmp_path / "alt-archive"
    (root / "submissions").mkdir(parents=True)
    con = duckdb.connect()
    con.execute(
        f"""
        COPY (
            SELECT * FROM (VALUES
                ('t3_x1', 'Streetwear', TIMESTAMP '2026-06-01 12:00:00', 'Alt title')
            ) AS t(name, subreddit, created_at, title)
        ) TO '{root / "submissions" / "part.parquet"}' (FORMAT PARQUET)
        """
    )
    con.close()

    rows = RedditLocalArchive(root).submissions()
    assert len(rows) == 1
    row = rows[0]
    assert row["event_id"] == "t3_x1"
    # A naive archive timestamp is anchored to UTC, never local time.
    assert row["created_at"] == T_S1
    assert row["created_at"].tzinfo == timezone.utc
    assert row["text"] == "Alt title"
    assert row["engagement"] == {}


def test_created_utc_timestamp_is_not_reinterpreted_as_epoch(tmp_path):
    """The real detector archive names a TIMESTAMP column created_utc."""
    import duckdb

    root = tmp_path / "timestamp-created-utc"
    (root / "submissions").mkdir(parents=True)
    con = duckdb.connect()
    con.execute(
        f"""
        COPY (
            SELECT * FROM (VALUES
                ('utc1', 'Streetwear', TIMESTAMP '2026-06-01 12:00:00', 'UTC title')
            ) AS t(id, subreddit, created_utc, title)
        ) TO '{root / "submissions" / "part.parquet"}' (FORMAT PARQUET)
        """
    )
    con.close()

    row = RedditLocalArchive(root).submissions()[0]
    assert row["created_at"] == T_S1
    assert row["created_at"].tzinfo == timezone.utc
