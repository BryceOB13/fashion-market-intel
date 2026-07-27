"""Reading the lake: projection pushdown, filter pushdown, glob narrowing.

Implements the Architecture sheet's read path (DuckDB queries partitioned
Parquet in place) and the point-in-time rule from the Metrics and Collection
Standard sheets: a scan with `as_of` applies a `<=` bound on the table's
event-time column, so a signal computed as of a date can only see
observations that existed by then.

Three kinds of pushdown, in increasing order of how much they matter
--------------------------------------------------------------------
Projection: `columns=[...]` becomes the SELECT list, so Parquet reads only
those column chunks.

Predicate: every filter is emitted as SQL, so DuckDB can skip row groups
using Parquet statistics.

Glob narrowing: the file list handed to read_parquet is built from the
partition directories that can possibly match. A date-bounded scan opens the
directories inside the range instead of the whole table. This is the one that
decides whether a 830k-rows/day table is queryable.

Narrowing is an optimization and never the correctness mechanism. Every
filter that narrows the glob is also emitted as SQL, and when a filter cannot
be reasoned about at the directory level the planner keeps the directory.
So a wrong pruning decision can only cost time, never change an answer.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date as date_cls
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fmi import spec
from fmi.lake.writer import (
    HIVE_NULL,
    PARQUET_SUFFIX,
    RESERVED_DIRNAMES,
    LakeError,
    PartitionField,
    _as_utc,
    _partition_value,
    _spec_fields,
    _spec_types,
    event_time_column,
    lake_root,
    partition_spec,
    quote_ident,
    quote_path,
    table_dir,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    import duckdb

VIEW_PREFIX = "lake_"


class LakeReadError(LakeError):
    """A scan could not be planned or executed."""


@dataclass(frozen=True)
class Range:
    """A half-open-ish range filter. Both bounds optional and inclusive."""

    start: Any = None
    end: Any = None
    include_start: bool = True
    include_end: bool = True


@dataclass(frozen=True)
class PartitionDir:
    """One directory of Parquet files plus its parsed Hive values."""

    path: Path
    values: tuple[tuple[str, str], ...]
    files: tuple[Path, ...]

    @property
    def value_map(self) -> dict[str, str]:
        return dict(self.values)

    @property
    def glob(self) -> str:
        return str(self.path / ("*" + PARQUET_SUFFIX))

    def relative_to(self, base: Path) -> str:
        try:
            rel = self.path.relative_to(base)
        except ValueError:  # pragma: no cover - defensive
            return str(self.path)
        return "" if str(rel) == "." else str(rel)


@dataclass(frozen=True)
class ScanPlan:
    """Everything about a scan, exposed so pushdown is testable."""

    table: str
    root: Path
    sql: str
    globs: tuple[str, ...]
    files: tuple[Path, ...]
    partitions: tuple[str, ...]
    columns: tuple[str, ...]
    predicates: tuple[str, ...]
    partition_keys: tuple[str, ...]
    narrowed: bool
    pruned_partitions: int
    total_partitions: int
    total_files: int
    is_empty: bool
    event_time: str | None = None

    @property
    def file_count(self) -> int:
        return len(self.files)

    @property
    def partition_count(self) -> int:
        return len(self.partitions)


# ---- directory discovery --------------------------------------------


def lake_tables(root: str | Path | None = None) -> tuple[str, ...]:
    """Table names that have a directory in the lake."""
    base = lake_root(root)
    if not base.exists():
        return ()
    return tuple(
        sorted(
            entry.name
            for entry in base.iterdir()
            if entry.is_dir()
            and entry.name not in RESERVED_DIRNAMES
            and not entry.name.startswith((".", "_"))
        )
    )


def partition_dirs(table: str, root: str | Path | None = None) -> tuple[PartitionDir, ...]:
    """Every directory under a table that holds committed Parquet files.

    Dot- and underscore-prefixed directories are skipped: those are lake
    bookkeeping (in-flight compactions), never data.
    """
    base = table_dir(table, root)
    if not base.exists():
        return ()
    found: list[PartitionDir] = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith((".", "_")))
        files = sorted(
            name
            for name in filenames
            if name.endswith(PARQUET_SUFFIX) and not name.startswith(".")
        )
        if not files:
            continue
        here = Path(dirpath)
        rel = here.relative_to(base)
        values: list[tuple[str, str]] = []
        for part in rel.parts:
            if "=" in part:
                key, _, value = part.partition("=")
                values.append((key, value))
        found.append(
            PartitionDir(
                path=here,
                values=tuple(values),
                files=tuple(here / name for name in files),
            )
        )
    return tuple(sorted(found, key=lambda d: str(d.path)))


def _layout(table: str, keys: Sequence[str]) -> tuple[PartitionField, ...]:
    """Reconstruct the partition fields behind the keys found on disk.

    The Table Model layout supplies column and transform for the keys it
    knows. A key written with a custom partition_by is taken at face value,
    except date/year/month which are read as transforms of the table's
    event-time column.
    """
    available = list(dict.fromkeys([*_spec_fields(table), *keys]))
    spec_fields, _unresolved = partition_spec(table, available)
    by_key = {f.key: f for f in spec_fields}
    out: list[PartitionField] = []
    for key in keys:
        known = by_key.get(key)
        if known is not None:
            out.append(known)
            continue
        if key in {"date", "year", "month"}:
            column = event_time_column(table, available)
            if column:
                out.append(PartitionField(key=key, column=column, transform=key))
                continue
        out.append(PartitionField(key=key, column=key))
    return tuple(out)


# ---- filters --------------------------------------------------------


@dataclass(frozen=True)
class _Filter:
    column: str
    kind: str  # eq | in | range | isnull
    value: Any = None


def _normalize_filters(where: Any) -> tuple[tuple[_Filter, ...], tuple[str, ...]]:
    """Split a filter spec into structured filters plus raw SQL fragments."""
    if where is None:
        return (), ()
    if isinstance(where, str):
        return (), (where,)
    if not isinstance(where, Mapping):
        raise LakeReadError(
            "where must be a mapping of column -> value/list/Range, or a SQL string"
        )
    filters: list[_Filter] = []
    for column, value in where.items():
        filters.append(_as_filter(str(column), value))
    return tuple(filters), ()


def _as_filter(column: str, value: Any) -> _Filter:
    if value is None:
        return _Filter(column, "isnull")
    if isinstance(value, Range):
        return _Filter(column, "range", value)
    if isinstance(value, Mapping):
        start = value.get("start", value.get("min", value.get("gte")))
        end = value.get("end", value.get("max", value.get("lte")))
        if start is None and end is None:
            raise LakeReadError(
                f"range filter for {column!r} needs start/min/gte or end/max/lte"
            )
        return _Filter(column, "range", Range(start=start, end=end))
    if isinstance(value, (list, tuple, set, frozenset)):
        values = tuple(value)
        if not values:
            raise LakeReadError(f"empty IN filter for column {column!r}")
        return _Filter(column, "in", values)
    return _Filter(column, "eq", value)


def _literal(value: Any) -> str:
    """Render a scalar as a SQL literal. No parameters, so views are static."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, datetime):
        moment = _as_utc(value)
        return f"TIMESTAMP WITH TIME ZONE '{moment.isoformat()}'"
    if isinstance(value, date_cls):
        return f"DATE '{value.isoformat()}'"
    if isinstance(value, (int, float, Decimal)):
        return str(value)
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    raise LakeReadError(f"cannot render {type(value).__name__} as a SQL literal")


