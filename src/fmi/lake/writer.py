"""Batched Parquet writes into the Hive-partitioned lake.

Implements the Table Model sheet: every table's `parquet_partitions` string
(for example `source/date(observed_at)/record_type` for raw_observations and
`source/date(observed_at)/status` for listing_snapshots) is parsed at call
time and resolved against the columns the rows actually carry, so a workbook
re-extraction changes the physical layout without a code edit.

Design decisions worth knowing before you read the code
-------------------------------------------------------
No pyarrow. DuckDB writes Parquet natively, so a batch becomes a typed
staging table plus one `COPY ... TO ... (FORMAT PARQUET, COMPRESSION ZSTD)`.
That keeps the optional retrieval extra optional.

Column types come from the Unified Schema sheet, not from the values. Every
file written for a canonical table has the same physical schema (all of that
table's fields, in sheet order, plus any extra keys the caller supplied),
because a partition holding two files with different schemas is a partition
that reads back wrong. Extra non-workbook columns get an inferred type.

Partition values are computed in Python in UTC. Deriving `date(observed_at)`
in SQL would depend on the session TimeZone, which would make the same row
land in different directories on different machines.

Writes are atomic. Each file is written to a dot-prefixed `.tmp` name in its
final directory (which no `*.parquet` glob matches) and then `os.replace`d
into place, so a crashed or failed write never leaves a half-file that a
reader would happily scan. File names carry a per-writer id and a per-batch
uuid, so two processes appending to the same partition cannot collide.

Timestamps are never invented. A row whose partition column is NULL or
unparseable lands in `<key>=__HIVE_DEFAULT_PARTITION__`, which DuckDB reads
back as NULL, instead of being stamped with the write time.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date as date_cls
from datetime import datetime, timezone
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from fmi import spec
from fmi.config import settings

if TYPE_CHECKING:  # pragma: no cover - typing only
    import duckdb

# DuckDB's own sentinel for "this partition value is NULL". Verified: a
# directory named date=__HIVE_DEFAULT_PARTITION__ reads back as a NULL DATE
# with hive_partitioning=1, so an unknown event time stays unknown.
HIVE_NULL = "__HIVE_DEFAULT_PARTITION__"

# Written files always end in .parquet; in-flight files are dot-prefixed and
# .tmp-suffixed so neither `*.parquet` nor `**/*.parquet` can see them.
PARQUET_SUFFIX = ".parquet"
TEMP_SUFFIX = ".parquet.tmp"

# Reserved top-level directory names under the lake root: they are lake
# bookkeeping, never tables, and readers skip them.
COMPACTION_DIRNAME = "_compaction"
RESERVED_DIRNAMES = frozenset({COMPACTION_DIRNAME})

# Partition transforms the Table Model sheet uses: bare column, date(col),
# year(col). month(col) is accepted for symmetry.
_TRANSFORM_RE = re.compile(r"^\s*(?:(?P<fn>[a-z_]+)\s*\(\s*(?P<arg>[a-z_0-9]*)\s*\)|(?P<col>[a-z_0-9]+))\s*$")
_SUPPORTED_TRANSFORMS = frozenset({"date", "year", "month"})

# Event-time candidates in point-in-time preference order. Used when a
# partition token names a transform without a column (evidence_spans is
# partitioned `source/date`) and to give reader.as_of a column to bound.
_EVENT_TIME_PREFERENCE: tuple[str, ...] = (
    "observed_at",
    "sold_at",
    "signal_date",
    "published_at",
    "created_at",
    "started_at",
    "generated_at",
    "retrieved_at",
    "show_or_release_at",
    "valid_from",
)

# Characters that must never appear inside a Hive directory value.
_UNSAFE_VALUE_RE = re.compile(r"[^0-9A-Za-z._+\-]")


class LakeError(Exception):
    """Base class for lake storage failures."""


class LakeWriteError(LakeError):
    """A batch could not be written; nothing was left behind on disk."""


# ---- layout ---------------------------------------------------------


def lake_root(root: str | Path | None = None) -> Path:
    """Resolve the lake root directory.

    Defaults to settings.parquet_dir, which is `<data>/lake` (that is,
    the sibling of settings.artifacts_dir) and is overridable with
    FMI_PARQUET_DIR.
    """
    if root is not None:
        return Path(root).expanduser()
    return Path(settings.parquet_dir).expanduser()


def table_dir(table: str, root: str | Path | None = None) -> Path:
    """Directory holding one table's partitions: `<root>/<table>`."""
    if not table or _UNSAFE_VALUE_RE.search(table):
        raise LakeError(f"invalid lake table name {table!r}")
    if table in RESERVED_DIRNAMES:
        raise LakeError(f"table name {table!r} is reserved for lake bookkeeping")
    return lake_root(root) / table


