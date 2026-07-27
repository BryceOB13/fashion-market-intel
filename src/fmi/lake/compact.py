"""Compaction: fixing the small-file problem before it eats the read path.

A harvest that writes one Parquet file per batch per partition leaves a
partition with hundreds of small files, and at ~830k rows/day (the verified
Poshmark brand-hub rate) that is thousands of file opens per query. Merging
them into one file per partition is what keeps a scan cheap.

Crash safety
------------
The order is: write the merged file into a staging directory outside the
table, verify its row count equals the sum of the inputs, atomically move it
into the partition, and only then move the inputs away and delete them.

Every failure mode leaves readable data:

- crash before the move: inputs are untouched, and the staged file is
  invisible to every scan because it lives under `<lake>/_compaction/`,
  which the reader skips.
- crash between the move and the input removal: the merged file and its
  inputs both exist, so a scan double-counts those rows until compaction is
  rerun or the leftovers are cleared. Nothing is lost; `abandoned_compactions`
  reports staging directories that outlived their run.
- verification failure: the staged file is deleted and the inputs stay.

Nothing here rewrites values. Compaction is a pure file-level merge: same
rows, same columns, one file.
"""

from __future__ import annotations

import os
import shutil
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fmi.lake.reader import PartitionDir, lake_tables, partition_dirs
from fmi.lake.writer import (
    COMPACTION_DIRNAME,
    PARQUET_SUFFIX,
    LakeError,
    lake_root,
    quote_path,
    table_dir,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    import duckdb

# A file below this size is "small": worth merging with its neighbours.
SMALL_FILE_BYTES = 16 * 1024 * 1024
# One partition needs compaction once it holds this many small files.
MIN_SMALL_FILES = 2


class CompactionError(LakeError):
    """A compaction was refused or failed verification; inputs are intact."""


@dataclass(frozen=True)
class PartitionStats:
    partition: str
    path: Path
    files: int
    bytes: int
    small_files: int
    needs_compaction: bool
    rows: int | None = None

    @property
    def avg_file_bytes(self) -> float:
        return self.bytes / self.files if self.files else 0.0


@dataclass(frozen=True)
class LakeStats:
    table: str
    partitions: tuple[PartitionStats, ...]
    files: int
    bytes: int
    rows: int | None = None

    @property
    def avg_file_bytes(self) -> float:
        return self.bytes / self.files if self.files else 0.0

    @property
    def needs_compaction(self) -> tuple[str, ...]:
        return tuple(p.partition for p in self.partitions if p.needs_compaction)

    @property
    def files_per_partition(self) -> dict[str, int]:
        return {p.partition: p.files for p in self.partitions}


@dataclass(frozen=True)
class CompactResult:
    table: str
    partition: str
    input_files: tuple[Path, ...]
    input_rows: int
    output_file: Path | None
    output_rows: int
    bytes_before: int
    bytes_after: int
    removed: tuple[Path, ...]
    skipped: bool = False
    reason: str | None = None

    @property
    def files_removed(self) -> int:
        return len(self.removed)


def _conn(conn: duckdb.DuckDBPyConnection | None) -> tuple[duckdb.DuckDBPyConnection, bool]:
    if conn is not None:
        return conn, False
    import duckdb as _duckdb

    fresh = _duckdb.connect(":memory:")
    fresh.execute("SET TimeZone='UTC'")
    return fresh, True


def stats(
    table: str | None = None,
    root: str | Path | None = None,
    small_file_bytes: int = SMALL_FILE_BYTES,
    min_small_files: int = MIN_SMALL_FILES,
    count_rows: bool = False,
    conn: duckdb.DuckDBPyConnection | None = None,
) -> LakeStats | tuple[LakeStats, ...]:
    """Files per partition, average file size, and what needs compaction.

    count_rows=True adds row counts, which means reading every file's
    metadata; it is off by default so stats() stays a filesystem walk.
    """
    if table is None:
        return tuple(
            stats(
                name,
                root=root,
                small_file_bytes=small_file_bytes,
                min_small_files=min_small_files,
                count_rows=count_rows,
                conn=conn,
            )
            for name in lake_tables(root)
        )
    base = table_dir(table, root)
    dirs = partition_dirs(table, root)
    connection, owned = _conn(conn) if count_rows else (None, False)
    try:
        partitions: list[PartitionStats] = []
        for directory in dirs:
            sizes = [path.stat().st_size for path in directory.files]
            small = sum(1 for size in sizes if size < small_file_bytes)
            rows = _count_rows(connection, directory.files) if count_rows else None
            partitions.append(
                PartitionStats(
                    partition=directory.relative_to(base),
                    path=directory.path,
                    files=len(directory.files),
                    bytes=sum(sizes),
                    small_files=small,
                    needs_compaction=small >= min_small_files,
                    rows=rows,
                )
            )
    finally:
        if owned and connection is not None:
            connection.close()
    total_rows = (
        sum(p.rows or 0 for p in partitions) if count_rows else None
    )
    return LakeStats(
        table=table,
        partitions=tuple(partitions),
        files=sum(p.files for p in partitions),
        bytes=sum(p.bytes for p in partitions),
        rows=total_rows,
    )


def _file_list_sql(files: Sequence[Path]) -> str:
    return "[" + ", ".join(quote_path(path) for path in files) + "]"


def _count_rows(conn: duckdb.DuckDBPyConnection, files: Sequence[Path]) -> int:
    if not files:
        return 0
    query = (
        f"SELECT count(*) FROM read_parquet({_file_list_sql(files)}, "
        "hive_partitioning=0, union_by_name=true)"
    )
    row = conn.execute(query).fetchone()
    return int(row[0]) if row else 0


def _resolve_partition(
    table: str,
    partition: str | Path | Mapping[str, Any] | PartitionDir,
    root: str | Path | None,
) -> PartitionDir:
    """Accept a relative path, an absolute path, a value mapping or a PartitionDir."""
    base = table_dir(table, root)
    dirs = partition_dirs(table, root)
    if isinstance(partition, PartitionDir):
        return partition
    if isinstance(partition, Mapping):
        wanted = {str(k): str(v) for k, v in partition.items()}
        matches = [d for d in dirs if wanted.items() <= {k: v for k, v in d.values}.items()]
        if len(matches) != 1:
            raise CompactionError(
                f"partition {partition!r} matched {len(matches)} directories in {table}; "
                "pass the exact relative path"
            )
        return matches[0]
    path = Path(partition)
    target = path if path.is_absolute() else base / path
    target = target.resolve()
    for directory in dirs:
        if directory.path.resolve() == target:
            return directory
    raise CompactionError(f"partition {str(partition)!r} holds no Parquet files in {table}")


def compact_partition(
    table: str,
    partition: str | Path | Mapping[str, Any] | PartitionDir,
    root: str | Path | None = None,
    conn: duckdb.DuckDBPyConnection | None = None,
    compression: str = "zstd",
    row_group_size: int | None = None,
    keep_inputs: bool = False,
) -> CompactResult:
    """Merge one partition's Parquet files into a single verified file.

    Returns a skipped result when the partition holds fewer than two files.
    keep_inputs=True does the merge and verification but leaves the inputs in
    place, which is only useful for inspection: a scan would double-count.
    """
    directory = _resolve_partition(table, partition, root)
    base = table_dir(table, root)
    label = directory.relative_to(base)
    inputs = tuple(directory.files)
    bytes_before = sum(path.stat().st_size for path in inputs)
    if len(inputs) < 2:
        return CompactResult(
            table=table,
            partition=label,
            input_files=inputs,
            input_rows=0,
            output_file=inputs[0] if inputs else None,
            output_rows=0,
            bytes_before=bytes_before,
            bytes_after=bytes_before,
            removed=(),
            skipped=True,
            reason="nothing to merge: fewer than two files",
        )

    connection, owned = _conn(conn)
    staging = lake_root(root) / COMPACTION_DIRNAME / f"{table}-{uuid.uuid4().hex[:12]}"
    staged = staging / ("merged" + PARQUET_SUFFIX)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    final = directory.path / f"part-{stamp}-compact-{uuid.uuid4().hex[:12]}{PARQUET_SUFFIX}"
    try:
        staging.mkdir(parents=True, exist_ok=True)
        input_rows = _count_rows(connection, inputs)
        options = ["FORMAT PARQUET", f"COMPRESSION {compression.upper()}"]
        if row_group_size:
            options.append(f"ROW_GROUP_SIZE {int(row_group_size)}")
        connection.execute(
            f"COPY (SELECT * FROM read_parquet({_file_list_sql(inputs)}, "
            f"hive_partitioning=0, union_by_name=true)) TO {quote_path(staged)} "
            f"({', '.join(options)})"
        )
        output_rows = _count_rows(connection, [staged])
        if output_rows != input_rows:
            raise CompactionError(
                f"{table}/{label}: merged file has {output_rows} rows but its "
                f"{len(inputs)} inputs have {input_rows}; inputs left untouched"
            )
        # Publish first, then retire the inputs. See the module docstring on
        # why this order is the safe one.
        os.replace(staged, final)
        removed: list[Path] = []
        if not keep_inputs:
            retired = staging / "inputs"
            retired.mkdir(parents=True, exist_ok=True)
            for path in inputs:
                os.replace(path, retired / path.name)
                removed.append(path)
        bytes_after = final.stat().st_size
        return CompactResult(
            table=table,
            partition=label,
            input_files=inputs,
            input_rows=input_rows,
            output_file=final,
            output_rows=output_rows,
            bytes_before=bytes_before,
            bytes_after=bytes_after,
            removed=tuple(removed),
        )
    except Exception as exc:
        staged.unlink(missing_ok=True)
        if isinstance(exc, CompactionError):
            raise
        raise CompactionError(f"{table}/{label}: compaction failed: {exc}") from exc
    finally:
        # Only tear the staging directory down once its contents are either
        # published (merged file) or retired (inputs). Anything left behind is
        # deliberate evidence for abandoned_compactions().
        if staging.exists() and not staged.exists():
            shutil.rmtree(staging, ignore_errors=True)
        if owned:
            connection.close()


def compact_table(
    table: str,
    root: str | Path | None = None,
    conn: duckdb.DuckDBPyConnection | None = None,
    small_file_bytes: int = SMALL_FILE_BYTES,
    min_small_files: int = MIN_SMALL_FILES,
    compression: str = "zstd",
) -> tuple[CompactResult, ...]:
    """Compact every partition of a table that stats() flags."""
    table_stats = stats(
        table,
        root=root,
        small_file_bytes=small_file_bytes,
        min_small_files=min_small_files,
    )
    assert isinstance(table_stats, LakeStats)
    connection, owned = _conn(conn)
    try:
        return tuple(
            compact_partition(
                table,
                partition,
                root=root,
                conn=connection,
                compression=compression,
            )
            for partition in table_stats.needs_compaction
        )
    finally:
        if owned:
            connection.close()


def abandoned_compactions(root: str | Path | None = None) -> tuple[Path, ...]:
    """Staging directories left by a crashed compaction, newest last.

    A directory containing `inputs/` means the merged file was published and
    the inputs were retired but not deleted: safe to remove. A directory
    containing `merged.parquet` means the merge never published: also safe to
    remove, since those rows are still in the original files.
    """
    staging_root = lake_root(root) / COMPACTION_DIRNAME
    if not staging_root.exists():
        return ()
    return tuple(sorted((p for p in staging_root.iterdir() if p.is_dir()), key=lambda p: p.name))


def clear_abandoned(root: str | Path | None = None) -> tuple[Path, ...]:
    """Delete leftover staging directories. Returns what was removed."""
    removed = abandoned_compactions(root)
    for path in removed:
        shutil.rmtree(path, ignore_errors=True)
    return removed


__all__ = [
    "MIN_SMALL_FILES",
    "SMALL_FILE_BYTES",
    "CompactResult",
    "CompactionError",
    "LakeStats",
    "PartitionStats",
    "abandoned_compactions",
    "clear_abandoned",
    "compact_partition",
    "compact_table",
    "stats",
]
