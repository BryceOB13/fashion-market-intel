"""Recursive, disjoint price partition planning for capped Algolia indexes."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Sequence

from pydantic import BaseModel

from fmi.capture.apis.grailed_algolia import GrailedAlgoliaClient

# Ordered by how finely each attribute tends to cut the index. The planner
# measures actual reduction before choosing, so this only breaks ties.
# designers.name is deliberately absent: a listing can carry several
# designers, so splitting on it yields overlapping partitions.
CATEGORICAL_DIMENSIONS: tuple[str, ...] = (
    "category_path_size",
    "category_path",
    "category_size",
    "category",
    "size",
    "department",
    "condition",
    "color",
    "location",
    "strata",
)

# Each level multiplies partition count, so this bounds a pathological tree
# rather than the useful depth: 10 categorical dimensions plus price splits
# never legitimately nests this far.
MAX_PLAN_DEPTH = 24


def _safe_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _quote_facet_value(value: str) -> str:
    """Quote a facet value for an Algolia filter expression.

    Values carry apostrophes and quotes in the wild (brand and category
    names), and an unescaped quote silently truncates the filter rather
    than erroring, which would widen the partition without warning.
    """
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


class PartitionPlanningError(RuntimeError):
    """Raised when an oversized result set cannot be divided safely."""


class Partition(BaseModel):
    partition_id: str
    filter_string: str
    expected_count: int
    status: str = "planned"


def _combine(base_filter: str, clause: str) -> str:
    return f"({base_filter}) AND {clause}" if base_filter.strip() else clause


def _format_boundary(value: float) -> str:
    return str(int(value)) if value.is_integer() else format(value, ".12g")


class PartitionPlanner:
    """Split searches until every planned partition fits below ``max_hits``."""

    def __init__(
        self,
        client: GrailedAlgoliaClient,
        max_hits: int = 900,
        *,
        allow_truncation: bool = False,
    ) -> None:
        if max_hits < 1:
            raise ValueError("max_hits must be positive")
        self.client = client
        self.max_hits = int(max_hits)
        # Default False keeps the strict contract: a cell that cannot be
        # divided is an error, not silently partial coverage. Callers that
        # would rather record the shortfall than abort opt in explicitly,
        # and the resulting partition is marked so no reader mistakes it
        # for complete coverage.
        self.allow_truncation = bool(allow_truncation)

    def plan(self, base_filter: str = "") -> list[Partition]:
        partitions: list[Partition] = []
        self._plan_filter(base_filter.strip(), partitions, depth=0)
        return partitions

    def _plan_filter(
        self,
        filter_string: str,
        partitions: list[Partition],
        *,
        depth: int,
    ) -> None:
        if depth > 64:
            raise PartitionPlanningError("partition recursion exceeded 64 price splits")

        # The live index facets integer prices as price_i (observed 2026-07);
        # price is kept for older canned payloads. Range filters still use
        # the price attribute either way.
        response = self.client.search(
            filters=filter_string,
            hits_per_page=0,
            facets=["price_i", "price"],
        )
        count = int(response.get("nbHits") or 0)
        if count <= self.max_hits:
            partitions.append(
                Partition(
                    partition_id=hashlib.sha256(filter_string.encode("utf-8")).hexdigest(),
                    filter_string=filter_string,
                    expected_count=count,
                )
            )
            return

        facet_counts = response.get("facets") or {}
        distribution = facet_counts.get("price_i") or facet_counts.get("price") or {}
        split = self._choose_split(distribution)
        if split is None:
            if not self.allow_truncation:
                raise PartitionPlanningError(
                    f"{count} hits share an unsplittable price distribution "
                    f"for {filter_string!r}"
                )
            # Record what is actually reachable. expected_count is the cap,
            # not `count`, because the search API will never return more than
            # that for this filter -- and status marks the shortfall so a
            # completeness check reads it as truncated, not as a miss.
            partitions.append(
                Partition(
                    partition_id=hashlib.sha256(filter_string.encode("utf-8")).hexdigest(),
                    filter_string=filter_string,
                    expected_count=self.max_hits,
                    status="truncated",
                )
            )
            return

        boundary = _format_boundary(split)
        left = _combine(filter_string, f"price >= 0 AND price < {boundary}")
        right = _combine(
            filter_string,
            f"price >= {boundary} AND price < 1000000000",
        )
        self._plan_filter(left, partitions, depth=depth + 1)
        self._plan_filter(right, partitions, depth=depth + 1)

    # ------------------------------------------------------------------
    # Multi-dimensional planning
    # ------------------------------------------------------------------

    def plan_intelligently(
        self,
        base_filter: str = "",
        *,
        dimensions: Sequence[str] | None = None,
        max_facet_values: int = 12,
    ) -> list[Partition]:
        """Split on whichever dimension most reduces the largest cell.

        Price alone cannot clear the pagination wall: prices are integers,
        so a single price point is terminal, and the dense ones hold far
        more than the cap (measured 2026-07-30: price == $40 held 284,821
        active listings, 316x the 900 limit). Categorical facets are what
        break those cells apart.

        One count-only request per node returns nbHits together with every
        candidate facet distribution, so choosing a dimension costs the
        same single request that measuring the node already required.
        """
        dims = tuple(dimensions) if dimensions is not None else CATEGORICAL_DIMENSIONS
        partitions: list[Partition] = []
        self._plan_multi(
            base_filter.strip(),
            partitions,
            used=frozenset(),
            depth=0,
            dimensions=dims,
            max_facet_values=max(1, int(max_facet_values)),
        )
        return partitions

    def _emit(self, filter_string: str, count: int, *, truncated: bool = False) -> Partition:
        return Partition(
            partition_id=hashlib.sha256(filter_string.encode("utf-8")).hexdigest(),
            filter_string=filter_string,
            expected_count=self.max_hits if truncated else count,
            status="truncated" if truncated else "planned",
        )

    @staticmethod
    def _numeric_pairs(distribution: Any) -> list[tuple[float, int]]:
        pairs: list[tuple[float, int]] = []
        if not isinstance(distribution, dict):
            return pairs
        for raw_value, raw_count in distribution.items():
            try:
                value = float(raw_value)
                occurrences = int(raw_count)
            except (TypeError, ValueError):
                continue
            if occurrences > 0:
                pairs.append((value, occurrences))
        pairs.sort()
        return pairs

    @staticmethod
    def _facet_terms(distribution: Any, limit: int) -> list[tuple[str, int]]:
        """Top facet values, ordered deterministically by count then name."""
        if not isinstance(distribution, dict):
            return []
        terms = [
            (str(value), int(occurrences))
            for value, occurrences in distribution.items()
            if _safe_int(occurrences) > 0
        ]
        terms.sort(key=lambda item: (-item[1], item[0]))
        return terms[:limit]

    def _score_categorical(
        self,
        distribution: Any,
        count: int,
        limit: int,
    ) -> tuple[int, list[tuple[str, int]]] | None:
        """Largest resulting cell for a categorical split, or None if unusable.

        A value that appears on more than one record per listing (multi-valued
        attributes such as designers) would put the same listing in two
        partitions, so the split would no longer be disjoint and every
        expected_count downstream would be wrong. Detect that by summing the
        distribution and refuse the dimension rather than silently
        double-collecting.
        """
        terms = self._facet_terms(distribution, limit)
        if len(terms) < 2:
            return None
        total = sum(_safe_int(value) for value in distribution.values())
        if total > count:
            return None  # multi-valued: children would overlap
        covered = sum(occurrences for _, occurrences in terms)
        remainder = count - covered
        largest = max(max(occurrences for _, occurrences in terms), remainder)
        return largest, terms

    def _plan_multi(
        self,
        filter_string: str,
        partitions: list[Partition],
        *,
        used: frozenset[str],
        depth: int,
        dimensions: Sequence[str],
        max_facet_values: int,
    ) -> None:
        available = [dim for dim in dimensions if dim not in used]
        response = self.client.search(
            filters=filter_string,
            hits_per_page=0,
            facets=["price_i", "price", *available],
        )
        count = int(response.get("nbHits") or 0)
        if count == 0:
            return  # an empty cell is not a partition worth fetching
        if count <= self.max_hits:
            partitions.append(self._emit(filter_string, count))
            return
        if depth >= MAX_PLAN_DEPTH:
            partitions.append(self._emit(filter_string, count, truncated=True))
            return

        facets = response.get("facets") or {}

        # Candidate A: the existing balanced price split.
        best_largest: int | None = None
        best_price: float | None = None
        best_dimension: str | None = None
        best_terms: list[tuple[str, int]] = []

        price_distribution = facets.get("price_i") or facets.get("price") or {}
        boundary = self._choose_split(price_distribution)
        if boundary is not None:
            left = sum(
                occurrences
                for value, occurrences in self._numeric_pairs(price_distribution)
                if value < boundary
            )
            best_largest = max(left, count - left)
            best_price = boundary

        # Candidate B: each unused categorical dimension.
        for dim in available:
            scored = self._score_categorical(facets.get(dim), count, max_facet_values)
            if scored is None:
                continue
            largest, terms = scored
            if best_largest is None or largest < best_largest:
                best_largest, best_price, best_dimension, best_terms = (
                    largest,
                    None,
                    dim,
                    terms,
                )

        # Nothing divides this cell: record the shortfall instead of looping.
        if best_largest is None or best_largest >= count:
            partitions.append(self._emit(filter_string, count, truncated=True))
            return

        if best_dimension is None:
            assert best_price is not None
            edge = _format_boundary(best_price)
            for clause in (
                f"price >= 0 AND price < {edge}",
                f"price >= {edge} AND price < 1000000000",
            ):
                self._plan_multi(
                    _combine(filter_string, clause),
                    partitions,
                    used=used,
                    depth=depth + 1,
                    dimensions=dimensions,
                    max_facet_values=max_facet_values,
                )
            return

        # Categorical: one child per kept value, plus a remainder child that
        # excludes them all. The remainder is what keeps coverage exhaustive
        # -- it carries rows whose value is null and rows whose value fell
        # outside the kept set, which would otherwise be dropped silently.
        consumed = used | {best_dimension}
        quoted = [_quote_facet_value(value) for value, _ in best_terms]
        for literal in quoted:
            self._plan_multi(
                _combine(filter_string, f"{best_dimension}:{literal}"),
                partitions,
                used=consumed,
                depth=depth + 1,
                dimensions=dimensions,
                max_facet_values=max_facet_values,
            )
        exclusion = " AND ".join(f"NOT {best_dimension}:{literal}" for literal in quoted)
        self._plan_multi(
            _combine(filter_string, exclusion),
            partitions,
            used=consumed,
            depth=depth + 1,
            dimensions=dimensions,
            max_facet_values=max_facet_values,
        )

    @staticmethod
    def _choose_split(distribution: dict[str, Any]) -> float | None:
        values: list[tuple[float, int]] = []
        for raw_price, raw_count in distribution.items():
            try:
                price = float(raw_price)
                count = int(raw_count)
            except (TypeError, ValueError):
                continue
            if count > 0:
                values.append((price, count))
        values.sort()
        if len(values) < 2:
            return None

        total = sum(count for _, count in values)
        cumulative = 0
        candidates: list[tuple[int, float]] = []
        for index in range(1, len(values)):
            cumulative += values[index - 1][1]
            right_count = total - cumulative
            if cumulative and right_count:
                candidates.append((abs(cumulative - right_count), values[index][0]))
        if not candidates:
            return None
        return min(candidates, key=lambda item: (item[0], item[1]))[1]


GrailedPartitionPlanner = PartitionPlanner


def save_manifest(partitions: list[Partition], path: str | Path) -> Path:
    """Atomically write a JSON partition manifest."""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload = [partition.model_dump(mode="json") for partition in partitions]
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.",
        suffix=".tmp",
        dir=destination.parent,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(temporary_name, destination)
    except Exception:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise
    return destination


def load_manifest(path: str | Path) -> list[Partition]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        raise ValueError("partition manifest must contain a JSON array")
    return [Partition.model_validate(item) for item in payload]


__all__ = [
    "GrailedPartitionPlanner",
    "Partition",
    "PartitionPlanner",
    "PartitionPlanningError",
    "load_manifest",
    "save_manifest",
]