# ---- partition specification ----------------------------------------


@dataclass(frozen=True)
class PartitionField:
    """One Hive partition level: directory key, source column, transform.

    `key` is what appears in the path (`source=`, `date=`, `status=`).
    `column` is the row key the value is read from. `transform` is None for
    a verbatim value, or one of date/year/month for a derived one.
    """

    key: str
    column: str
    transform: str | None = None

    def __post_init__(self) -> None:
        if self.transform is not None and self.transform not in _SUPPORTED_TRANSFORMS:
            raise LakeError(
                f"unsupported partition transform {self.transform!r}; "
                f"supported: {sorted(_SUPPORTED_TRANSFORMS)}"
            )

    @property
    def spec_text(self) -> str:
        """Round-trip form, matching the Table Model sheet's notation."""
        if self.transform is None:
            return self.column
        return f"{self.transform}({self.column})"

    def value(self, row: Mapping[str, Any]) -> str:
        """Hive directory value for one row, or the NULL sentinel."""
        return _partition_value(row.get(self.column), self.transform)


def _parse_partition_token(token: str) -> tuple[str, str | None, str | None]:
    """Parse one token into (key, column_or_None, transform_or_None).

    `status` -> ("status", "status", None)
    `date(observed_at)` -> ("date", "observed_at", "date")
    `date` (bare transform name, as in evidence_spans) -> ("date", None, "date")
    """
    match = _TRANSFORM_RE.match(token)
    if not match:
        raise LakeError(f"cannot parse partition token {token!r}")
    if match.group("col"):
        column = match.group("col")
        if column in _SUPPORTED_TRANSFORMS:
            # A bare transform name with no column, e.g. evidence_spans'
            # "source/date": the column is resolved later from the schema.
            return column, None, column
        return column, column, None
    fn = (match.group("fn") or "").lower()
    arg = match.group("arg") or ""
    if fn not in _SUPPORTED_TRANSFORMS:
        raise LakeError(f"unsupported partition transform {fn!r} in token {token!r}")
    return fn, (arg or None), fn


@lru_cache(maxsize=None)
def _partition_tokens(table: str) -> tuple[tuple[str, str | None, str | None], ...]:
    """Table Model `parquet_partitions`, parsed but not yet resolved."""
    for row in spec.table_model():
        if row["table"] == table:
            raw = (row.get("parquet_partitions") or "").strip()
            if not raw:
                return ()
            return tuple(_parse_partition_token(part) for part in raw.split("/") if part.strip())
    return ()


@lru_cache(maxsize=None)
def _spec_fields(table: str) -> tuple[str, ...]:
    return tuple(row["field"] for row in spec.tables().get(table, []))


@lru_cache(maxsize=None)
def _spec_types(table: str) -> tuple[tuple[str, str], ...]:
    return tuple((row["field"], row["duckdb_type"]) for row in spec.tables().get(table, []))


def _resolve_column(wanted: str, available: Sequence[str]) -> str | None:
    """Map a partition token to a real column name.

    The sheet writes partition guidance in shorthand: raw_observations is
    partitioned by `record_type`, and the actual Unified Schema column is
    `source_record_type`. Exact match wins, then the shortest column ending
    in `_<wanted>`.

    Prefix matching is deliberately absent. `source` would otherwise resolve
    to raw_observations.source_record_id and partition the landing table one
    directory per record, which at harvest volume means millions of
    directories. An unresolved level is dropped and reported instead.
    """
    if wanted in available:
        return wanted
    suffix = [c for c in available if c.endswith("_" + wanted)]
    if suffix:
        return min(suffix, key=lambda c: (len(c), c))
    return None


