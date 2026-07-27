"""Partitioned Parquet lake: the storage layer that makes million-row scale work.

Implements the Architecture sheet storage decision (DuckDB over partitioned
Parquet) and the Table Model sheet's per-table `parquet_partitions` guidance.

Why this package exists
-----------------------
The ingest paths built so far do one INSERT per listing. That is correct and
fine for a few thousand rows, and it is the wrong shape for the volume the
verified Poshmark brand-hub route can produce (48 fully detailed listings per
request, ~830k listings/day at one request per five seconds). At that rate the
write path has to be batched and the read path has to be columnar.

So the flow is: batch rows to Parquet with `LakeWriter` (one file per
partition per batch, Hive-style directories so DuckDB can prune), query the
files in place with `fmi.lake.reader` (projection and filter pushdown, plus
glob narrowing so a date-bounded scan opens fewer files), and periodically
merge the many small files a high-frequency harvest leaves behind with
`fmi.lake.compact`.

Fact separation and point-in-time rules are unchanged by storage. The lake is
a physical layout, never a place where an ask becomes a sale: partition values
are derived from columns the source actually supplied, `as_of` scans apply a
`<=` bound on the table's event-time column, and rows whose event time is
unknown land in DuckDB's `__HIVE_DEFAULT_PARTITION__` sentinel directory
rather than being given an invented timestamp.
"""

from __future__ import annotations

from fmi.lake.compact import (
    CompactionError,
    CompactResult,
    LakeStats,
    PartitionStats,
    abandoned_compactions,
    compact_partition,
    compact_table,
    stats,
)
from fmi.lake.reader import (
    LakeReader,
    LakeReadError,
    PartitionDir,
    Range,
    ScanPlan,
    partition_dirs,
    plan,
    register_views,
    row_count,
    scan,
)
from fmi.lake.writer import (
    HIVE_NULL,
    LakeError,
    LakeWriteError,
    LakeWriter,
    PartitionField,
    WriteResult,
    event_time_column,
    lake_root,
    partition_spec,
    table_dir,
)

__all__ = [
    "HIVE_NULL",
    "CompactResult",
    "CompactionError",
    "LakeError",
    "LakeReadError",
    "LakeReader",
    "LakeStats",
    "LakeWriteError",
    "LakeWriter",
    "PartitionDir",
    "PartitionField",
    "PartitionStats",
    "Range",
    "ScanPlan",
    "WriteResult",
    "abandoned_compactions",
    "compact_partition",
    "compact_table",
    "event_time_column",
    "lake_root",
    "partition_dirs",
    "partition_spec",
    "plan",
    "register_views",
    "row_count",
    "scan",
    "stats",
    "table_dir",
]