def _predicate_sql(filt: _Filter) -> str:
    column = quote_ident(filt.column)
    if filt.kind == "isnull":
        return f"{column} IS NULL"
    if filt.kind == "eq":
        return f"{column} = {_literal(filt.value)}"
    if filt.kind == "in":
        rendered = ", ".join(_literal(item) for item in filt.value)
        return f"{column} IN ({rendered})"
    rng: Range = filt.value
    parts: list[str] = []
    if rng.start is not None:
        parts.append(f"{column} >{'=' if rng.include_start else ''} {_literal(rng.start)}")
    if rng.end is not None:
        parts.append(f"{column} <{'=' if rng.include_end else ''} {_literal(rng.end)}")
    return "(" + " AND ".join(parts) + ")"


# ---- partition pruning ----------------------------------------------


def _period(value: str, transform: str) -> tuple[datetime, datetime] | None:
    """The UTC interval a transformed directory value covers, [lo, hi)."""
    if value == HIVE_NULL:
        return None
    try:
        if transform == "year":
            lo = datetime(int(value), 1, 1, tzinfo=timezone.utc)
            hi = datetime(int(value) + 1, 1, 1, tzinfo=timezone.utc)
        elif transform == "month":
            year, month = (int(part) for part in value.split("-")[:2])
            lo = datetime(year, month, 1, tzinfo=timezone.utc)
            hi = datetime(year + (month == 12), (month % 12) + 1, 1, tzinfo=timezone.utc)
        else:
            parsed = date_cls.fromisoformat(value)
            lo = datetime(parsed.year, parsed.month, parsed.day, tzinfo=timezone.utc)
            hi = lo + timedelta(days=1)
    except (ValueError, TypeError):
        return None
    return lo, hi


