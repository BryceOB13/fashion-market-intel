"""Asset orchestration (Architecture sheet, "Orchestration" row: Dagster).

Dagster gives the pipeline asset lineage, partitions, freshness, tests and
backfills. build_definitions constructs the asset graph; importing this
package never requires dagster, so the rest of the system runs without the
'orchestration' extra installed.
"""

from fmi.orchestration.dagster_defs import (
    ASSET_GRAPH,
    build_definitions,
    integration_asset_payload,
)

__all__ = ["ASSET_GRAPH", "build_definitions", "integration_asset_payload"]