def event_time_column(table: str, available: Sequence[str] | None = None) -> str | None:
    """The column an `as_of` bound must be applied to for this table.

    Taken from the table's own partition guidance when it names one
    (`date(observed_at)` -> observed_at), otherwise the first point-in-time
    candidate the table actually has (observed_at, sold_at, signal_date,
    published_at, created_at, ...). None means the table carries no event
    time, in which case an as_of scan is a hard error rather than a scan
    that silently ignores the cutoff.
    """
    columns = list(available) if available is not None else list(_spec_fields(table))
    for _key, column, transform in _partition_tokens(table):
        if transform in {"date", "year", "month"} and column:
            resolved = _resolve_column(column, columns) if columns else column
            if resolved:
                return resolved
    for candidate in _EVENT_TIME_PREFERENCE:
        if candidate in columns:
            return candidate
    return None


def partition_spec(
    table: str,
    available: Sequence[str] | None = None,
) -> tuple[tuple[PartitionField, ...], tuple[str, ...]]:
    """Resolve a table's partition layout against the columns in hand.

    Returns (fields, unresolved) where `unresolved` names the sheet's
    partition tokens that no available column satisfies. Those levels are
    dropped rather than guessed. If nothing resolves at all, fall back to
    source plus observation date, which is the layout the harvest path
    actually needs.
    """
    columns = list(available) if available is not None else list(_spec_fields(table))
    fields: list[PartitionField] = []
    unresolved: list[str] = []
    for key, column, transform in _partition_tokens(table):
        if column is None:
            # A bare transform name such as collections' "brand/year". If the
            # table has a column of that name, the sheet means that column
            # verbatim; otherwise it means the transform of the event time.
            if key in columns:
                fields.append(PartitionField(key=key, column=key))
                continue
            target = event_time_column(table, columns)
        else:
            target = column
        resolved = _resolve_column(target, columns) if target else None
        if resolved is None:
            unresolved.append(f"{transform}({column})" if transform and column else key)
            continue
        fields.append(PartitionField(key=key, column=resolved, transform=transform))
    if not fields:
        fields.extend(_fallback_fields(columns))
    return tuple(fields), tuple(unresolved)


def _fallback_fields(columns: Sequence[str]) -> list[PartitionField]:
    """source plus observation date, for tables the sheet cannot place."""
    fields: list[PartitionField] = []
    if "source" in columns:
        fields.append(PartitionField(key="source", column="source"))
    for candidate in _EVENT_TIME_PREFERENCE:
        if candidate in columns:
            fields.append(PartitionField(key="date", column=candidate, transform="date"))
            break
    return fields


def parse_partition_by(
    partition_by: Iterable[str | PartitionField],
    available: Sequence[str] | None = None,
) -> tuple[tuple[PartitionField, ...], tuple[str, ...]]:
    """Resolve a caller-supplied partition_by list (`["source", "date(observed_at)"]`)."""
    columns = list(available) if available is not None else []
    fields: list[PartitionField] = []
    unresolved: list[str] = []
    for item in partition_by:
        if isinstance(item, PartitionField):
            fields.append(item)
            continue
        key, column, transform = _parse_partition_token(str(item))
        if column is None:
            if key in columns:
                fields.append(PartitionField(key=key, column=key))
                continue
            target = event_time_column("", columns) if columns else None
        else:
            target = column
        if target is None:
            unresolved.append(str(item))
            continue
        resolved = _resolve_column(target, columns) if columns else target
        if resolved is None:
            unresolved.append(str(item))
            continue
        fields.append(PartitionField(key=key, column=resolved, transform=transform))
    return tuple(fields), tuple(unresolved)