def _keeps_directory(field: PartitionField, raw: str, filt: _Filter) -> bool:
    """Can a row satisfying `filt` live in this directory? Bias: yes."""
    if filt.kind == "isnull":
        return raw == HIVE_NULL
    if field.transform is None:
        if raw == HIVE_NULL:
            return False
        if filt.kind == "eq":
            return raw == _partition_value(filt.value, None)
        if filt.kind == "in":
            return raw in {_partition_value(item, None) for item in filt.value}
        rng: Range = filt.value
        start = _partition_value(rng.start, None) if rng.start is not None else None
        end = _partition_value(rng.end, None) if rng.end is not None else None
        if start is not None and (raw < start if rng.include_start else raw <= start):
            return False
        if end is not None and (raw > end if rng.include_end else raw >= end):
            return False
        return True
    period = _period(raw, field.transform)
    if period is None:
        # Unknown event time: cannot satisfy a comparison, same as SQL NULL.
        return False
    lo, hi = period
    if filt.kind == "eq":
        moment = _as_utc(filt.value)
        return True if moment is None else lo <= moment < hi
    if filt.kind == "in":
        moments = [_as_utc(item) for item in filt.value]
        if any(moment is None for moment in moments):
            return True
        return any(lo <= moment < hi for moment in moments)
    rng = filt.value
    start = _as_utc(rng.start) if rng.start is not None else None
    end = _as_utc(rng.end) if rng.end is not None else None
    if rng.start is not None and start is None:
        return True
    if rng.end is not None and end is None:
        return True
    if start is not None and hi <= start:
        return False
    if end is not None and lo > end:
        return False
    return True


def _prune(
    dirs: Sequence[PartitionDir],
    layout: Sequence[PartitionField],
    filters: Sequence[_Filter],
) -> tuple[PartitionDir, ...]:
    """Keep only directories that can hold a matching row."""
    if not filters or not layout:
        return tuple(dirs)
    by_column: dict[str, list[PartitionField]] = {}
    for field in layout:
        by_column.setdefault(field.key, []).append(field)
        if field.column != field.key:
            by_column.setdefault(field.column, []).append(field)
    kept: list[PartitionDir] = []
    for directory in dirs:
        values = directory.value_map
        keep = True
        for filt in filters:
            for field in by_column.get(filt.column, ()):
                raw = values.get(field.key)
                if raw is None:
                    continue
                if not _keeps_directory(field, raw, filt):
                    keep = False
                    break
            if not keep:
                break
        if keep:
            kept.append(directory)
    return tuple(kept)


# ---- reader ---------------------------------------------------------


