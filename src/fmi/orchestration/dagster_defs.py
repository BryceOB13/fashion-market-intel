"""Dagster asset graph for the pipeline (Architecture sheet, Orchestration).

The asset graph mirrors the data flow: capture and import land immutable
raw observations, which normalize into the fact and dimension tables,
which feed entity links and relationships, embeddings, the daily signal
feature store and finally the analytical marts and evaluation records.

ASSET_GRAPH is a plain, dependency-declaring description of that DAG and
is importable without dagster, so tests and docs can read the shape.
build_definitions turns it into a dagster Definitions object, importing
dagster lazily and raising a clear error when the extra is absent. Each
asset body calls the corresponding fmi module where one exists and logs a
stub notice otherwise, so the graph is runnable end to end as scaffolding.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from fmi.config import settings


@dataclass(frozen=True)
class AssetSpec:
    """One node in the pipeline DAG."""

    name: str
    deps: tuple[str, ...] = ()
    group: str = "core"
    partitioned_daily: bool = False
    description: str = ""


# Declared once, in dependency order. Consumed by build_definitions and by
# the docs and tests that assert the pipeline shape.
ASSET_GRAPH: tuple[AssetSpec, ...] = (
    AssetSpec(
        "streetwear_detector_source",
        (),
        "sources",
        False,
        "Embedded detector code plus its external owned-data boundary.",
    ),
    AssetSpec(
        "reddit_archive_observations",
        ("streetwear_detector_source",),
        "sources",
        True,
        "Owned Reddit submissions/comments queried in place from Parquet.",
    ),
    AssetSpec(
        "google_trends_observations",
        ("streetwear_detector_source",),
        "sources",
        True,
        "Cached global and regional Google Trends adoption labels.",
    ),
    AssetSpec("capture_runs", (), "capture", False,
              "Capture and import run envelopes (Collection Standard)."),
    AssetSpec(
        "raw_observations",
        (
            "capture_runs",
            "reddit_archive_observations",
            "google_trends_observations",
        ),
        "capture",
        True,
        "Immutable source records, append-only.",
    ),
    AssetSpec("resale_listings", ("raw_observations",), "facts", False,
              "Listing identity attributes normalized from observations."),
    AssetSpec("listing_snapshots", ("raw_observations",), "facts", True,
              "Point-in-time listing and market-quote snapshots."),
    AssetSpec("sale_events", ("raw_observations",), "facts", True,
              "Explicit, evidence-backed transactions only."),
    AssetSpec("cultural_documents", ("raw_observations",), "facts", True,
              "Editorial, campaign, interview, forum and archive documents."),
    AssetSpec("fashion_entities", ("raw_observations",), "graph", False,
              "Conformed brand, designer, collection and concept entities."),
    AssetSpec("fashion_terms", ("raw_observations",), "graph", False,
              "Observed phrases and normalized concepts."),
    AssetSpec("entity_links",
              ("resale_listings", "cultural_documents", "fashion_entities"),
              "graph", False,
              "Object-to-entity and object-to-collection links with evidence."),
    AssetSpec("fashion_relationships",
              ("fashion_entities", "cultural_documents"), "graph", False,
              "Evidence-backed subject-predicate-object relations."),
    AssetSpec("embeddings",
              ("resale_listings", "cultural_documents"), "retrieval", False,
              "Text and image vectors; ids join back to DuckDB."),
    AssetSpec("signals_daily",
              ("listing_snapshots", "sale_events", "entity_links",
               "fashion_relationships"),
              "analytics", True,
              "Point-in-time daily feature store for all metrics."),
    AssetSpec("mart_collection_daily", ("signals_daily",), "analytics", True,
              "Collection trend surface derived from signals_daily."),
    AssetSpec("mart_cross_channel_lag", ("signals_daily",), "analytics", True,
              "Lead/lag cross-correlations between signal series."),
    AssetSpec("evaluation_results",
              ("entity_links", "signals_daily"), "quality", False,
              "Scored predictions gating prompt and model changes."),
)


def asset_names() -> list[str]:
    return [spec.name for spec in ASSET_GRAPH]


def integration_asset_payload(name: str) -> dict[str, object] | None:
    """Materialize the real detector source metadata for integration assets."""
    if name not in {
        "streetwear_detector_source",
        "reddit_archive_observations",
        "google_trends_observations",
    }:
        return None
    from fmi.integrations.streetwear_detector import detector_status

    status = detector_status()
    if name == "streetwear_detector_source":
        return status.as_dict()
    if name == "reddit_archive_observations":
        return {
            "available": status.reddit_materialized_files > 0,
            "path": str(status.reddit_archive_dir),
            "parquet_files": status.reddit_parquet_files,
            "materialized_files": status.reddit_materialized_files,
        }
    return {
        "available": (
            status.google_trends_materialized_files
            + status.google_trends_region_materialized_files
            > 0
        ),
        "global_path": str(status.google_trends_cache_dir),
        "global_files": status.google_trends_files,
        "global_materialized_files": status.google_trends_materialized_files,
        "regional_path": str(status.google_trends_regions_dir),
        "regional_files": status.google_trends_region_files,
        "regional_materialized_files": status.google_trends_region_materialized_files,
    }


def build_definitions():
    """Build a dagster Definitions object for the pipeline asset graph.

    dagster is imported here so the module imports without the
    'orchestration' extra. Each asset logs a stub notice by default; wiring
    a real computation is a matter of replacing the body with a call into
    the owning fmi module (fmi.metrics.build_signals_daily for
    signals_daily, and so on).
    """
    try:
        import dagster as dg
    except ImportError as err:
        raise ImportError(
            "dagster is required to build the orchestration definitions; "
            "install the 'orchestration' extra."
        ) from err

    daily = dg.DailyPartitionsDefinition(start_date="2013-01-01")
    assets = []
    for spec in ASSET_GRAPH:
        deps = [dg.AssetKey(d) for d in spec.deps]

        def _make(spec: AssetSpec):
            @dg.asset(
                name=spec.name,
                deps=deps,
                group_name=spec.group,
                partitions_def=daily if spec.partitioned_daily else None,
                description=spec.description,
            )
            def _asset(context):
                payload = integration_asset_payload(spec.name)
                if payload is not None:
                    context.add_output_metadata(payload)
                    context.log.info(
                        f"asset {spec.name}: shared detector source metadata verified"
                    )
                    return payload
                context.log.info(
                    f"asset {spec.name}: stub notice. Replace this body with "
                    f"a call into the owning fmi module to materialize it."
                )
                return None

            return _asset

        assets.append(_make(spec))

    downstream_assets = [
        dg.AssetKey(spec.name)
        for spec in ASSET_GRAPH
        if spec.name
        not in {
            "streetwear_detector_source",
            "reddit_archive_observations",
            "google_trends_observations",
            "capture_runs",
        }
    ]

    @dg.sensor(
        name="grailed_algolia_capture_sensor",
        asset_selection=dg.AssetSelection.assets(*downstream_assets),
        minimum_interval_seconds=60,
        description=(
            "Materialize downstream analytics after a successful Grailed "
            "Algolia capture run."
        ),
    )
    def grailed_algolia_capture_sensor(context):
        if not settings.duckdb_path.is_file():
            return dg.SkipReason(f"DuckDB database does not exist: {settings.duckdb_path}")

        from fmi.db.connection import connect

        completed_at = "1970-01-01T00:00:00+00:00"
        capture_id = ""
        if context.cursor:
            try:
                cursor = json.loads(context.cursor)
                completed_at = cursor["completed_at"]
                capture_id = cursor["capture_id"]
            except (json.JSONDecodeError, KeyError, TypeError):
                context.log.warning("Ignoring an invalid Grailed sensor cursor")

        conn = connect(settings.duckdb_path)
        try:
            rows = conn.execute(
                """
                SELECT CAST(capture_id AS VARCHAR), completed_at
                FROM capture_runs
                WHERE source = 'Grailed'
                  AND capture_method = 'algolia_direct'
                  AND result_status = 'success'
                  AND completed_at IS NOT NULL
                  AND (
                      completed_at > CAST(? AS TIMESTAMPTZ)
                      OR (
                          completed_at = CAST(? AS TIMESTAMPTZ)
                          AND CAST(capture_id AS VARCHAR) > ?
                      )
                  )
                ORDER BY completed_at, CAST(capture_id AS VARCHAR)
                """,
                [completed_at, completed_at, capture_id],
            ).fetchall()
        finally:
            conn.close()

        if not rows:
            return dg.SkipReason("No new successful Grailed Algolia capture runs")

        requests = []
        for next_capture_id, next_completed_at in rows:
            requests.append(
                dg.RunRequest(
                    run_key=f"grailed-algolia-{next_capture_id}",
                    asset_selection=downstream_assets,
                    tags={"fmi/capture_id": next_capture_id, "fmi/source": "Grailed"},
                )
            )
        last_capture_id, last_completed_at = rows[-1]
        context.update_cursor(
            json.dumps(
                {
                    "completed_at": last_completed_at.isoformat(),
                    "capture_id": last_capture_id,
                },
                sort_keys=True,
            )
        )
        return requests

    return dg.Definitions(assets=assets, sensors=[grailed_algolia_capture_sensor])