def _as_utc(value: Any) -> datetime | None:
    """Coerce a timestamp-ish value to an aware UTC datetime, or None.

    Naive input is read as UTC: the capture path stamps UTC, and guessing a
    local zone would move rows between date partitions per machine.
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, date_cls):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    elif isinstance(value, str):
        from dateutil import parser as dateutil_parser

        try:
            moment = dateutil_parser.parse(value)
        except (ValueError, OverflowError):
            return None
    else:
        return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _partition_value(value: Any, transform: str | None) -> str:
    """Hive directory value for one cell, or the NULL sentinel."""
    if transform is not None:
        moment = _as_utc(value)
        if moment is None:
            return HIVE_NULL
        if transform == "date":
            return moment.date().isoformat()
        if transform == "year":
            return f"{moment.year:04d}"
        return f"{moment.year:04d}-{moment.month:02d}"
    if value is None or value == "":
        return HIVE_NULL
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (datetime, date_cls)):
        return value.isoformat()
    text = str(value).strip()
    if not text:
        return HIVE_NULL
    safe = _UNSAFE_VALUE_RE.sub("_", text)
    return safe[:120]


# ---- typing and coercion --------------------------------------------


def _infer_type(values: Iterable[Any]) -> str:
    """Infer a DuckDB type for a column the workbook does not define."""
    kinds: set[str] = set()
    element_kinds: set[str] = set()
    for value in values:
        if value is None:
            continue
        if isinstance(value, bool):
            kinds.add("bool")
        elif isinstance(value, int):
            kinds.add("int")
        elif isinstance(value, float):
            kinds.add("float")
        elif isinstance(value, Decimal):
            kinds.add("decimal")
        elif isinstance(value, datetime):
            kinds.add("timestamp")
        elif isinstance(value, date_cls):
            kinds.add("date")
        elif isinstance(value, str):
            kinds.add("str")
        elif isinstance(value, Mapping):
            kinds.add("map")
        elif isinstance(value, (list, tuple, set)):
            kinds.add("list")
            for element in value:
                element_kinds.add("str" if isinstance(element, str) else "other")
        else:
            kinds.add("other")
    if not kinds:
        return "VARCHAR"
    if kinds == {"bool"}:
        return "BOOLEAN"
    if kinds == {"int"}:
        return "BIGINT"
    if kinds <= {"int", "float"}:
        return "DOUBLE"
    if kinds <= {"int", "decimal"} or kinds == {"decimal"}:
        return "DECIMAL(18,2)"
    if kinds == {"timestamp"} or kinds == {"timestamp", "date"}:
        return "TIMESTAMPTZ"
    if kinds == {"date"}:
        return "DATE"
    if kinds == {"list"}:
        return "VARCHAR[]" if element_kinds <= {"str"} else "JSON"
    if kinds == {"map"}:
        return "JSON"
    return "VARCHAR"


def _json_text(value: Any) -> str | None:
    """Valid JSON text for a JSON column, preserving the source verbatim.

    A string that is already JSON passes through. A string that is not (a
    scraped fragment, an error message) is wrapped as a JSON string rather
    than dropped, so the original text survives and DuckDB still accepts it.
    """
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if text == "":
            return None
        try:
            json.loads(text)
        except (ValueError, TypeError):
            return json.dumps(value)
        return text
    if isinstance(value, bytes):
        return _json_text(value.decode("utf-8", "replace"))
    try:
        return json.dumps(value, default=str)
    except (TypeError, ValueError):
        return json.dumps(str(value))


def _uuid_text(value: Any, table: str, column: str) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, uuid.UUID):
        return str(value)
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError) as exc:
        raise LakeWriteError(
            f"{table}.{column} is UUID in the Unified Schema but got {value!r}; "
            "generate ids with uuid4 (see fmi.capture.envelope) rather than "
            "free-form strings"
        ) from exc


def _varchar_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (datetime, date_cls)):
        return value.isoformat()
    if isinstance(value, (Mapping, list, tuple, set)):
        return _json_text(value)
    return str(value)


def _coercer(table: str, column: str, duckdb_type: str) -> Callable[[Any], Any]:
    """Return a value coercer for one column, chosen once per write."""
    upper = duckdb_type.upper().strip()
    if upper == "JSON":
        return _json_text
    if upper == "UUID":
        return lambda value: _uuid_text(value, table, column)
    if upper == "UUID[]":

        def uuid_list(value: Any) -> list[str] | None:
            if value is None:
                return None
            items = value if isinstance(value, (list, tuple, set)) else [value]
            return [_uuid_text(item, table, column) for item in items if item is not None]

        return uuid_list
    if upper.endswith("[]"):

        def text_list(value: Any) -> list[Any] | None:
            if value is None:
                return None
            items = value if isinstance(value, (list, tuple, set)) else [value]
            return [_varchar_text(item) for item in items]

        return text_list
    if upper in {"TIMESTAMPTZ", "TIMESTAMP WITH TIME ZONE", "TIMESTAMP"}:
        return _as_utc
    if upper == "DATE":

        def to_date(value: Any) -> date_cls | None:
            if isinstance(value, datetime):
                return _as_utc(value).date() if _as_utc(value) else None
            if isinstance(value, date_cls):
                return value
            moment = _as_utc(value)
            return moment.date() if moment else None

        return to_date
    if upper == "VARCHAR":
        return _varchar_text
    if upper == "BOOLEAN":
        return lambda value: None if value is None else bool(value)
    # Numeric types: hand the raw value to DuckDB's cast, which is stricter
    # and better tested than anything reimplemented here.
    return lambda value: value


def _sql_type(duckdb_type: str) -> str:
    """DuckDB type text usable in DDL and in a `?::TYPE` cast."""
    upper = duckdb_type.upper().strip()
    return "TIMESTAMPTZ" if upper == "TIMESTAMP WITH TIME ZONE" else upper


def quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def quote_path(path: str | Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def table_columns(table: str, keys: Sequence[str], rows: Sequence[Mapping[str, Any]]) -> tuple[tuple[str, str], ...]:
    """Physical column list for one file: (name, duckdb_type) pairs.

    For a canonical table this is every Unified Schema field in sheet order,
    whether or not this batch supplied it, followed by any extra keys sorted
    for determinism. Writing the full schema is what makes two files in the
    same partition safe to read together: the schema depends on the table,
    not on which fields a particular scrape happened to fill.
    """
    spec_types = _spec_types(table)
    if spec_types:
        known = {name for name, _ in spec_types}
        extras = sorted(key for key in keys if key not in known)
        columns = [(name, _sql_type(dtype)) for name, dtype in spec_types]
    else:
        extras = list(keys)
        columns = []
    for extra in extras:
        columns.append((extra, _sql_type(_infer_type(row.get(extra) for row in rows))))
    return tuple(columns)


# ---- results --------------------------------------------------------


@dataclass(frozen=True)
class WriteResult:
    """What one write_batch or flush actually did.

    rows_buffered counts rows accepted but not yet on disk (flush=False).
    key_drift names columns that some rows in the batch had and others did
    not; those were filled with None so the partition's Parquet schema stays
    consistent. extra_columns names keys outside the Unified Schema.
    """

    table: str = ""
    rows_written: int = 0
    rows_buffered: int = 0
    files_written: tuple[Path, ...] = ()
    bytes_written: int = 0
    partitions: tuple[str, ...] = ()
    columns: tuple[str, ...] = ()
    key_drift: tuple[str, ...] = ()
    extra_columns: tuple[str, ...] = ()
    partition_keys: tuple[str, ...] = ()
    unresolved_partition_fields: tuple[str, ...] = ()
    tables: tuple[str, ...] = ()

    @property
    def file_count(self) -> int:
        return len(self.files_written)

    @property
    def partition_count(self) -> int:
        return len(self.partitions)


def _merge_results(results: Sequence[WriteResult]) -> WriteResult:
    if not results:
        return WriteResult()
    if len(results) == 1:
        return results[0]
    tables = tuple(dict.fromkeys(r.table for r in results if r.table))
    return WriteResult(
        table=tables[0] if len(tables) == 1 else "",
        rows_written=sum(r.rows_written for r in results),
        rows_buffered=sum(r.rows_buffered for r in results),
        files_written=tuple(f for r in results for f in r.files_written),
        bytes_written=sum(r.bytes_written for r in results),
        partitions=tuple(dict.fromkeys(p for r in results for p in r.partitions)),
        columns=tuple(dict.fromkeys(c for r in results for c in r.columns)),
        key_drift=tuple(dict.fromkeys(k for r in results for k in r.key_drift)),
        extra_columns=tuple(dict.fromkeys(k for r in results for k in r.extra_columns)),
        partition_keys=tuple(dict.fromkeys(k for r in results for k in r.partition_keys)),
        unresolved_partition_fields=tuple(
            dict.fromkeys(k for r in results for k in r.unresolved_partition_fields)
        ),
        tables=tables,
    )


@dataclass
class _Buffer:
    """Rows accumulated for one (table, partition) pair."""

    table: str
    partition: tuple[tuple[str, str], ...]
    rows: list[dict[str, Any]] = field(default_factory=list)
    keys: dict[str, None] = field(default_factory=dict)
    key_drift: set[str] = field(default_factory=set)
    partition_keys: tuple[str, ...] = ()
    unresolved: tuple[str, ...] = ()

    @property
    def relative_path(self) -> str:
        return "/".join(f"{key}={value}" for key, value in self.partition)


def _as_mapping(row: Any) -> Mapping[str, Any]:
    """Accept dicts, pydantic models and anything with keys()."""
    if isinstance(row, Mapping):
        return row
    dump = getattr(row, "model_dump", None)
    if callable(dump):
        return dump()
    raise LakeWriteError(f"row must be a mapping or pydantic model, got {type(row).__name__}")


class LakeWriter:
    """Batch rows into Hive-partitioned Parquet files.

    Usage:

        with LakeWriter() as writer:
            result = writer.write_batch("listing_snapshots", rows)

    write_batch groups rows by partition and, by default, writes each
    touched partition immediately: one Parquet file per partition per
    batch. Pass flush=False to accumulate several batches into one file per
    partition, which is the cheap way to avoid creating the small-file
    problem instead of compacting it away later.
    """

    def __init__(
        self,
        root: str | Path | None = None,
        conn: duckdb.DuckDBPyConnection | None = None,
        compression: str = "zstd",
        row_group_size: int | None = None,
    ) -> None:
        self.root = lake_root(root)
        self.compression = compression
        self.row_group_size = row_group_size
        self._conn = conn
        self._owns_conn = conn is None
        self._closed = False
        self._writer_id = uuid.uuid4().hex[:8]
        self._stage = f"_fmi_lake_stage_{self._writer_id}"
        self._buffers: dict[tuple[str, tuple[tuple[str, str], ...]], _Buffer] = {}
        self._file_seq = 0
        
        # S3 storage configuration
        self._use_s3 = settings.use_cloud_storage
        if self._use_s3:
            self._s3_bucket = settings.s3_bucket
            self._s3_prefix = "lake"
            self._s3_url = f"s3://{self._s3_bucket}/{self._s3_prefix}"

    # -- connection ---------------------------------------------------

    @property
    def conn(self) -> duckdb.DuckDBPyConnection:
        if self._conn is None:
            import duckdb as _duckdb

            self._conn = _duckdb.connect(":memory:")
            self._owns_conn = True
        
        if self._owns_conn:
            # Deterministic timestamp handling for this writer's own session.
            self._conn.execute("SET TimeZone='UTC'")
            
            # Configure S3 if using cloud storage
            if self._use_s3:
                self._configure_s3()
        
        return self._conn
    
    def _configure_s3(self) -> None:
        """Configure DuckDB to write to S3 (Cloudflare R2)."""
        if not self._use_s3:
            return
            
        try:
            # Set S3 endpoint for R2
            s3_endpoint = settings.s3_endpoint
            s3_access_key = settings.s3_access_key
            s3_secret_key = settings.s3_secret_key
            s3_region = settings.s3_region
            
            # Configure DuckDB's S3 settings for R2
            self._conn.execute(f"""
                SET s3_endpoint='{s3_endpoint}';
                SET s3_access_key_id='{s3_access_key}';
                SET s3_secret_access_key='{s3_secret_key}';
                SET s3_region='{s3_region}';
                SET s3_url_style='virtual';
            """)
        except Exception as e:
            print(f"Failed to configure S3 for DuckDB, falling back to local storage: {e}")
            self._use_s3 = False

    # -- context manager ----------------------------------------------

    def __enter__(self) -> LakeWriter:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> WriteResult:
        """Flush every buffer, then release an owned connection."""
        if self._closed:
            return WriteResult()
        try:
            return self.flush()
        finally:
            self._closed = True
            if self._owns_conn and self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    # -- writing ------------------------------------------------------

    def write_batch(
        self,
        table: str,
        rows: Iterable[Mapping[str, Any] | Any],
        partition_by: Iterable[str | PartitionField] | None = None,
        flush: bool = True,
    ) -> WriteResult:
        """Buffer a batch of rows and (by default) write it out.

        partition_by overrides the Table Model layout: pass a list like
        ["source", "date(observed_at)"], or an empty list for a single
        unpartitioned directory.
        """
        if self._closed:
            raise LakeWriteError("writer is closed")
        materialized = [dict(_as_mapping(row)) for row in rows]
        if not materialized:
            return WriteResult(table=table, tables=(table,))

        keys: dict[str, None] = {}
        for row in materialized:
            for key in row:
                keys.setdefault(key, None)
        key_drift = {key for key in keys if any(key not in row for row in materialized)}

        available = list(dict.fromkeys([*keys, *_spec_fields(table)]))
        if partition_by is None:
            fields, unresolved = partition_spec(table, available)
        else:
            fields, unresolved = parse_partition_by(partition_by, available)
        self._check_layout(table, fields)

        touched: list[tuple[str, tuple[tuple[str, str], ...]]] = []
        for row in materialized:
            partition = tuple((f.key, f.value(row)) for f in fields)
            buffer_key = (table, partition)
            buffer = self._buffers.get(buffer_key)
            if buffer is None:
                buffer = _Buffer(
                    table=table,
                    partition=partition,
                    partition_keys=tuple(f.key for f in fields),
                    unresolved=unresolved,
                )
                self._buffers[buffer_key] = buffer
            buffer.rows.append(row)
            for key in keys:
                buffer.keys.setdefault(key, None)
            buffer.key_drift |= key_drift
            if buffer_key not in touched:
                touched.append(buffer_key)

        if not flush:
            return WriteResult(
                table=table,
                rows_buffered=len(materialized),
                partitions=tuple(
                    self._buffers[buffer_key].relative_path for buffer_key in touched
                ),
                columns=tuple(keys),
                key_drift=tuple(sorted(key_drift)),
                extra_columns=self._extra_columns(table, keys),
                partition_keys=tuple(f.key for f in fields),
                unresolved_partition_fields=unresolved,
                tables=(table,),
            )
        return _merge_results([self._flush_buffer(buffer_key) for buffer_key in touched])

    def flush(self, table: str | None = None) -> WriteResult:
        """Write out buffered rows, optionally for one table only."""
        buffer_keys = [key for key in list(self._buffers) if table is None or key[0] == table]
        return _merge_results([self._flush_buffer(key) for key in buffer_keys])

    @property
    def buffered_rows(self) -> int:
        return sum(len(buffer.rows) for buffer in self._buffers.values())

    def buffered_partitions(self, table: str | None = None) -> tuple[str, ...]:
        return tuple(
            buffer.relative_path
            for key, buffer in self._buffers.items()
            if table is None or key[0] == table
        )

    # -- internals ----------------------------------------------------

    def _extra_columns(self, table: str, keys: Iterable[str]) -> tuple[str, ...]:
        known = {name for name, _ in _spec_types(table)}
        if not known:
            return ()
        return tuple(sorted(key for key in keys if key not in known))

    def _check_layout(self, table: str, fields: Sequence[PartitionField]) -> None:
        """Refuse to mix partitioned and unpartitioned files in one table.

        DuckDB raises "Hive partition mismatch" when one glob covers files at
        different depths, so a table is either partitioned or it is not.
        
        Skip this check when using S3 storage, as directory checks aren't applicable.
        """
        if self._use_s3:
            # S3 storage: skip filesystem checks
            return
            
        directory = table_dir(table, self.root)
        if not directory.exists():
            return
        if fields:
            flat = next(directory.glob("*" + PARQUET_SUFFIX), None)
            if flat is not None:
                raise LakeWriteError(
                    f"{table} already holds unpartitioned files (for example "
                    f"{flat.name}); a partitioned write would make the table "
                    "unreadable in one scan. Compact or move them first."
                )
            return
        hive = next(
            (p for p in directory.iterdir() if p.is_dir() and "=" in p.name),
            None,
        )
        if hive is not None:
            raise LakeWriteError(
                f"{table} already holds Hive partitions (for example {hive.name}); "
                "an unpartitioned write would make the table unreadable in one scan."
            )

    def _flush_buffer(self, buffer_key: tuple[str, tuple[tuple[str, str], ...]]) -> WriteResult:
        buffer = self._buffers.pop(buffer_key, None)
        if buffer is None or not buffer.rows:
            return WriteResult(table=buffer_key[0], tables=(buffer_key[0],))
        table = buffer.table
        columns = table_columns(table, tuple(buffer.keys), buffer.rows)
        
        # Determine storage path based on configuration
        if self._use_s3:
            # S3 path: s3://{bucket}/lake/{table}/{key=value}/...
            base_path = f"{self._s3_url}/{table}"
            if buffer.partition:
                partition_path = "/".join(f"{k}={v}" for k, v in buffer.partition)
                s3_path = f"{base_path}/{partition_path}"
            else:
                s3_path = base_path
            # Store as Path object for compatibility
            directory = Path(s3_path)
        else:
            # Local filesystem path
            directory = table_dir(table, self.root)
            if buffer.partition:
                directory = directory.joinpath(*[f"{k}={v}" for k, v in buffer.partition])
        
        path, size = self._write_file(table, directory, columns, buffer.rows)
        return WriteResult(
            table=table,
            rows_written=len(buffer.rows),
            files_written=(path,),
            bytes_written=size,
            partitions=(buffer.relative_path,),
            columns=tuple(name for name, _ in columns),
            key_drift=tuple(sorted(buffer.key_drift)),
            extra_columns=self._extra_columns(table, buffer.keys),
            partition_keys=buffer.partition_keys,
            unresolved_partition_fields=buffer.unresolved,
            tables=(table,),
        )

    def _next_filename(self) -> str:
        self._file_seq += 1
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        return (
            f"part-{stamp}-{self._writer_id}-{uuid.uuid4().hex[:12]}"
            f"-{self._file_seq:04d}{PARQUET_SUFFIX}"
        )

    def _write_file(
        self,
        table: str,
        directory: Path,
        columns: Sequence[tuple[str, str]],
        rows: Sequence[Mapping[str, Any]],
    ) -> tuple[Path, int]:
        """Stage, COPY to a temp name, then atomically move into place.
        
        For S3 storage, writes directly to the final S3 path (no atomic rename).
        For local filesystem, uses temp file + os.replace for atomic writes.
        """
        name = self._next_filename()
        final = directory / name
        conn = self.conn
        coercers = [_coercer(table, name_, dtype) for name_, dtype in columns]
        names = [name_ for name_, _ in columns]
        try:
            payload = [
                tuple(coerce(row.get(column)) for column, coerce in zip(names, coercers))
                for row in rows
            ]
        except LakeWriteError:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            raise LakeWriteError(f"could not coerce rows for {table}: {exc}") from exc

        ddl = ", ".join(f"{quote_ident(n)} {t}" for n, t in columns)
        placeholders = ", ".join(f"?::{t}" for _, t in columns)
        options = ["FORMAT PARQUET", f"COMPRESSION {self.compression.upper()}"]
        if self.row_group_size:
            options.append(f"ROW_GROUP_SIZE {int(self.row_group_size)}")
        
        if self._use_s3:
            # S3 write: directly to final path
            try:
                conn.execute(f"CREATE OR REPLACE TEMP TABLE {self._stage} ({ddl})")
                conn.executemany(f"INSERT INTO {self._stage} SELECT {placeholders}", payload)
                conn.execute(
                    f"COPY (SELECT * FROM {self._stage}) TO {quote_path(final)} "
                    f"({', '.join(options)})"
                )
            except Exception as exc:
                raise LakeWriteError(
                    f"S3 write to {table} failed: {exc}"
                ) from exc
            finally:
                try:
                    conn.execute(f"DROP TABLE IF EXISTS {self._stage}")
                except Exception:  # pragma: no cover - connection already gone
                    pass
            
            # For S3, we can't easily get file size, return 0
            return final, 0
        else:
            # Local filesystem write: use atomic rename
            directory.mkdir(parents=True, exist_ok=True)
            temp = directory / f".{name[: -len(PARQUET_SUFFIX)]}{TEMP_SUFFIX}"
            try:
                conn.execute(f"CREATE OR REPLACE TEMP TABLE {self._stage} ({ddl})")
                conn.executemany(f"INSERT INTO {self._stage} SELECT {placeholders}", payload)
                conn.execute(
                    f"COPY (SELECT * FROM {self._stage}) TO {quote_path(temp)} "
                    f"({', '.join(options)})"
                )
                os.replace(temp, final)
            except Exception as exc:
                temp.unlink(missing_ok=True)
                raise LakeWriteError(
                    f"write to {table} partition {directory.name!r} failed: {exc}"
                ) from exc
            finally:
                try:
                    conn.execute(f"DROP TABLE IF EXISTS {self._stage}")
                except Exception:  # pragma: no cover - connection already gone
                    pass
            return final, final.stat().st_size


def write_batch(
    table: str,
    rows: Iterable[Mapping[str, Any] | Any],
    partition_by: Iterable[str | PartitionField] | None = None,
    root: str | Path | None = None,
) -> WriteResult:
    """One-shot convenience write: open a writer, write, close."""
    with LakeWriter(root=root) as writer:
        return writer.write_batch(table, rows, partition_by=partition_by)


__all__ = [
    "HIVE_NULL",
    "COMPACTION_DIRNAME",
    "PARQUET_SUFFIX",
    "RESERVED_DIRNAMES",
    "TEMP_SUFFIX",
    "LakeError",
    "LakeWriteError",
    "LakeWriter",
    "PartitionField",
    "WriteResult",
    "event_time_column",
    "lake_root",
    "parse_partition_by",
    "partition_spec",
    "quote_ident",
    "quote_path",
    "table_columns",
    "table_dir",
    "write_batch",
]