class LakeReader:
    """Plan and run scans over the Parquet lake."""

    def __init__(
        self,
        root: str | Path | None = None,
        conn: duckdb.DuckDBPyConnection | None = None,
        union_by_name: bool = True,
    ) -> None:
        self.root = lake_root(root)
        self.union_by_name = union_by_name
        self._conn = conn
        self._owns_conn = conn is None

    @property
    def conn(self) -> duckdb.DuckDBPyConnection:
        if self._conn is None:
            import duckdb as _duckdb

            self._conn = _duckdb.connect(":memory:")
            self._owns_conn = True
            self._conn.execute("SET TimeZone='UTC'")
        return self._conn

    def close(self) -> None:
        if self._owns_conn and self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> LakeReader:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # -- planning -----------------------------------------------------

    def plan(
        self,
        table: str,
        columns: Sequence[str] | None = None,
        where: Any = None,
        as_of: Any = None,
        narrow: bool = True,
    ) -> ScanPlan:
        """Build the scan without running it. See ScanPlan for the details."""
        base = table_dir(table, self.root)
        dirs = partition_dirs(table, self.root)
        keys = tuple(dict.fromkeys(key for d in dirs for key, _ in d.values))
        layout = _layout(table, keys)
        filters, raw_sql = _normalize_filters(where)

        event_time = event_time_column(table, self._available_columns(table, dirs, keys))
        as_of_moment = None
        if as_of is not None:
            if event_time is None:
                raise LakeReadError(
                    f"{table} has no event-time column, so an as_of bound cannot be "
                    "applied; scan it without as_of or bound an explicit column"
                )
            as_of_moment = _as_utc(as_of)
            if as_of_moment is None:
                raise LakeReadError(f"cannot parse as_of value {as_of!r}")

        all_filters = list(filters)
        if as_of_moment is not None:
            all_filters.append(_Filter(event_time, "range", Range(end=as_of_moment)))

        selected = _prune(dirs, layout, all_filters) if narrow else tuple(dirs)
        narrowed = narrow and len(selected) < len(dirs)

        select_list = self._select_list(table, columns, keys)
        predicates = tuple(
            [_predicate_sql(filt) for filt in filters]
            + ([self._as_of_sql(table, event_time, as_of_moment)] if as_of_moment else [])
            + list(raw_sql)
        )

        if not selected:
            return ScanPlan(
                table=table,
                root=self.root,
                sql=self._empty_sql(table, columns, keys),
                globs=(),
                files=(),
                partitions=(),
                columns=tuple(columns) if columns else self._all_columns(table, keys),
                predicates=predicates,
                partition_keys=keys,
                narrowed=narrowed,
                pruned_partitions=len(dirs) - len(selected),
                total_partitions=len(dirs),
                total_files=sum(len(d.files) for d in dirs),
                is_empty=True,
                event_time=event_time,
            )

        if narrowed:
            globs = tuple(d.glob for d in selected)
        else:
            globs = (str(base / "**" / ("*" + PARQUET_SUFFIX)),)
        files = tuple(f for d in selected for f in d.files)
        options = [f"hive_partitioning={1 if keys else 0}"]
        if self.union_by_name:
            options.append("union_by_name=true")
        source = (
            "read_parquet([" + ", ".join(quote_path(g) for g in globs) + "], "
            + ", ".join(options)
            + ")"
        )
        sql = f"SELECT {select_list} FROM {source}"
        if predicates:
            sql += " WHERE " + " AND ".join(predicates)
        return ScanPlan(
            table=table,
            root=self.root,
            sql=sql,
            globs=globs,
            files=files,
            partitions=tuple(d.relative_to(base) for d in selected),
            columns=tuple(columns) if columns else self._all_columns(table, keys),
            predicates=predicates,
            partition_keys=keys,
            narrowed=narrowed,
            pruned_partitions=len(dirs) - len(selected),
            total_partitions=len(dirs),
            total_files=sum(len(d.files) for d in dirs),
            is_empty=False,
            event_time=event_time,
        )

    def _available_columns(
        self,
        table: str,
        dirs: Sequence[PartitionDir],
        keys: Sequence[str],
    ) -> list[str]:
        available = list(_spec_fields(table))
        for key in keys:
            if key not in available:
                available.append(key)
        return available

    def _all_columns(self, table: str, keys: Sequence[str]) -> tuple[str, ...]:
        columns = list(_spec_fields(table))
        for key in keys:
            if key not in columns:
                columns.append(key)
        return tuple(columns)

    def _select_list(
        self,
        table: str,
        columns: Sequence[str] | None,
        keys: Sequence[str],
    ) -> str:
        if not columns:
            return "*"
        known = set(self._all_columns(table, keys))
        if known:
            unknown = [c for c in columns if c not in known]
            if unknown and _spec_fields(table):
                raise LakeReadError(
                    f"columns {unknown!r} are not fields of {table} "
                    f"(Unified Schema) nor partition keys {tuple(keys)!r}"
                )
        return ", ".join(quote_ident(c) for c in columns)

    def _as_of_sql(self, table: str, event_time: str, as_of_moment: datetime) -> str:
        """The point-in-time bound: `<=` on the table's event-time column."""
        column = quote_ident(event_time)
        types = dict(_spec_types(table))
        if types.get(event_time, "").upper() == "DATE":
            return f"{column} <= DATE '{as_of_moment.date().isoformat()}'"
        return f"{column} <= TIMESTAMP WITH TIME ZONE '{as_of_moment.isoformat()}'"

    def _empty_sql(
        self,
        table: str,
        columns: Sequence[str] | None,
        keys: Sequence[str],
    ) -> str:
        """A typed zero-row SELECT, so an empty table still joins.

        Without this, read_parquet over a table that has not been written yet
        raises "No files found" and every downstream view breaks.
        """
        types = dict(_spec_types(table))
        wanted = list(columns) if columns else list(self._all_columns(table, keys))
        if not wanted:
            raise LakeReadError(
                f"{table} holds no files and is not in the Unified Schema, so an "
                "empty scan has no column types to report"
            )
        projections = []
        for name in wanted:
            dtype = types.get(name)
            if dtype is None:
                dtype = "DATE" if name in {"date"} else "VARCHAR"
            dtype = "TIMESTAMPTZ" if dtype.upper() == "TIMESTAMP WITH TIME ZONE" else dtype
            projections.append(f"CAST(NULL AS {dtype}) AS {quote_ident(name)}")
        return "SELECT " + ", ".join(projections) + " WHERE 1 = 0"

    # -- execution ----------------------------------------------------

    def scan(
        self,
        table: str,
        columns: Sequence[str] | None = None,
        where: Any = None,
        as_of: Any = None,
        conn: duckdb.DuckDBPyConnection | None = None,
        narrow: bool = True,
    ) -> duckdb.DuckDBPyRelation:
        """Run a planned scan and return the DuckDB relation."""
        scan_plan = self.plan(table, columns=columns, where=where, as_of=as_of, narrow=narrow)
        return (conn or self.conn).sql(scan_plan.sql)

    def row_count(self, table: str, **filters: Any) -> int:
        """Count rows, honouring the same filters and as_of bound as scan()."""
        as_of = filters.pop("as_of", None)
        columns = filters.pop("columns", None)
        conn = filters.pop("conn", None)
        where = filters.pop("where", None)
        merged: dict[str, Any] = {}
        if isinstance(where, Mapping):
            merged.update(where)
        elif isinstance(where, str):
            raise LakeReadError("row_count takes column filters, not raw SQL")
        merged.update(filters)
        scan_plan = self.plan(table, columns=columns, where=merged or None, as_of=as_of)
        if scan_plan.is_empty:
            return 0
        result = (conn or self.conn).execute(
            f"SELECT count(*) FROM ({scan_plan.sql}) AS lake_scan"
        ).fetchone()
        return int(result[0]) if result else 0

    def register_views(
        self,
        conn: duckdb.DuckDBPyConnection,
        tables: Iterable[str] | None = None,
        prefix: str = VIEW_PREFIX,
        as_of: Any = None,
    ) -> tuple[str, ...]:
        """Create `lake_<table>` views so existing SQL can join lake data.

        Views are built from the wide `**` glob rather than a narrowed file
        list, so files written after registration are picked up instead of
        the view going quietly stale. Pruning still happens at query time:
        DuckDB prunes Hive partitions from a WHERE on a partition key.

        Tables with no files yet get a typed zero-row view so joins against
        them plan and run instead of failing on a missing path.
        """
        wanted = list(tables) if tables is not None else None
        if wanted is None:
            present = list(lake_tables(self.root))
            wanted = list(dict.fromkeys([*present, *spec.tables().keys()]))
        created: list[str] = []
        for table in wanted:
            scan_plan = self.plan(table, as_of=as_of, narrow=False)
            view = f"{prefix}{table}"
            conn.execute(f"CREATE OR REPLACE VIEW {quote_ident(view)} AS {scan_plan.sql}")
            created.append(view)
        return tuple(created)


