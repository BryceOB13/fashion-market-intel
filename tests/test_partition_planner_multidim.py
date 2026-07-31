"""Contracts for multi-dimensional partition planning.

Price alone cannot clear Algolia's ~1,000-record pagination wall, because
prices are integers and the dense points hold far more than the cap. These
tests pin the properties that make a categorical split safe to substitute:
it must stay disjoint, stay exhaustive, and admit when it cannot divide.
"""

from __future__ import annotations

import pytest

from fmi.capture.apis.partition_planner import (
    CATEGORICAL_DIMENSIONS,
    PartitionPlanner,
    PartitionPlanningError,
)


class FacetClient:
    """Stub index driven by an explicit filter -> (count, facets) table."""

    def __init__(self, table):
        self.table = table
        self.queries: list[str] = []

    def search(self, filters="", page=0, hits_per_page=48, *, facets=None):
        self.queries.append(filters)
        if filters not in self.table:
            raise AssertionError(f"unexpected filter: {filters!r}")
        count, facet_map = self.table[filters]
        return {"nbHits": count, "facets": dict(facet_map)}


def test_categorical_split_is_used_when_price_is_unsplittable():
    # One price point, 5,000 hits: the price-only planner raises here.
    root_facets = {
        "price_i": {"40": 5000},
        "size": {"m": 2000, "l": 1800, "s": 1200},
    }
    table = {
        "": (5000, root_facets),
        'size:"m"': (500, {}),
        'size:"l"': (400, {}),
        'size:"s"': (300, {}),
        'NOT size:"m" AND NOT size:"l" AND NOT size:"s"': (0, {}),
    }
    client = FacetClient(table)

    with pytest.raises(PartitionPlanningError):
        PartitionPlanner(client, max_hits=900).plan()

    client.queries.clear()
    partitions = PartitionPlanner(client, max_hits=900).plan_intelligently(
        dimensions=("size",)
    )
    assert [p.filter_string for p in partitions] == [
        'size:"m"',
        'size:"l"',
        'size:"s"',
    ]
    assert all(p.status == "planned" for p in partitions)


def test_remainder_partition_keeps_coverage_exhaustive():
    # Facet values cover 4,000 of 5,000 hits. The missing 1,000 (null or
    # outside the kept set) must land in a remainder partition, not vanish.
    table = {
        "": (5000, {"price_i": {"40": 5000}, "size": {"m": 2500, "l": 1500}}),
        'size:"m"': (800, {}),
        'size:"l"': (700, {}),
        'NOT size:"m" AND NOT size:"l"': (900, {}),
    }
    partitions = PartitionPlanner(FacetClient(table), max_hits=900).plan_intelligently(
        dimensions=("size",)
    )
    filters = [p.filter_string for p in partitions]
    assert 'NOT size:"m" AND NOT size:"l"' in filters
    assert sum(p.expected_count for p in partitions) == 2400


def test_multi_valued_facet_is_refused_to_preserve_disjointness():
    # Facet counts sum to 9,000 against 5,000 hits, so each listing carries
    # several values; splitting on it would collect listings twice.
    table = {
        "": (
            5000,
            {
                "price_i": {"40": 5000},
                "designers.name": {"nike": 5000, "jordan": 4000},
            },
        ),
    }
    partitions = PartitionPlanner(FacetClient(table), max_hits=900).plan_intelligently(
        dimensions=("designers.name",)
    )
    assert len(partitions) == 1
    assert partitions[0].status == "truncated"


def test_unsplittable_cell_is_marked_truncated_not_raised():
    table = {"": (5000, {"price_i": {"40": 5000}, "size": {"m": 5000}})}
    partitions = PartitionPlanner(FacetClient(table), max_hits=900).plan_intelligently(
        dimensions=("size",)
    )
    assert len(partitions) == 1
    assert partitions[0].status == "truncated"
    # expected_count is the cap: the cap is all the API will ever return.
    assert partitions[0].expected_count == 900


def test_planner_prefers_the_dimension_that_reduces_the_largest_cell():
    # department leaves a 4,000 cell; size leaves 1,800. size must win.
    table = {
        "": (
            5000,
            {
                "price_i": {"40": 5000},
                "department": {"menswear": 4000, "womenswear": 1000},
                "size": {"m": 1800, "l": 1700, "s": 1500},
            },
        ),
        'size:"m"': (600, {}),
        'size:"l"': (600, {}),
        'size:"s"': (600, {}),
        'NOT size:"m" AND NOT size:"l" AND NOT size:"s"': (0, {}),
    }
    partitions = PartitionPlanner(FacetClient(table), max_hits=900).plan_intelligently(
        dimensions=("department", "size")
    )
    assert all("size:" in p.filter_string for p in partitions)


def test_facet_values_are_quoted_and_escaped():
    table = {
        "": (5000, {"price_i": {"40": 5000}, "category": {'a"b': 2600, "c": 2400}}),
        'category:"a\\"b"': (800, {}),
        'category:"c"': (800, {}),
        'NOT category:"a\\"b" AND NOT category:"c"': (0, {}),
    }
    partitions = PartitionPlanner(FacetClient(table), max_hits=900).plan_intelligently(
        dimensions=("category",)
    )
    assert 'category:"a\\"b"' in [p.filter_string for p in partitions]


def test_partition_ids_are_deterministic_sha256_of_the_filter():
    import hashlib

    table = {
        "": (5000, {"price_i": {"40": 5000}, "size": {"m": 2600, "l": 2400}}),
        'size:"m"': (800, {}),
        'size:"l"': (800, {}),
        'NOT size:"m" AND NOT size:"l"': (0, {}),
    }
    first = PartitionPlanner(FacetClient(table), max_hits=900).plan_intelligently(
        dimensions=("size",)
    )
    second = PartitionPlanner(FacetClient(table), max_hits=900).plan_intelligently(
        dimensions=("size",)
    )
    assert [p.partition_id for p in first] == [p.partition_id for p in second]
    for partition in first:
        expected = hashlib.sha256(partition.filter_string.encode("utf-8")).hexdigest()
        assert partition.partition_id == expected


def test_empty_cells_are_not_emitted_as_partitions():
    table = {
        "": (5000, {"price_i": {"40": 5000}, "size": {"m": 2600, "l": 2400}}),
        'size:"m"': (800, {}),
        'size:"l"': (0, {}),
        'NOT size:"m" AND NOT size:"l"': (0, {}),
    }
    partitions = PartitionPlanner(FacetClient(table), max_hits=900).plan_intelligently(
        dimensions=("size",)
    )
    assert [p.filter_string for p in partitions] == ['size:"m"']


def test_designers_name_is_excluded_from_the_default_dimensions():
    # It is multi-valued on Grailed; keeping it out of the default set means
    # the common path cannot accidentally produce overlapping partitions.
    assert "designers.name" not in CATEGORICAL_DIMENSIONS
    assert "category_path" in CATEGORICAL_DIMENSIONS
