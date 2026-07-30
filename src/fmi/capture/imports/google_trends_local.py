"""Read the embedded detector's cached Google Trends adoption labels.

The detector stores one Parquet series per entity globally and per
entity/geo regionally. This adapter exposes those files through the same
local-owned, point-in-time boundary as the Reddit archive. It reads only
materialized files so cloud-sync placeholders (dataless files) cannot stall a pipeline.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fmi.config import settings
from fmi.integrations.streetwear_detector import is_materialized_file


def _quote(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


class GoogleTrendsLocalCache:
    """DuckDB-backed reads over cached global and regional interest series."""

    def __init__(
        self,
        global_dir: str | Path | None = None,
        regional_dir: str | Path | None = None,
    ) -> None:
        self.global_dir = Path(global_dir or settings.google_trends_cache_dir)
        self.regional_dir = Path(regional_dir or settings.google_trends_regions_dir)
        self._conn = None

    def _connect(self):
        import duckdb

        if self._conn is None:
            self._conn = duckdb.connect(":memory:")
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    @staticmethod
    def _paths(directory: Path, pattern: str) -> tuple[Path, ...]:
        if not directory.is_dir():
            return ()
        return tuple(
            path
            for path in sorted(directory.glob(pattern))
            if path.is_file() and is_materialized_file(path)
        )

    @staticmethod
    def _read_argument(paths: tuple[Path, ...]) -> str:
        if len(paths) == 1:
            return _quote(paths[0])
        return "[" + ", ".join(_quote(path) for path in paths) + "]"

    @property
    def available(self) -> bool:
        return bool(
            self._paths(self.global_dir, "*.parquet")
            or self._paths(self.regional_dir, "*__geo_*.parquet")
        )

    def _series(
        self,
        paths: tuple[Path, ...],
        *,
        entity: str | None,
        include_geo: bool,
        geo: str | None,
        start: datetime | None,
        end: datetime | None,
        limit: int | None,
    ) -> list[dict[str, Any]]:
        if not paths:
            return []
        geo_expr = "geo" if include_geo else "'global'"
        sql = (
            "SELECT (date AT TIME ZONE 'UTC') AS observed_at, entity, "
            f"{geo_expr} AS geo, search_interest "
            f"FROM read_parquet({self._read_argument(paths)}, union_by_name=true)"
        )
        clauses: list[str] = []
        params: list[Any] = []
        if entity is not None:
            clauses.append("lower(entity) = lower(?)")
            params.append(entity)
        if geo is not None:
            clauses.append("upper(geo) = upper(?)")
            params.append(geo)
        if start is not None:
            clauses.append("(date AT TIME ZONE 'UTC') >= ?")
            params.append(start)
        if end is not None:
            clauses.append("(date AT TIME ZONE 'UTC') <= ?")
            params.append(end)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY observed_at, entity, geo"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))

        rows = self._connect().execute(sql, params).fetchall()
        return [
            {
                "source": "Google Trends",
                "source_record_type": "search_interest",
                "observed_at": (
                    observed_at.replace(tzinfo=timezone.utc)
                    if observed_at.tzinfo is None
                    else observed_at.astimezone(timezone.utc)
                ),
                "entity": entity_name,
                "geo": region,
                "search_interest": int(interest),
            }
            for observed_at, entity_name, region, interest in rows
        ]

    def global_series(
        self,
        entity: str | None = None,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        return self._series(
            self._paths(self.global_dir, "*.parquet"),
            entity=entity,
            include_geo=False,
            geo=None,
            start=start,
            end=end,
            limit=limit,
        )

    def regional_series(
        self,
        entity: str | None = None,
        *,
        geo: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        # Country snapshots have a different grain/schema. This method only
        # reads the monthly __geo_ series.
        paths = self._paths(self.regional_dir, "*__geo_*.parquet")
        return self._series(
            paths,
            entity=entity,
            include_geo=True,
            geo=geo,
            start=start,
            end=end,
            limit=limit,
        )