# ---- module-level convenience ---------------------------------------


def plan(
    table: str,
    columns: Sequence[str] | None = None,
    where: Any = None,
    as_of: Any = None,
    root: str | Path | None = None,
    narrow: bool = True,
) -> ScanPlan:
    return LakeReader(root=root).plan(
        table, columns=columns, where=where, as_of=as_of, narrow=narrow
    )


def scan(
    table: str,
    columns: Sequence[str] | None = None,
    where: Any = None,
    as_of: Any = None,
    root: str | Path | None = None,
    conn: duckdb.DuckDBPyConnection | None = None,
) -> duckdb.DuckDBPyRelation:
    """Scan the lake. With no conn, the relation belongs to a private one."""
    reader = LakeReader(root=root, conn=conn)
    return reader.scan(table, columns=columns, where=where, as_of=as_of)


def register_views(
    conn: duckdb.DuckDBPyConnection,
    tables: Iterable[str] | None = None,
    root: str | Path | None = None,
    prefix: str = VIEW_PREFIX,
    as_of: Any = None,
) -> tuple[str, ...]:
    return LakeReader(root=root).register_views(conn, tables=tables, prefix=prefix, as_of=as_of)


def row_count(table: str, root: str | Path | None = None, **filters: Any) -> int:
    return LakeReader(root=root).row_count(table, **filters)


__all__ = [
    "VIEW_PREFIX",
    "LakeReadError",
    "LakeReader",
    "PartitionDir",
    "Range",
    "ScanPlan",
    "lake_tables",
    "partition_dirs",
    "plan",
    "register_views",
    "row_count",
    "scan",
]
